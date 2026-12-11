"""zelinqa_describe: the published configuration, reduced to what an agent may pass."""

from __future__ import annotations

import json
from typing import Any

import pytest
from mcp.client import Client
from zelinqa.errors import (
    ZelinqaAuthenticationError,
    ZelinqaConnectionError,
    ZelinqaInsufficientScopeError,
)

from zelinqa_mcp.server import build_server

from .conftest import error_text, structured
from .fakes import FakeConfigurationClient, FakeRuntimeClient

PUBLISHED: dict[str, Any] = {
    "request_id": "req_cfg",
    "state": "published",
    "configuration_version": "cfg_v7",
    "draft_revision": 12,
    "published_at": "2026-12-10T09:00:00Z",
    "domain": {"name": "Training advice"},
    "objective": {
        "name": "Recommend a training",
        "description": "Internal objective text",
        "qualification_level": "balanced",
        "max_turns": 10,
        "candidates_per_call": 3,
        "order_strength": 0.7,
    },
    "dimensions": [
        {
            "id": "dim_goal",
            "name": "Goal",
            "order_position": 1,
            "completion_role": "blocking",
            "attribute_values": None,
        }
    ],
    "success_informations": [
        {
            "id": "info_budget",
            "label": "Budget",
            "json_schema": {"type": "number", "minimum": 0},
            "primary_question_id": "q_budget",
        }
    ],
    "questions": [
        {
            "id": "q_profile",
            "text": "Are you a student or a professional?",
            "type": "single_choice",
            "selection_mode": "single",
            "source": "user",
            "choices": [
                {"id": "c_student", "label": "Student", "maps_to_value": "student"},
                {"id": "c_pro", "label": "Professional", "maps_to_value": "professional"},
            ],
            "dimension_id": "dim_goal",
            "active": True,
            "attribute_values": None,
        },
        {
            "id": "q_topics",
            "text": "Which topics interest you?",
            "type": "multiple_choice",
            "selection_mode": "multiple",
            "source": "llm_generated",
            "choices": [
                {"id": "c_law", "label": "Law", "maps_to_value": "law"},
                {"id": "c_health", "label": "Health", "maps_to_value": "health"},
            ],
            "dimension_id": "dim_goal",
            "active": True,
            "attribute_values": None,
        },
    ],
    "attributes": [
        {
            "id": "attr_profile",
            "name": "Profile",
            "question_id": "q_profile",
            "values": ["student", "professional"],
        },
        {
            "id": "attr_topics",
            "name": "Topics",
            "question_id": "q_topics",
            "values": ["law", "health"],
        },
    ],
}

EXPECTED = {
    "project": "Training advice",
    "configuration_version": "cfg_v7",
    "attributes": [
        {
            "id": "attr_profile",
            "name": "Profile",
            "values": ["student", "professional"],
            "multiple": False,
        },
        {"id": "attr_topics", "name": "Topics", "values": ["law", "health"], "multiple": True},
    ],
    "dimensions": [{"id": "dim_goal", "name": "Goal"}],
    "information": [{"id": "info_budget", "label": "Budget"}],
}

MODES = {"business": False, "advanced": True}


def _server(configuration: FakeConfigurationClient, advanced: bool):  # type: ignore[no-untyped-def]
    return build_server(
        FakeRuntimeClient, advanced=advanced, configuration_factory=lambda: configuration
    )


@pytest.mark.parametrize("mode", MODES)
async def test_describe_returns_only_what_an_agent_can_pass(mode: str) -> None:
    configuration = FakeConfigurationClient(PUBLISHED)

    async with Client(_server(configuration, MODES[mode])) as client:
        result = structured(await client.call_tool("zelinqa_describe", {}))

    assert result == EXPECTED
    assert configuration.calls[0].kwargs == {"state": "published"}
    rendered = json.dumps(result)
    for internal in (
        "order_strength",
        "qualification_level",
        "candidates_per_call",
        "json_schema",
        "minimum",
        "primary_question_id",
        "maps_to_value",
        "completion_role",
        "draft_revision",
        "Internal objective text",
        "Which topics interest you?",
    ):
        assert internal not in rendered


async def test_describe_works_for_a_project_without_attributes() -> None:
    configuration = FakeConfigurationClient({**PUBLISHED, "attributes": None})

    async with Client(_server(configuration, advanced=False)) as client:
        result = structured(await client.call_tool("zelinqa_describe", {}))

    assert result["attributes"] == []
    assert result["dimensions"] == EXPECTED["dimensions"]


@pytest.mark.parametrize(
    "refusal",
    [
        ZelinqaInsufficientScopeError(
            "Missing scope.", status_code=403, code="insufficient_scope", request_id="req_scope"
        ),
        # The gateway refuses a key without the scope with a bare 403.
        ZelinqaAuthenticationError("Forbidden.", status_code=403, request_id="req_scope"),
    ],
)
async def test_a_key_without_configuration_read_gets_a_clear_message(refusal: Exception) -> None:
    configuration = FakeConfigurationClient(refusal)

    async with Client(_server(configuration, advanced=False)) as client:
        message = error_text(await client.call_tool("zelinqa_describe", {}))

    assert "add the configuration:read scope to this API key" in message
    assert "request_id=req_scope" in message


async def test_a_missing_key_is_still_reported_as_unauthorized() -> None:
    configuration = FakeConfigurationClient(
        ZelinqaAuthenticationError("No key.", status_code=401, request_id="req_401")
    )

    async with Client(_server(configuration, advanced=True)) as client:
        message = error_text(await client.call_tool("zelinqa_describe", {}))

    assert "unauthorized (HTTP 401)" in message
    assert "configuration:read" not in message


async def test_a_network_failure_is_translated() -> None:
    configuration = FakeConfigurationClient(ZelinqaConnectionError("unreachable"))

    async with Client(_server(configuration, advanced=False)) as client:
        message = error_text(await client.call_tool("zelinqa_describe", {}))

    assert "connection_error" in message


async def test_the_configuration_client_is_closed_with_the_server() -> None:
    configuration = FakeConfigurationClient(PUBLISHED)

    async with Client(_server(configuration, advanced=False)) as client:
        structured(await client.call_tool("zelinqa_describe", {}))

    assert configuration.closed is True


@pytest.mark.parametrize(
    "response",
    [
        # The service's own scope check: a V1 envelope.
        {
            "status": 403,
            "json": {
                "code": "insufficient_scope",
                "message": "This key lacks configuration:read.",
                "request_id": "req_scope",
            },
        },
        # The gateway authorizer: a bare 403 without envelope.
        {"status": 403, "json": {"message": "Forbidden"}},
    ],
)
async def test_the_real_sdk_403_is_explained(response: dict[str, Any]) -> None:
    import httpx
    from zelinqa import AsyncZelinqaConfigurationClient

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(response["status"], json=response["json"])

    def factory() -> AsyncZelinqaConfigurationClient:
        return AsyncZelinqaConfigurationClient(
            api_key="test-key-not-real",
            base_url="https://api.example.test",
            max_retries=0,
            transport=httpx.MockTransport(handler),
        )

    server = build_server(FakeRuntimeClient, configuration_factory=factory)
    async with Client(server) as client:
        message = error_text(await client.call_tool("zelinqa_describe", {}))

    assert "add the configuration:read scope to this API key" in message
    assert "test-key-not-real" not in message
    assert seen[0].url.params["state"] == "published"
