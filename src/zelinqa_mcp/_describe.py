"""Read the published project configuration: what an agent may pass to Zelinqa.

Only the identifiers and values an agent can use in its calls leave this module:
visitor attributes with their allowed values, dimensions and information. The
draft, the questions and every internal setting of the engine stay out.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

import anyio
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field
from zelinqa import ConfigurationState
from zelinqa.errors import (
    ZelinqaAPIError,
    ZelinqaAuthenticationError,
    ZelinqaConnectionError,
    ZelinqaInsufficientScopeError,
)

from ._errors import AUTH_MESSAGE, MissingAPIKeyError, tool_error_for
from ._payloads import scrub_secrets

DESCRIBE_DESCRIPTION = (
    "Read what this project lets you pass to Zelinqa: visitor attributes with their "
    "allowed values, dimension IDs and names, and information IDs and labels for "
    "zelinqa_adjust. Reads the published configuration, never the draft. Read-only. "
    "Needs an API key with the configuration:read scope."
)

SCOPE_MESSAGE = (
    "insufficient_scope (HTTP 403): add the configuration:read scope to this API key; "
    "conversations keep working without it"
)


class ConfigurationReader(Protocol):
    """The slice of `zelinqa.AsyncZelinqaConfigurationClient` this server uses."""

    async def get_configuration(self, *, state: ConfigurationState = ...) -> Any: ...

    async def aclose(self) -> None: ...


ConfigurationFactory = Callable[[], ConfigurationReader]


class _View(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AttributeView(_View):
    id: str
    name: str
    values: list[str] = Field(description="Allowed values for `attributes`.")
    multiple: bool = Field(description="True when a list of several values is accepted.")


class DimensionView(_View):
    id: str
    name: str


class InformationView(_View):
    id: str
    label: str


class ProjectDescription(_View):
    """The published configuration, reduced to what an agent can pass to Zelinqa."""

    project: str = Field(description="Project name.")
    configuration_version: str | None = Field(description="Published version these IDs belong to.")
    attributes: list[AttributeView] = Field(
        description="Visitor attributes, for `attributes` in zelinqa_start and zelinqa_adjust."
    )
    dimensions: list[DimensionView] = Field(description="Dimensions, for `dimensions`.")
    information: list[InformationView] = Field(
        description="Information the project collects, for `data` in zelinqa_adjust."
    )


def project_description(configuration: Any) -> ProjectDescription:
    """Allowlist the fields an agent needs from a `ConfigurationResponse`."""

    multiple_questions = {
        question.id
        for question in configuration.questions
        if question.selection_mode == "multiple" or question.type == "multiple_choice"
    }
    return ProjectDescription(
        project=scrub_secrets(configuration.domain.name),
        configuration_version=configuration.configuration_version,
        attributes=[
            AttributeView(
                id=attribute.id,
                name=scrub_secrets(attribute.name),
                values=[scrub_secrets(value) for value in attribute.values],
                multiple=attribute.question_id in multiple_questions,
            )
            for attribute in configuration.attributes or []
        ],
        dimensions=[
            DimensionView(id=dimension.id, name=scrub_secrets(dimension.name))
            for dimension in configuration.dimensions
        ],
        information=[
            InformationView(id=information.id, label=scrub_secrets(information.label))
            for information in configuration.success_informations
        ],
    )


def _scope_error(error: ZelinqaAPIError) -> ToolError | None:
    # A key without `configuration:read` is refused with 403: as a typed
    # insufficient_scope error, or by the gateway without an envelope.
    if isinstance(error, ZelinqaInsufficientScopeError) or (
        isinstance(error, ZelinqaAuthenticationError) and error.status_code == 403
    ):
        suffix = f" (request_id={error.request_id})" if error.request_id else ""
        return ToolError(SCOPE_MESSAGE + suffix)
    return None


class ConfigurationAccess:
    """Lazily built configuration client, closed with the server."""

    def __init__(self, factory: ConfigurationFactory) -> None:
        self._factory = factory
        self._client: ConfigurationReader | None = None
        self._lock = anyio.Lock()

    async def describe(self) -> ProjectDescription:
        async with self._lock:
            if self._client is None:
                try:
                    self._client = self._factory()
                except MissingAPIKeyError as error:
                    raise ToolError(AUTH_MESSAGE) from error
                except (ValueError, ZelinqaAPIError, ZelinqaConnectionError) as error:
                    raise tool_error_for(error) from error
        try:
            configuration = await self._client.get_configuration(state="published")
        except ZelinqaAPIError as error:
            raise (_scope_error(error) or tool_error_for(error)) from error
        except ZelinqaConnectionError as error:
            raise tool_error_for(error) from error
        return project_description(configuration)

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()
