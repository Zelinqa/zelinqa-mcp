"""The Zelinqa MCP server.

Architecture, not negotiable:

    MCP tool -> Python SDK `zelinqa` -> public REST API https://api.zelinqa.ai

The server never speaks HTTP itself, never imports the engine, never touches a
database, and never exposes a selection score.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any, Protocol, TypeVar

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, InputRequiredResult, ToolAnnotations
from pydantic import BaseModel, Field, ValidationError
from zelinqa.errors import ZelinqaAPIError, ZelinqaConnectionError
from zelinqa.models import FeedbackResponse, NextResponse, SessionStateResponse

from . import __version__
from ._describe import (
    DESCRIBE_DESCRIPTION,
    ConfigurationAccess,
    ConfigurationFactory,
    ConfigurationReader,
    ProjectDescription,
)
from ._errors import AUTH_MESSAGE, MissingAPIKeyError, tool_error_for
from ._inputs import (
    ClientUpdatesInput,
    ContextUpdateInput,
    FeedbackResult,
    InitialHistoryItemInput,
    MetadataValue,
    PreviousTurnInput,
    SelectionInput,
    VisitorAttributes,
)
from ._payloads import state_version_of, to_payload, with_state_version

SERVER_NAME = "zelinqa"

OutputT = TypeVar("OutputT", bound=BaseModel)

SERVER_INSTRUCTIONS = """\
Zelinqa qualifies a conversation: you ask the questions, Zelinqa \
decides which question is worth asking next.

Turn loop:
1. zelinqa_create_session once per conversation (or zelinqa_resume_session to pick an \
existing one back up).
2. zelinqa_next with no previous_turn for the first turn. Ask the candidate of rank 1 \
in your own words.
3. zelinqa_next again with previous_turn = what you asked and what the person answered.
4. Repeat. Before `max_turns`, you decide when to stop: Zelinqa keeps proposing \
and reports objective_achieved in `warnings`. `action: "stop"` ends the \
conversation: `stop_reason` is max_turns_reached (the session reached \
`max_turns`; later calls return the same stop) or no_question_available (no \
question is left, unless a later correction reopens the session).
5. zelinqa_submit_feedback once the conversation produced its real outcome.

Answering:
- Reformulating the published wording is fine: Zelinqa reattaches your text to \
its question.
- Open question: `previous_turn.user_text` holds the person's actual words. \
Context or `client_updates` cannot replace them, and an outcome alone is \
refused except asked_no_answer or refused.
- Choice question: `structured_answer.choice_ids` copied from the candidate's \
`choices`. Choices alone need no model call when the question is unambiguous \
and no other text needs analysis. Semi-open choices may add `free_text`.
- Text you send is analysed by the engine: never invent words, ids or outcomes.

Reading the response:
- `candidates` are ordered, rank 1 first; ask the one you judge best, usually \
rank 1. `choices` is empty for an open question.
- `warnings` may contain objective_achieved: before `max_turns`, deciding to \
stop asking is your call, not Zelinqa's.
- `state_version` is tracked for you; you may omit it.

Use zelinqa_apply_events to feed context or known data without consuming a turn. \
It can replace the pending decision: ask the question it returns. If you had \
already asked the replaced question, send its reply with the replaced \
`decision_id`: it is accepted once. After a no_question_available stop, a \
correction can set `status` back to active with a null `pending_decision`: call \
zelinqa_next to get the question. zelinqa_describe lists the attributes, \
dimensions and information IDs this project accepts."""

_CREATE_SESSION_DESCRIPTION = """\
Start a Zelinqa session for one conversation. Returns the session state with \
`state_version` 0 and `max_turns`, and no question yet: call zelinqa_next next. \
Optional `attributes`: visitor attribute values your system already knows; \
their linked questions are never asked. An unknown attribute or value is \
refused (`attribute_unknown`, `attribute_value_unknown`) and nothing is created."""

_RESUME_SESSION_DESCRIPTION = """\
Pick an existing session back up and re-learn its `state_version`: after a \
restart, for a session this process did not create, or whenever the version \
is uncertain. Read-only. `pending_decision` holds the candidates last \
proposed, so the conversation resumes without any token."""

_NEXT_DESCRIPTION = """\
The main turn call: apply the previous turn, update progress, and return the \
next best questions (`candidates`, rank 1 first). First turn: no \
`previous_turn`. Later turns: `previous_turn` with the question you asked and \
the person's reply, their exact words for an open question or \
`structured_answer.choice_ids` for a choice. `action: "stop"` means nothing is \
left to ask. Never invent words, ids or outcomes."""

_APPLY_EVENTS_DESCRIPTION = """\
Apply context or known data without consuming a turn: messages that did not go \
through Zelinqa (`context_update`), or values your system already knows \
(`client_updates`: data, visitor attributes, dimension or objective \
overrides). The pending decision is then recomputed: same candidates keep \
their `decision_id`, otherwise `pending_decision` carries a new decision, so \
ask the question it returns. If it is null while `status` is active, call \
zelinqa_next. Needs `context_update` or `client_updates`."""

_GET_SESSION_DESCRIPTION = """\
Read the public state of a session: status, turn counters, question outcomes, \
touched targets, progress, client overrides, and the pending decision with its \
candidates. Read-only: no turn consumed, no model call. Never returns prompts, \
embeddings or selection scores."""

_SUBMIT_FEEDBACK_DESCRIPTION = """\
Record what the conversation really produced: `result` success, partial or \
failure, and optionally your own outcome `label` ("purchase", \
"appointment"). Does not change the session state or any scoring. `metadata` \
holds short correlation facts only (an id, an amount, a flag), never \
messages, answers or transcripts."""

# Tool annotations: only the reads are read-only. Every tool acts on Zelinqa
# alone (closed world) and none deletes data; a repeated write may record a
# second answer, so no write is idempotent.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
WRITES = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


class SessionStateOutput(SessionStateResponse):
    """Public session state, with `state_version` mirrored at the top level."""

    state_version: int | None = Field(
        default=None, description="Copy of versions.state_version, sent on the next mutation."
    )


class NextOutput(NextResponse):
    """Next best questions, with `state_version` mirrored at the top level."""

    state_version: int | None = Field(
        default=None, description="Copy of versions.state_version, sent on the next mutation."
    )


class ZelinqaServer(MCPServer[None]):
    """MCPServer whose argument errors read like every other tool error."""

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[None, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError:
            raise
        except ToolError as error:
            # Arguments that do not match the input schema: the SDK's own message
            # names internal models and links to pydantic's documentation.
            if isinstance(error.__cause__, ValidationError):
                translated = tool_error_for(error.__cause__)
                raise ToolError(f"Error executing tool {name}: {translated}") from error.__cause__
            raise


_SESSION_ID_FIELD = Field(description="Session id returned by zelinqa_create_session.")
_STATE_VERSION_FIELD = Field(
    default=None,
    ge=0,
    description=(
        "Version read before this mutation, for optimistic concurrency. Omit it and "
        "the last version seen for this session is used (read first if unknown). "
        "Pass it explicitly to control the check yourself."
    ),
)

SessionId = Annotated[str, _SESSION_ID_FIELD]
StateVersion = Annotated[int | None, _STATE_VERSION_FIELD]


class ZelinqaRuntimeClient(Protocol):
    """The slice of `zelinqa.AsyncZelinqaClient` this server uses."""

    async def create_session(
        self,
        *,
        client_reference: str | None = ...,
        max_turns: int | None = ...,
        initial_history: Sequence[Mapping[str, Any]] | None = ...,
        attributes: Mapping[str, str | Sequence[str]] | None = ...,
    ) -> Any: ...

    async def next(
        self,
        session_id: str,
        *,
        state_version: int,
        previous_turn: Mapping[str, Any] | None = ...,
        context_update: Mapping[str, Any] | None = ...,
        client_updates: Mapping[str, Any] | None = ...,
        selection: Mapping[str, Any] | None = ...,
    ) -> Any: ...

    async def apply_events(
        self,
        session_id: str,
        *,
        state_version: int,
        context_update: Mapping[str, Any] | None = ...,
        client_updates: Mapping[str, Any] | None = ...,
    ) -> Any: ...

    async def get_session(self, session_id: str) -> Any: ...

    async def submit_feedback(
        self,
        session_id: str,
        *,
        result: FeedbackResult,
        label: str | None = ...,
        metadata: Mapping[str, Any] | None = ...,
    ) -> Any: ...

    async def aclose(self) -> None: ...


ClientFactory = Callable[[], ZelinqaRuntimeClient]


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a number, got {raw!r}") from error


def _env_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from error


def api_key_is_configured() -> bool:
    """True when `ZELINQA_API_KEY` holds something usable."""

    return bool(os.environ.get("ZELINQA_API_KEY", "").strip())


def default_client_factory() -> ZelinqaRuntimeClient:
    """Build the async SDK client from the environment.

    `ZELINQA_API_KEY` is required. `ZELINQA_BASE_URL`, `ZELINQA_TIMEOUT_SECONDS` and
    `ZELINQA_MAX_RETRIES` are optional and fall back to the SDK defaults. The key is
    read here and nowhere else, and is never logged or returned.
    """

    from zelinqa import AsyncZelinqaClient  # imported lazily: tests inject a fake client

    # No cast: mypy checks structurally that the SDK client still satisfies
    # ZelinqaRuntimeClient, so a signature drift in `zelinqa` fails the type check here.
    return AsyncZelinqaClient(**_client_options())


def default_configuration_factory() -> ConfigurationReader:
    """Build the configuration client from the same environment as the runtime one."""

    from zelinqa import AsyncZelinqaConfigurationClient

    return AsyncZelinqaConfigurationClient(**_client_options())


def _client_options() -> dict[str, Any]:
    if not api_key_is_configured():
        raise MissingAPIKeyError("ZELINQA_API_KEY is not set")

    options: dict[str, Any] = {}
    base_url = os.environ.get("ZELINQA_BASE_URL", "").strip()
    if base_url:
        options["base_url"] = base_url
    timeout = _env_float("ZELINQA_TIMEOUT_SECONDS")
    if timeout is not None:
        options["timeout"] = timeout
    max_retries = _env_int("ZELINQA_MAX_RETRIES")
    if max_retries is not None:
        options["max_retries"] = max_retries
    return options


class _ServerState:
    """Lazily built SDK client plus the last `state_version` per session.

    The version map is an ergonomic convenience, never a way to hide a conflict:
    a rejected version is surfaced to the host and the stale entry is dropped so
    the next call reads the session again instead of replaying it.
    """

    def __init__(self, client_factory: ClientFactory) -> None:
        self._client_factory = client_factory
        self._client: ZelinqaRuntimeClient | None = None
        self._lock = anyio.Lock()
        self._versions: dict[str, int] = {}

    async def client(self) -> ZelinqaRuntimeClient:
        if self._client is None:
            async with self._lock:
                if self._client is None:
                    try:
                        self._client = self._client_factory()
                    except MissingAPIKeyError as error:
                        raise ToolError(AUTH_MESSAGE) from error
                    except ImportError as error:
                        raise ToolError(
                            "sdk_unavailable: the official Zelinqa SDK could not be loaded "
                            f"({error}). Reinstall zelinqa-mcp so that `zelinqa` 1.x is present."
                        ) from error
                    except (ValueError, ZelinqaAPIError, ZelinqaConnectionError) as error:
                        raise tool_error_for(error) from error
        return self._client

    async def aclose(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    def tracked_version(self, session_id: str) -> int | None:
        return self._versions.get(session_id)

    def forget(self, session_id: str) -> None:
        self._versions.pop(session_id, None)

    def remember(self, payload: Mapping[str, Any]) -> None:
        session_id = payload.get("session_id")
        version = state_version_of(payload)
        if isinstance(session_id, str) and session_id and version is not None:
            # This is only a version cache: eviction triggers a fresh API read.
            if session_id not in self._versions and len(self._versions) >= 128:
                self._versions.pop(next(iter(self._versions)))
            self._versions[session_id] = version


async def _resolve_state_version(
    state: _ServerState,
    client: ZelinqaRuntimeClient,
    session_id: str,
    explicit: int | None,
) -> int:
    """Explicit wins; otherwise use the tracked version, else read the session."""

    if explicit is not None:
        return explicit
    tracked = state.tracked_version(session_id)
    if tracked is not None:
        return tracked
    payload = await _invoke(state, client.get_session(session_id))
    version = state_version_of(payload)
    if version is None:
        raise ToolError(
            "unknown_state_version: the session state carried no versions.state_version; "
            "call zelinqa_get_session and pass state_version explicitly"
        )
    return version


async def _invoke(
    state: _ServerState,
    call: Awaitable[Any],
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Await an SDK call, translate its failures, track the returned version."""

    try:
        response = await call
    except ZelinqaAPIError as error:
        if session_id is not None and getattr(error, "code", None) == "state_version_conflict":
            state.forget(session_id)
        raise tool_error_for(error) from error
    except (ZelinqaConnectionError, ValidationError, ValueError) as error:
        raise tool_error_for(error) from error

    payload = to_payload(response)
    state.remember(payload)
    return with_state_version(payload)


async def _invoke_as(
    output: type[OutputT],
    state: _ServerState,
    call: Awaitable[Any],
    *,
    session_id: str | None = None,
) -> OutputT:
    """`_invoke`, validated into the published output model of the tool."""

    return output.model_validate(await _invoke(state, call, session_id=session_id))


def build_advanced_server(
    client_factory: ClientFactory | None = None,
    *,
    log_level: str | None = None,
    configuration_factory: ConfigurationFactory | None = None,
) -> MCPServer[None]:
    """Build the MCP server.

    `client_factory` is the injection point: tests pass a fake async client, and
    production uses `default_client_factory`, which reads `ZELINQA_API_KEY` from the
    environment. The client is created on the first tool call and closed on
    shutdown.

    Bind address and port are not settings of the server: they belong to the
    streamable-http transport and are passed to `run()`.
    """

    state = _ServerState(client_factory or default_client_factory)
    configuration = ConfigurationAccess(configuration_factory or default_configuration_factory)

    @asynccontextmanager
    async def lifespan(_: MCPServer[None]) -> AsyncIterator[None]:
        try:
            yield None
        finally:
            await state.aclose()
            await configuration.aclose()

    settings: dict[str, Any] = {"lifespan": lifespan}
    if log_level is not None:
        settings["log_level"] = log_level

    server: MCPServer[None] = ZelinqaServer(
        SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        **settings,
    )

    @server.tool(
        name="zelinqa_create_session",
        title="Create session",
        description=_CREATE_SESSION_DESCRIPTION,
        annotations=WRITES,
    )
    async def zelinqa_create_session(
        client_reference: Annotated[
            str | None,
            Field(
                default=None,
                max_length=128,
                description="Your own opaque reference, returned as is for correlation.",
            ),
        ] = None,
        max_turns: Annotated[
            int | None,
            Field(
                default=None,
                ge=1,
                le=100,
                description="Overrides the configured soft turn limit for this session.",
            ),
        ] = None,
        initial_history: Annotated[
            list[InitialHistoryItemInput] | None,
            Field(
                default=None,
                max_length=100,
                description=(
                    "Only for a conversation that started outside Zelinqa: read once to "
                    "build the initial state, never stored or returned."
                ),
            ),
        ] = None,
        attributes: VisitorAttributes | None = None,
    ) -> SessionStateOutput:
        client = await state.client()
        return await _invoke_as(
            SessionStateOutput,
            state,
            client.create_session(
                client_reference=client_reference,
                max_turns=max_turns,
                initial_history=(
                    [item.wire() for item in initial_history]
                    if initial_history is not None
                    else None
                ),
                # The SDK leaves `attributes` out of the request when it is None.
                attributes=attributes,
            ),
        )

    @server.tool(
        name="zelinqa_resume_session",
        title="Resume session",
        description=_RESUME_SESSION_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def zelinqa_resume_session(session_id: SessionId) -> SessionStateOutput:
        client = await state.client()
        return await _invoke_as(SessionStateOutput, state, client.get_session(session_id))

    @server.tool(
        name="zelinqa_next",
        title="Next questions",
        description=_NEXT_DESCRIPTION,
        annotations=WRITES,
    )
    async def zelinqa_next(
        session_id: SessionId,
        state_version: StateVersion = None,
        previous_turn: Annotated[
            PreviousTurnInput | None,
            Field(
                default=None,
                description=(
                    "The turn that just happened: the question you asked and the "
                    "person's reply. Omit it on the first turn."
                ),
            ),
        ] = None,
        context_update: ContextUpdateInput | None = None,
        client_updates: ClientUpdatesInput | None = None,
        selection: Annotated[
            SelectionInput | None,
            Field(
                default=None,
                description=(
                    "Constraints for this call only, for example to force closed "
                    "questions or to stay inside a dimension."
                ),
            ),
        ] = None,
    ) -> NextOutput:
        client = await state.client()
        version = await _resolve_state_version(state, client, session_id, state_version)
        return await _invoke_as(
            NextOutput,
            state,
            client.next(
                session_id,
                state_version=version,
                previous_turn=previous_turn.wire() if previous_turn else None,
                context_update=context_update.wire() if context_update else None,
                client_updates=client_updates.wire() if client_updates else None,
                selection=selection.wire() if selection else None,
            ),
            session_id=session_id,
        )

    @server.tool(
        name="zelinqa_apply_events",
        title="Apply events",
        description=_APPLY_EVENTS_DESCRIPTION,
        annotations=WRITES,
    )
    async def zelinqa_apply_events(
        session_id: SessionId,
        state_version: StateVersion = None,
        context_update: ContextUpdateInput | None = None,
        client_updates: ClientUpdatesInput | None = None,
    ) -> SessionStateOutput:
        if context_update is None and client_updates is None:
            raise ToolError(
                "invalid_request: zelinqa_apply_events needs context_update or client_updates"
            )
        client = await state.client()
        version = await _resolve_state_version(state, client, session_id, state_version)
        return await _invoke_as(
            SessionStateOutput,
            state,
            client.apply_events(
                session_id,
                state_version=version,
                context_update=context_update.wire() if context_update else None,
                client_updates=client_updates.wire() if client_updates else None,
            ),
            session_id=session_id,
        )

    @server.tool(
        name="zelinqa_get_session",
        title="Get session",
        description=_GET_SESSION_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def zelinqa_get_session(session_id: SessionId) -> SessionStateOutput:
        client = await state.client()
        return await _invoke_as(SessionStateOutput, state, client.get_session(session_id))

    @server.tool(
        name="zelinqa_describe",
        title="Describe project",
        description=DESCRIBE_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def zelinqa_describe() -> ProjectDescription:
        return await configuration.describe()

    @server.tool(
        name="zelinqa_submit_feedback",
        title="Submit feedback",
        description=_SUBMIT_FEEDBACK_DESCRIPTION,
        annotations=WRITES,
    )
    async def zelinqa_submit_feedback(
        session_id: SessionId,
        result: Annotated[
            FeedbackResult,
            Field(description="success, partial or failure."),
        ],
        label: Annotated[
            str | None,
            Field(default=None, max_length=128, description="Your own business outcome name."),
        ] = None,
        metadata: Annotated[
            dict[str, MetadataValue] | None,
            Field(
                default=None,
                description=(
                    "Short correlation facts only: string, number, boolean or null values. "
                    "No conversation content."
                ),
            ),
        ] = None,
    ) -> FeedbackResponse:
        client = await state.client()
        return await _invoke_as(
            FeedbackResponse,
            state,
            client.submit_feedback(
                session_id,
                result=result,
                label=label,
                metadata=metadata,
            ),
        )

    # The decorators register the tools; the names are kept for introspection.
    _ = (
        zelinqa_create_session,
        zelinqa_resume_session,
        zelinqa_next,
        zelinqa_apply_events,
        zelinqa_get_session,
        zelinqa_describe,
        zelinqa_submit_feedback,
    )
    return server


def build_server(
    client_factory: ClientFactory | None = None,
    *,
    log_level: str | None = None,
    advanced: bool = False,
    configuration_factory: ConfigurationFactory | None = None,
) -> MCPServer[None]:
    """Business tools by default; the technical surface is explicitly opt-in."""
    if advanced:
        return build_advanced_server(
            client_factory, log_level=log_level, configuration_factory=configuration_factory
        )
    from .business import build_business_server

    return build_business_server(
        client_factory or default_client_factory,
        log_level=log_level,
        configuration_factory=configuration_factory or default_configuration_factory,
    )
