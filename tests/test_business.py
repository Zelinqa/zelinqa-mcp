import copy
import json

import anyio
import pytest
from mcp.client import Client
from zelinqa.errors import (
    ZelinqaAPIError,
    ZelinqaConnectionError,
    ZelinqaServerError,
    ZelinqaStateVersionConflictError,
)

from zelinqa_mcp.business import GUIDE, INTEGRATION_CHECK, build_business_server
from zelinqa_mcp.server import build_server

from .conftest import error_text, structured
from .contract_examples import (
    ARRET_SANS_QUESTION,
    DECISION_APRES_MAX_TURNS,
    DECISION_NORMALE,
    SESSION_NEUVE,
)
from .fakes import FakeRuntimeClient


def fixture_client():
    return (
        FakeRuntimeClient().queue("create_session", SESSION_NEUVE).queue("next", DECISION_NORMALE)
    )


def pending_state():
    state = copy.deepcopy(SESSION_NEUVE)
    state["pending_decision"] = {
        "decision_id": DECISION_NORMALE["decision_id"],
        "candidates": copy.deepcopy(DECISION_NORMALE["candidates"]),
    }
    for field in ("versions", "turn_count", "turns_remaining", "progress"):
        state[field] = copy.deepcopy(DECISION_NORMALE[field])
    return state


async def test_default_tools_do_not_expose_ids_and_loop_has_no_extra_reads():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        tools = await client.list_tools()
        assert {t.name for t in tools.tools} == {
            "zelinqa_start",
            "zelinqa_next_question",
            "zelinqa_add_context",
            "zelinqa_adjust",
            "zelinqa_status",
            "zelinqa_feedback",
            "zelinqa_forget",
            "zelinqa_describe",
        }
        schemas = json.dumps([t.input_schema for t in tools.tools])
        for forbidden in ["session_id", "decision_id", "state_version", "question_id", "choice_id"]:
            assert forbidden not in schemas
        started = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        assert started["questions"][0]["text"]
        assert len(fake.calls_to("create_session")) == 1
        assert len(fake.calls_to("next")) == 1
        result = structured(
            await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
        )
        assert result["questions"][0]["text"]
        assert result == started
        assert (
            structured(await client.call_tool("zelinqa_start", {"conversation": "demo"})) == started
        )
        assert "warnings" in result and "degraded_reasons" in result
        for hidden in ["session_id", "decision_id", "target_ids", "choice_id", "state_version"]:
            assert hidden not in json.dumps(result)
        await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
        assert len(fake.calls_to("next")) == 1
        structured(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "user_text": "Pour mon salon"}
            )
        )
        call = fake.calls_to("next")[-1].kwargs
        turn = call["previous_turn"].model_dump(exclude_none=True)
        assert turn["decision_id"] == DECISION_NORMALE["decision_id"]
        assert "outcome" not in turn
        assert not fake.calls_to("get_session")


async def test_adjust_maps_business_updates_without_consuming_a_turn():
    updated = pending_state()
    updated["versions"]["state_version"] += 1
    updated["progress"]["objective"]["client_override"] = {"status": "achieved"}
    updated["progress"]["objective"]["effective_status"] = "covered"
    fake = fixture_client().queue("apply_events", updated)

    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        result = structured(
            await client.call_tool(
                "zelinqa_adjust",
                {
                    "conversation": "demo",
                    "dimensions": [
                        {"id": "so_besoin", "status": "achieved"},
                        {"id": "so_budget", "status": "not_achieved"},
                        {"id": "so_livraison", "status": "excluded"},
                    ],
                    "data": [
                        {"id": "annual_budget", "value": 2500},
                        {"id": "old_value", "operation": "unset"},
                        {"id": "not_relevant", "operation": "not_applicable"},
                    ],
                    "objective": "achieved",
                },
            )
        )

    assert result["turn_count"] == DECISION_NORMALE["turn_count"]
    assert result["progress"]["effective_status"] == "covered"
    assert "state_version" not in json.dumps(result)
    assert len(fake.calls_to("next")) == 1
    sent = fake.calls_to("apply_events")[0].kwargs
    assert sent["state_version"] == DECISION_NORMALE["versions"]["state_version"]
    assert sent["context_update"] is None
    assert sent["client_updates"] == {
        "dimensions": [
            {"id": "so_besoin", "operation": "set", "status": "achieved"},
            {"id": "so_budget", "operation": "set", "status": "not_achieved"},
            {"id": "so_livraison", "operation": "exclude"},
        ],
        "data": [
            {"id": "annual_budget", "operation": "set", "value": 2500},
            {"id": "old_value", "operation": "unset"},
            {"id": "not_relevant", "operation": "not_applicable"},
        ],
        "objective": {"operation": "set", "status": "achieved"},
    }


async def test_adjust_preserves_a_pending_question_in_the_returned_view():
    updated = copy.deepcopy(SESSION_NEUVE)
    updated["pending_decision"] = {
        "decision_id": DECISION_NORMALE["decision_id"],
        "candidates": DECISION_NORMALE["candidates"],
    }
    updated["turn_count"] = DECISION_NORMALE["turn_count"]
    updated["turns_remaining"] = DECISION_NORMALE["turns_remaining"]
    updated["versions"]["state_version"] = 5
    fake = (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", DECISION_NORMALE)
        .queue("apply_events", updated)
    )

    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        pending = structured(
            await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
        )
        adjusted = structured(
            await client.call_tool(
                "zelinqa_adjust", {"conversation": "demo", "objective": "not_achieved"}
            )
        )

    assert adjusted["questions"] == pending["questions"]
    assert adjusted["turn_count"] == pending["turn_count"]
    assert len(fake.calls_to("next")) == 1


def replaced_state():
    """State after `/events` replaced the pending decision with a different question."""
    state = pending_state()
    state["versions"]["state_version"] += 1
    replacement = copy.deepcopy(DECISION_NORMALE["candidates"][1])
    replacement["rank"] = 1
    state["pending_decision"] = {"decision_id": "dec_8b31", "candidates": [replacement]}
    return state


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("zelinqa_adjust", {"data": [{"id": "annual_budget", "value": 2500}]}),
        ("zelinqa_add_context", {"summary": "The budget is 2,500 euros."}),
    ],
)
async def test_out_of_turn_update_returns_the_replacement_question(tool, arguments):
    fake = (
        fixture_client().queue("apply_events", replaced_state()).queue("next", ARRET_SANS_QUESTION)
    )

    async with Client(build_server(lambda: fake)) as client:
        started = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        assert started["questions"][0]["text"] == DECISION_NORMALE["candidates"][0]["text"]
        updated = structured(await client.call_tool(tool, {"conversation": "demo", **arguments}))
        assert [question["text"] for question in updated["questions"]] == [
            DECISION_NORMALE["candidates"][1]["text"]
        ]
        assert updated["turn_count"] == DECISION_NORMALE["turn_count"]
        assert "dec_8b31" not in json.dumps(updated)

        # Without a reply, the replacement question is redisplayed locally.
        again = structured(
            await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
        )
        assert again["questions"] == updated["questions"]
        assert len(fake.calls_to("next")) == 1

        # The reply is attached to the replacement decision, not the earlier one.
        await client.call_tool(
            "zelinqa_next_question",
            {"conversation": "demo", "choice_labels": ["Dans le mois"]},
        )

    turn = fake.calls_to("next")[-1].kwargs["previous_turn"].model_dump(exclude_none=True)
    assert turn["decision_id"] == "dec_8b31"
    assert turn["question_id"] == "q_delai"
    assert turn["structured_answer"]["choice_ids"] == ["choice_1m"]


CORRECTIONS = [
    pytest.param("zelinqa_adjust", {"data": [{"id": "annual_budget", "value": 2500}]}, id="adjust"),
    pytest.param(
        "zelinqa_add_context", {"summary": "The budget is 2,500 euros."}, id="add_context"
    ),
]


def reopened_state(**overrides):
    """State after a correction sent once the conversation had stopped.

    `/events` sets the session back to active, but selects no question.
    """
    state = copy.deepcopy(SESSION_NEUVE)
    for field in ("versions", "turn_count", "turns_remaining", "progress"):
        state[field] = copy.deepcopy(ARRET_SANS_QUESTION[field])
    state["versions"]["state_version"] += 1
    return {**state, **overrides}


def decision_after(state):
    decision = copy.deepcopy(DECISION_NORMALE)
    for field in ("turn_count", "turns_remaining"):
        decision[field] = state[field]
    decision["versions"]["state_version"] = state["versions"]["state_version"] + 1
    return decision


def stopped_client(*events):
    """A conversation whose first `/next` answers `no_question_available`."""
    return (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", ARRET_SANS_QUESTION)
        .queue("apply_events", *events)
    )


@pytest.mark.parametrize(("tool", "arguments"), CORRECTIONS)
async def test_a_correction_after_no_question_available_returns_a_question(tool, arguments):
    reopened = reopened_state()
    fake = stopped_client(reopened).queue("next", decision_after(reopened), ARRET_SANS_QUESTION)

    async with Client(build_server(lambda: fake)) as client:
        stopped = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        assert stopped["action"] == "stop"
        assert stopped["stop_reason"] == "no_question_available"

        corrected = structured(await client.call_tool(tool, {"conversation": "demo", **arguments}))
        assert [question["text"] for question in corrected["questions"]] == [
            candidate["text"] for candidate in DECISION_NORMALE["candidates"]
        ]
        assert corrected["action"] == "ask"
        assert corrected["stop_reason"] is None
        assert corrected["turn_count"] == stopped["turn_count"]
        assert corrected["turns_remaining"] == stopped["turns_remaining"]

        # The question is requested once, on the updated state, with no reply in it.
        assert len(fake.calls_to("apply_events")) == 1
        assert len(fake.calls_to("next")) == 2
        requested = fake.calls_to("next")[-1].kwargs
        assert requested["state_version"] == reopened["versions"]["state_version"]
        assert requested["previous_turn"] is None
        assert requested["context_update"] is None
        assert requested["client_updates"] is None

        # The conversation goes on: the reply is attached to the new question.
        structured(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "user_text": "2,500 euros"}
            )
        )
    turn = fake.calls_to("next")[-1].kwargs["previous_turn"]
    assert turn.decision_id == DECISION_NORMALE["decision_id"]


@pytest.mark.parametrize("status", ["completed", "stopped"])
@pytest.mark.parametrize(("tool", "arguments"), CORRECTIONS)
async def test_an_update_requests_no_question_for_a_finished_conversation(tool, arguments, status):
    fake = stopped_client(reopened_state(status=status))

    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        result = structured(await client.call_tool(tool, {"conversation": "demo", **arguments}))

    assert result["questions"] == []
    assert result["status"] == status
    assert len(fake.calls_to("next")) == 1, "only the first question was requested"


@pytest.mark.parametrize(("tool", "arguments"), CORRECTIONS)
async def test_an_update_requests_no_question_when_one_is_pending(tool, arguments):
    fake = fixture_client().queue("apply_events", updated_state())

    async with Client(build_server(lambda: fake)) as client:
        started = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        result = structured(await client.call_tool(tool, {"conversation": "demo", **arguments}))

    assert result["questions"] == started["questions"]
    assert result["status"] == "active"
    assert len(fake.calls_to("next")) == 1, "only the first question was requested"


@pytest.mark.parametrize("stop", [ARRET_SANS_QUESTION, DECISION_APRES_MAX_TURNS])
async def test_an_update_that_reopens_nothing_returns_the_stop_and_never_loops(stop):
    fake = stopped_client(reopened_state()).queue("next", stop)

    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        structured(await client.call_tool("zelinqa_start", args))
        result = structured(await client.call_tool("zelinqa_adjust", {**args, "summary": "Hi."}))
        assert result["questions"] == []
        assert result["action"] == "stop"
        assert result["stop_reason"] == stop["stop_reason"]
        assert len(fake.calls_to("next")) == 2

        # The stop is known: asking again does not call the API.
        for tool in ("zelinqa_start", "zelinqa_next_question"):
            assert structured(await client.call_tool(tool, args)) == result
    assert len(fake.calls_to("next")) == 2


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ZelinqaConnectionError("Network interrupted"), "connection_error"),
        (ZelinqaServerError("boom", status_code=500, code="internal_error"), "internal_error"),
        # A refusal of `/next` says nothing about the update, already applied.
        (ZelinqaAPIError("refused", status_code=422, code="invalid_state"), "invalid_state"),
    ],
)
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        *CORRECTIONS,
        pytest.param("zelinqa_start", {"attributes": {"Customer type": "Business"}}, id="start"),
    ],
)
async def test_a_failed_question_after_an_update_never_replays_the_update(
    tool, arguments, failure, code
):
    reopened = reopened_state(attributes=[KNOWN_ATTRIBUTE])
    fake = (
        stopped_client(reopened)
        .queue("next", failure, decision_after(reopened))
        .queue("get_session", reopened)
    )

    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        structured(await client.call_tool("zelinqa_start", args))
        message = error_text(await client.call_tool(tool, {**args, **arguments}))
        assert code in message
        assert "the update was applied: do not send it again" in message
        assert "zelinqa_status" in message

        # An immediate retry is refused before the API.
        assert "refresh_required" in error_text(await client.call_tool(tool, {**args, **arguments}))
        assert len(fake.calls_to("apply_events")) == 1

        # Reading the state shows the update; the question is then requested again.
        status = structured(await client.call_tool("zelinqa_status", args))
        assert status["status"] == "active"
        assert status["questions"] == []
        assert status["attributes"] == [KNOWN_ATTRIBUTE]
        result = structured(await client.call_tool("zelinqa_next_question", args))
        assert result["action"] == "ask"
        assert result["questions"]

    assert len(fake.calls_to("apply_events")) == 1
    assert [call.kwargs["state_version"] for call in fake.calls_to("next")] == [
        SESSION_NEUVE["versions"]["state_version"],
        reopened["versions"]["state_version"],
        reopened["versions"]["state_version"],
    ]


async def test_a_question_whose_response_was_lost_is_found_by_status():
    reopened = reopened_state()
    fake = (
        stopped_client(reopened)
        .queue("next", ZelinqaConnectionError("Response lost"))
        .queue("get_session", pending_state())
    )

    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        structured(await client.call_tool("zelinqa_start", args))
        error_text(await client.call_tool("zelinqa_adjust", {**args, "summary": "Hi."}))
        status = structured(await client.call_tool("zelinqa_status", args))
        assert status["questions"]
        assert structured(await client.call_tool("zelinqa_next_question", args)) == status

    assert len(fake.calls_to("next")) == 2, "the pending question is not requested again"


async def test_adjust_rejects_missing_or_ambiguous_updates_before_api_call():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        for arguments in [{}, {"dimensions": [{"id": "so_budget", "status": "excluded"}] * 2}]:
            assert "invalid_request" in error_text(
                await client.call_tool("zelinqa_adjust", {"conversation": "demo", **arguments})
            )
        for arguments in [
            {"data": [{"id": "budget", "operation": "unset", "value": 5}]},
            {"data": [{"id": "budget", "operation": "set"}]},
            {"data": [{"id": "", "value": 5}]},
        ]:
            message = error_text(
                await client.call_tool("zelinqa_adjust", {"conversation": "demo", **arguments})
            )
            assert "invalid_request" in message
            assert "data.0" in message
    assert not fake.calls_to("apply_events")


async def test_adjust_conflict_requires_refresh_before_retry():
    conflict = ZelinqaStateVersionConflictError(
        "session has changed", status_code=409, code="state_version_conflict"
    )
    refreshed = pending_state()
    refreshed["versions"]["state_version"] += 1
    fake = (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", DECISION_NORMALE)
        .queue("apply_events", conflict, refreshed)
        .queue("get_session", refreshed)
    )
    arguments = {"conversation": "demo", "objective": "not_achieved"}

    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        assert "call zelinqa_status" in error_text(
            await client.call_tool("zelinqa_adjust", arguments)
        )
        assert "refresh_required" in error_text(await client.call_tool("zelinqa_adjust", arguments))
        structured(await client.call_tool("zelinqa_status", {"conversation": "demo"}))
        structured(await client.call_tool("zelinqa_adjust", arguments))

    assert len(fake.calls_to("apply_events")) == 2
    assert [call.kwargs["state_version"] for call in fake.calls_to("apply_events")] == [4, 5]


async def test_capacity_no_silent_eviction_and_forget_not_delete():
    fake = fixture_client()
    async with Client(build_business_server(lambda: fake, capacity=1)) as client:
        await client.call_tool("zelinqa_start", {"conversation": "a"})
        await client.call_tool("zelinqa_start", {"conversation": "a"})
        assert len(fake.calls_to("create_session")) == 1
        assert "capacity_reached" in error_text(
            await client.call_tool("zelinqa_start", {"conversation": "b"})
        )
        result = structured(await client.call_tool("zelinqa_forget", {"conversation": "a"}))
        assert result == {"forgotten_locally": True, "server_data_deleted": False}
        structured(await client.call_tool("zelinqa_start", {"conversation": "b"}))
        assert "unknown_conversation" in error_text(
            await client.call_tool("zelinqa_status", {"conversation": "a"})
        )


async def test_two_conversations_never_mix():
    a, b = copy.deepcopy(SESSION_NEUVE), copy.deepcopy(SESSION_NEUVE)
    a["session_id"], b["session_id"] = "session-a", "session-b"
    da, db = copy.deepcopy(DECISION_NORMALE), copy.deepcopy(DECISION_NORMALE)
    da["session_id"], db["session_id"] = "session-a", "session-b"
    da["decision_id"], db["decision_id"] = "decision-a", "decision-b"
    fake = FakeRuntimeClient().queue("create_session", a, b).queue("next", da, db, da, db)
    async with Client(build_server(lambda: fake)) as client:
        for name in ["a", "b"]:
            await client.call_tool("zelinqa_start", {"conversation": name})
            await client.call_tool("zelinqa_next_question", {"conversation": name})
        for name in ["a", "b"]:
            structured(
                await client.call_tool(
                    "zelinqa_next_question", {"conversation": name, "user_text": "Hello"}
                )
            )
        answers = fake.calls_to("next")[-2:]
        assert [c.kwargs["session_id"] for c in answers] == ["session-a", "session-b"]
        assert [c.kwargs["previous_turn"].decision_id for c in answers] == [
            "decision-a",
            "decision-b",
        ]


async def test_invalid_answer_can_be_corrected_without_refresh_or_state_loss():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        first = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        assert "requires user_text" in error_text(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "outcome": "asked_answered"}
            )
        )
        assert len(fake.calls_to("next")) == 1
        assert (
            structured(await client.call_tool("zelinqa_next_question", {"conversation": "demo"}))
            == first
        )
        structured(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "user_text": "Hi"}
            )
        )
        assert len(fake.calls_to("next")) == 2
        assert not fake.calls_to("get_session")


async def test_host_resumes_by_environment_not_model_id(monkeypatch):
    monkeypatch.setenv("ZELINQA_SESSION_ID", "host-owned-id")
    monkeypatch.setenv("ZELINQA_CONVERSATION", "resume-demo")
    fake = fixture_client().queue("get_session", SESSION_NEUVE)
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "resume-demo"}))
        assert fake.calls_to("get_session")[0].kwargs["session_id"] == "host-owned-id"
        assert not fake.calls_to("create_session")


async def test_prompts_and_resource_are_readable_without_api_calls():
    fake = FakeRuntimeClient()
    async with Client(build_server(lambda: fake)) as client:
        prompts = await client.list_prompts()
        assert {p.name for p in prompts.prompts} == {"zelinqa_integration_check"}
        assert not prompts.prompts[0].arguments
        prompt = await client.get_prompt("zelinqa_integration_check")
        assert prompt.messages[0].content.text == INTEGRATION_CHECK
        resources = await client.list_resources()
        assert str(resources.resources[0].uri) == "zelinqa://guide"
        resource = await client.read_resource("zelinqa://guide")
        assert resource.contents[0].text == GUIDE
        assert client.instructions == GUIDE
        assert not fake.calls


@pytest.mark.parametrize(
    "answer", [{"outcome": "asked_answered"}, {"user_text": "   "}, {"assistant_text": "Question?"}]
)
async def test_open_answer_without_actual_words_rejected_before_runtime_call(answer):
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        structured(await client.call_tool("zelinqa_next_question", {"conversation": "demo"}))
        result = await client.call_tool("zelinqa_next_question", {"conversation": "demo", **answer})
        assert "requires user_text" in error_text(result)
        assert len(fake.calls_to("next")) == 1


@pytest.mark.parametrize("kind", ["open", "single_choice", "multiple_choice", "semi_open"])
@pytest.mark.parametrize("outcome", ["asked_no_answer", "refused"])
async def test_unanswered_outcome_accepted_without_text(kind, outcome):
    decision = copy.deepcopy(DECISION_NORMALE)
    decision["candidates"][0]["type"] = kind
    fake = FakeRuntimeClient().queue("create_session", SESSION_NEUVE).queue("next", decision)
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        structured(await client.call_tool("zelinqa_next_question", {"conversation": "demo"}))
        structured(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "outcome": outcome}
            )
        )
    turn = fake.calls_to("next")[-1].kwargs["previous_turn"]
    assert len(fake.calls_to("next")) == 2
    assert turn.outcome == outcome
    assert turn.user_text is None


@pytest.mark.parametrize(
    "kind,answer",
    [
        ("open", {"user_text": "We need to qualify requests"}),
        ("single_choice", {"choice_labels": ["Email"]}),
        ("semi_open", {"choice_labels": ["Email"]}),
        ("semi_open", {"choice_labels": ["Email"], "free_text": "Also by mail"}),
    ],
)
async def test_valid_answer_forms_keep_the_business_loop(kind, answer):
    decision = copy.deepcopy(DECISION_NORMALE)
    decision["candidates"][0]["type"] = kind
    decision["candidates"][0]["choices"] = [{"choice_id": "email", "label": "Email"}]
    fake = FakeRuntimeClient().queue("create_session", SESSION_NEUVE).queue("next", decision)
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        structured(await client.call_tool("zelinqa_next_question", {"conversation": "demo"}))
        result = structured(
            await client.call_tool("zelinqa_next_question", {"conversation": "demo", **answer})
        )
        assert "questions" in result and "turn_count" in result
    assert len(fake.calls_to("next")) == 2


async def test_answer_requirement_is_exposed_in_tool_and_guide():
    fake = FakeRuntimeClient()
    async with Client(build_server(lambda: fake)) as client:
        tools = await client.list_tools()
        description = next(t.description for t in tools.tools if t.name == "zelinqa_next_question")
        resource = await client.read_resource("zelinqa://guide")
        for text in (description, resource.contents[0].text):
            assert "person's words" in text
            assert "asked_no_answer" in text
            assert "refused" in text
        assert not fake.calls


async def test_same_conversation_concurrent_requests_are_rejected():
    entered, release = anyio.Event(), anyio.Event()

    class SlowClient(FakeRuntimeClient):
        async def next(self, *args, **kwargs):
            if kwargs.get("previous_turn") is not None:
                entered.set()
                await release.wait()
            return await super().next(*args, **kwargs)

    fake = SlowClient().queue("create_session", SESSION_NEUVE).queue("next", DECISION_NORMALE)
    async with Client(build_server(lambda: fake)) as client:
        await client.call_tool("zelinqa_start", {"conversation": "demo"})

        async def first():
            structured(
                await client.call_tool(
                    "zelinqa_next_question", {"conversation": "demo", "user_text": "Hi"}
                )
            )

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            await entered.wait()
            try:
                assert "conversation_busy" in error_text(
                    await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
                )
                assert "conversation_busy" in error_text(
                    await client.call_tool("zelinqa_start", {"conversation": "demo"})
                )
            finally:
                release.set()
        assert len(fake.calls_to("next")) == 2


async def test_answer_without_pending_question_is_an_error_and_stop_is_cached():
    fake = (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", ARRET_SANS_QUESTION)
    )
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        stopped = structured(await client.call_tool("zelinqa_start", args))
        assert stopped["action"] == "stop"
        assert "No pending question" in error_text(
            await client.call_tool(
                "zelinqa_next_question",
                dict(args, user_text="Hello"),
            )
        )
        for tool in ("zelinqa_start", "zelinqa_next_question"):
            assert structured(await client.call_tool(tool, args)) == stopped
        assert len(fake.calls_to("next")) == 1


async def test_max_turns_stop_after_the_last_reply_is_final():
    fake = (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", DECISION_NORMALE, DECISION_APRES_MAX_TURNS)
    )
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        await client.call_tool("zelinqa_start", args)
        stopped = structured(
            await client.call_tool(
                "zelinqa_next_question", dict(args, user_text="Autour de 2 000 euros.")
            )
        )
        assert stopped["action"] == "stop"
        assert stopped["stop_reason"] == "max_turns_reached"
        assert stopped["questions"] == []
        assert stopped["turns_remaining"] == 0
        assert "No pending question" in error_text(
            await client.call_tool("zelinqa_next_question", dict(args, user_text="Encore"))
        )
        for tool in ("zelinqa_start", "zelinqa_next_question"):
            assert structured(await client.call_tool(tool, args)) == stopped
        assert len(fake.calls_to("next")) == 2


@pytest.mark.parametrize("status", ["active", "completed", "stopped"])
async def test_start_resumes_pending_or_terminal_state_without_next(monkeypatch, status):
    monkeypatch.setenv("ZELINQA_SESSION_ID", "host-owned-id")
    monkeypatch.setenv("ZELINQA_CONVERSATION", "demo")
    state = pending_state()
    state["status"] = status
    if status != "active":
        state["pending_decision"] = None
    fake = FakeRuntimeClient().queue("get_session", state)
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        first = structured(await client.call_tool("zelinqa_start", args))
        assert bool(first["questions"]) == (status == "active")
        assert structured(await client.call_tool("zelinqa_start", args)) == first
        assert len(fake.calls_to("get_session")) == 1
        assert not fake.calls_to("create_session") and not fake.calls_to("next")


async def test_first_question_failure_keeps_created_handle_until_refresh():
    fake = (
        FakeRuntimeClient()
        .queue("create_session", SESSION_NEUVE)
        .queue("next", ZelinqaConnectionError("Network interrupted"), DECISION_NORMALE)
        .queue("get_session", pending_state())
    )
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        assert "connection_error" in error_text(await client.call_tool("zelinqa_start", args))
        assert "refresh_required" in error_text(await client.call_tool("zelinqa_start", args))
        refreshed = structured(await client.call_tool("zelinqa_status", args))
        assert structured(await client.call_tool("zelinqa_start", args)) == refreshed
        assert len(fake.calls_to("create_session")) == 1
        assert len(fake.calls_to("next")) == 1


@pytest.mark.parametrize(
    "invalid",
    [
        {"choice_labels": ["Unknown"]},
        {"choice_labels": []},
        {"choice_labels": ["Dans le mois", "Dans le mois"]},
        {"free_text": "Only free text"},
        {"assistant_text": "Question?"},
    ],
)
async def test_invalid_reply_fields_do_not_turn_into_a_cached_read(invalid):
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        first = structured(await client.call_tool("zelinqa_start", args))
        assert "invalid_request" in error_text(
            await client.call_tool(
                "zelinqa_next_question",
                dict(args, candidate_rank=2, **invalid),
            )
        )
        assert structured(await client.call_tool("zelinqa_next_question", args)) == first
        structured(
            await client.call_tool(
                "zelinqa_next_question",
                dict(
                    args,
                    candidate_rank=2,
                    choice_labels=["Dans le mois"],
                    assistant_text="Within a month?",
                ),
            )
        )
        assert len(fake.calls_to("next")) == 2
        turn = fake.calls_to("next")[-1].kwargs["previous_turn"]
        assert turn.question_id == "q_delai"
        assert turn.assistant_text == "Within a month?"
        assert turn.structured_answer.choice_ids == ["choice_1m"]
        assert not fake.calls_to("get_session")


async def test_start_first_question_does_not_block_other_conversations():
    entered, release = anyio.Event(), anyio.Event()

    class SlowFirst(FakeRuntimeClient):
        async def next(self, session_id, **kwargs):
            if session_id == "session-a":
                entered.set()
                await release.wait()
            return await super().next(session_id, **kwargs)

    a, b = copy.deepcopy(SESSION_NEUVE), copy.deepcopy(SESSION_NEUVE)
    a["session_id"], b["session_id"] = "session-a", "session-b"
    fake = SlowFirst().queue("create_session", a, b).queue("next", DECISION_NORMALE)
    async with Client(build_server(lambda: fake)) as client:

        async def first():
            structured(await client.call_tool("zelinqa_start", {"conversation": "a"}))

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            await entered.wait()
            try:
                assert "conversation_busy" in error_text(
                    await client.call_tool("zelinqa_start", {"conversation": "a"})
                )
                with anyio.fail_after(2):
                    structured(await client.call_tool("zelinqa_start", {"conversation": "b"}))
            finally:
                release.set()
        assert len(fake.calls_to("create_session")) == 2
        assert len(fake.calls_to("next")) == 2


async def test_start_sends_known_attributes_with_the_new_session():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        structured(
            await client.call_tool(
                "zelinqa_start",
                {"conversation": "demo", "attributes": {"Customer type": "Business"}},
            )
        )

    assert fake.calls_to("create_session")[0].kwargs["attributes"] == {"Customer type": "Business"}
    assert not fake.calls_to("apply_events"), "no extra update for a new session"


async def test_start_applies_attributes_to_an_existing_conversation_without_a_turn():
    updated = pending_state()
    updated["versions"]["state_version"] += 1
    fake = fixture_client().queue("apply_events", updated)
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        result = structured(
            await client.call_tool(
                "zelinqa_start",
                {"conversation": "demo", "attributes": {"Customer type": "Individual"}},
            )
        )

    assert len(fake.calls_to("create_session")) == 1, "the same session is reused"
    sent = fake.calls_to("apply_events")[0].kwargs
    assert sent["client_updates"] == {"attributes": {"Customer type": "Individual"}}
    assert sent["context_update"] is None
    assert result["turn_count"] == DECISION_NORMALE["turn_count"]


async def test_adjust_sends_visitor_attributes():
    updated = pending_state()
    updated["versions"]["state_version"] += 1
    fake = fixture_client().queue("apply_events", updated)
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        structured(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "attributes": {"Interests": ["Law", "Health"]}},
            )
        )

    sent = fake.calls_to("apply_events")[0].kwargs
    assert sent["client_updates"] == {"attributes": {"Interests": ["Law", "Health"]}}


async def test_unknown_attribute_value_is_explained_to_the_host():
    fake = fixture_client().queue(
        "apply_events",
        ZelinqaAPIError(
            "Unknown value.",
            status_code=422,
            code="attribute_value_unknown",
            request_id="req_attr",
        ),
    )
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        message = error_text(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "attributes": {"Customer type": "Partner"}},
            )
        )

    assert "attribute_value_unknown" in message
    assert "use one of its choices" in message


def updated_state():
    state = pending_state()
    state["versions"]["state_version"] += 1
    return state


PYDANTIC_NOISE = ("validation error for", "errors.pydantic.dev", "Arguments", "pydantic")


async def test_adjust_summary_reports_context_without_a_turn():
    fake = fixture_client().queue("apply_events", updated_state())
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        result = structured(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "summary": "The budget is 2,500 euros."},
            )
        )

    sent = fake.calls_to("apply_events")[0].kwargs
    assert sent["context_update"] == {"mode": "summary", "text": "The budget is 2,500 euros."}
    assert sent["client_updates"] is None
    assert result["turn_count"] == DECISION_NORMALE["turn_count"]


async def test_adjust_sends_summary_and_known_data_in_one_update():
    fake = fixture_client().queue("apply_events", updated_state())
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        structured(
            await client.call_tool(
                "zelinqa_adjust",
                {
                    "conversation": "demo",
                    "summary": "Asked about delivery times.",
                    "attributes": {"Customer type": "Business"},
                },
            )
        )

    calls = fake.calls_to("apply_events")
    assert len(calls) == 1
    assert calls[0].kwargs["context_update"] == {
        "mode": "summary",
        "text": "Asked about delivery times.",
    }
    assert calls[0].kwargs["client_updates"] == {"attributes": {"Customer type": "Business"}}


async def test_deprecated_add_context_sends_the_same_request_as_adjust_summary():
    fake = fixture_client().queue("apply_events", updated_state())
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "a"}))
        structured(await client.call_tool("zelinqa_start", {"conversation": "b"}))
        structured(
            await client.call_tool("zelinqa_add_context", {"conversation": "a", "summary": "Hi."})
        )
        structured(
            await client.call_tool("zelinqa_adjust", {"conversation": "b", "summary": "Hi."})
        )

    deprecated, current = (call.kwargs for call in fake.calls_to("apply_events"))
    assert {k: v for k, v in deprecated.items() if k != "state_version"} == {
        k: v for k, v in current.items() if k != "state_version"
    }


async def test_adjust_without_anything_to_apply_is_refused_before_the_api():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        message = error_text(await client.call_tool("zelinqa_adjust", {"conversation": "demo"}))

    assert "invalid_request: provide summary, dimensions, data, objective or attributes" in message
    assert not fake.calls_to("apply_events")


async def test_the_view_has_the_same_keys_after_a_reply_an_update_and_a_read():
    fake = (
        fixture_client()
        .queue("apply_events", updated_state())
        .queue("get_session", updated_state())
    )
    async with Client(build_server(lambda: fake)) as client:
        after_reply = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        after_update = structured(
            await client.call_tool("zelinqa_adjust", {"conversation": "demo", "summary": "Hi."})
        )
        after_read = structured(await client.call_tool("zelinqa_status", {"conversation": "demo"}))

    keys = {
        "questions",
        "progress",
        "turn_count",
        "turns_remaining",
        "degraded",
        "action",
        "stop_reason",
        "status",
        "warnings",
        "degraded_reasons",
        "attributes",
    }
    assert set(after_reply) == set(after_update) == set(after_read) == keys
    assert after_reply["action"] == "ask"
    assert after_reply["status"] is None
    assert after_update["action"] is None
    assert after_update["status"] == "active"
    assert after_update["warnings"] == []
    assert after_update["degraded_reasons"] == []


async def test_a_refused_update_does_not_block_the_conversation():
    from zelinqa.errors import ZelinqaAttributeUnknownError

    refusal = ZelinqaAttributeUnknownError(
        "Unknown attribute.", status_code=422, code="attribute_unknown", request_id="req_422"
    )
    fake = fixture_client().queue("apply_events", refusal, updated_state())
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        message = error_text(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "attributes": {"Partner type": "Gold"}},
            )
        )
        assert "attribute_unknown" in message
        # Nothing was applied: the next call goes through without zelinqa_status.
        structured(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "attributes": {"Customer type": "Business"}},
            )
        )

    assert len(fake.calls_to("apply_events")) == 2
    assert not fake.calls_to("get_session")


@pytest.mark.parametrize(
    "failure",
    [
        ZelinqaStateVersionConflictError(
            "session has changed", status_code=409, code="state_version_conflict"
        ),
        ZelinqaConnectionError("timed out"),
    ],
)
async def test_an_uncertain_outcome_still_requires_a_refresh(failure):
    failures = [failure, ZelinqaServerError("boom", status_code=500, code="internal_error")]
    for error in failures:
        fake = fixture_client().queue("apply_events", error, updated_state())
        async with Client(build_server(lambda fake=fake: fake)) as client:
            structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
            error_text(
                await client.call_tool("zelinqa_adjust", {"conversation": "demo", "summary": "Hi."})
            )
            message = error_text(
                await client.call_tool("zelinqa_adjust", {"conversation": "demo", "summary": "Hi."})
            )
        assert "refresh_required" in message
        assert len(fake.calls_to("apply_events")) == 1


async def test_free_text_is_bounded_like_the_sdk():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        schema = tools["zelinqa_next_question"].input_schema["properties"]["free_text"]
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        message = error_text(
            await client.call_tool(
                "zelinqa_next_question",
                {"conversation": "demo", "choice_labels": ["Yes"], "free_text": "x" * 4001},
            )
        )

    assert schema["anyOf"][0]["maxLength"] == 4000
    assert "invalid_request" in message
    assert "free_text" in message
    assert len(fake.calls_to("next")) == 1, "only the first question was requested"


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        (
            "zelinqa_next_question",
            {"conversation": "demo", "candidate_rank": 99},
            "candidate_rank: Input should be less than or equal to 10",
        ),
        ("zelinqa_start", {}, "conversation: Field required"),
        (
            "zelinqa_start",
            {"conversation": "demo", "attributes": {"Interests": []}},
            "attributes.Interests: List should have at least 1 item",
        ),
    ],
)
async def test_argument_errors_read_like_every_other_tool_error(tool, arguments, expected):
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        message = error_text(await client.call_tool(tool, arguments))

    assert message.startswith(f"Error executing tool {tool}: invalid_request: ")
    assert expected in message
    for noise in PYDANTIC_NOISE:
        assert noise not in message


async def test_the_text_block_carries_the_same_json_as_the_structured_result():
    from mcp.types import TextContent

    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        result = await client.call_tool("zelinqa_start", {"conversation": "demo"})

    text = "".join(block.text for block in result.content if isinstance(block, TextContent))
    assert json.loads(text) == result.structured_content


async def test_the_business_view_never_passes_unknown_api_fields():
    decision = copy.deepcopy(DECISION_NORMALE)
    decision["internal_trace"] = "x"
    decision["progress"]["objective"]["internal_score"] = 0.42
    decision["candidates"][0]["internal_weight"] = 3
    fake = FakeRuntimeClient().queue("create_session", SESSION_NEUVE).queue("next", decision)
    async with Client(build_server(lambda: fake)) as client:
        result = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))

    rendered = json.dumps(result)
    for unknown in ("internal_trace", "internal_score", "internal_weight"):
        assert unknown not in rendered
    assert set(result["progress"]) == {
        "computed_status",
        "progress",
        "client_override",
        "effective_status",
    }


async def test_a_blank_reply_is_refused_before_the_api():
    fake = fixture_client()
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        message = error_text(
            await client.call_tool(
                "zelinqa_next_question", {"conversation": "demo", "user_text": "   "}
            )
        )
        # Nothing was sent: the conversation goes on without zelinqa_status.
        again = structured(
            await client.call_tool("zelinqa_next_question", {"conversation": "demo"})
        )

    assert message.startswith("Error executing tool zelinqa_next_question: invalid_request: ")
    assert "requires user_text" in message
    assert len(fake.calls_to("next")) == 1
    assert again["questions"]


KNOWN_ATTRIBUTE = {
    "id": "attr_type_client",
    "name": "Customer type",
    "values": ["Business"],
    "source": "client",
}


def state_with_attributes(*attributes):
    state = updated_state()
    state["attributes"] = list(attributes)
    return state


async def test_status_shows_the_visitor_attributes_already_known():
    fake = fixture_client().queue("get_session", state_with_attributes(KNOWN_ATTRIBUTE))
    async with Client(build_server(lambda: fake)) as client:
        started = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        status = structured(await client.call_tool("zelinqa_status", {"conversation": "demo"}))

    # A reply does not return the attributes: null, never a stale list.
    assert started["attributes"] is None
    assert status["attributes"] == [KNOWN_ATTRIBUTE]


async def test_an_update_returns_the_attributes_it_set():
    inferred = {**KNOWN_ATTRIBUTE, "id": "attr_size", "name": "Size", "values": ["SME"]}
    inferred["source"] = "inferred"
    fake = fixture_client().queue("apply_events", state_with_attributes(KNOWN_ATTRIBUTE, inferred))
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        updated = structured(
            await client.call_tool(
                "zelinqa_adjust",
                {"conversation": "demo", "attributes": {"Customer type": "Business"}},
            )
        )

    assert updated["attributes"] == [KNOWN_ATTRIBUTE, inferred]


async def test_an_update_keeps_the_attributes_when_it_requests_a_question():
    reopened = reopened_state(attributes=[KNOWN_ATTRIBUTE])
    fake = stopped_client(reopened).queue("next", decision_after(reopened), ARRET_SANS_QUESTION)
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        structured(await client.call_tool("zelinqa_start", args))
        updated = structured(
            await client.call_tool(
                "zelinqa_adjust", {**args, "attributes": {"Customer type": "Business"}}
            )
        )
        again = structured(await client.call_tool("zelinqa_next_question", args))
        replied = structured(
            await client.call_tool("zelinqa_next_question", {**args, "user_text": "2,500 euros"})
        )

    assert updated["questions"]
    assert updated["attributes"] == [KNOWN_ATTRIBUTE]
    assert again == updated
    # The reply may have changed them: null, never a stale list.
    assert replied["attributes"] is None


async def test_start_keeps_the_attributes_of_an_existing_conversation(monkeypatch):
    reopened = reopened_state(attributes=[KNOWN_ATTRIBUTE])

    # Attributes applied to a conversation this process already knows.
    fake = stopped_client(reopened).queue("next", decision_after(reopened))
    async with Client(build_server(lambda: fake)) as client:
        args = {"conversation": "demo"}
        structured(await client.call_tool("zelinqa_start", args))
        updated = structured(
            await client.call_tool(
                "zelinqa_start", {**args, "attributes": {"Customer type": "Business"}}
            )
        )
    assert updated["questions"]
    assert updated["attributes"] == [KNOWN_ATTRIBUTE]

    # A resumed session, active with no pending question.
    monkeypatch.setenv("ZELINQA_SESSION_ID", "host-owned-id")
    monkeypatch.setenv("ZELINQA_CONVERSATION", "demo")
    fake = (
        FakeRuntimeClient().queue("get_session", reopened).queue("next", decision_after(reopened))
    )
    async with Client(build_server(lambda: fake)) as client:
        resumed = structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
    assert resumed["questions"]
    assert resumed["attributes"] == [KNOWN_ATTRIBUTE]


async def test_a_degraded_update_stays_visible_when_it_requests_a_question():
    reopened = reopened_state(degraded=True)
    fake = stopped_client(reopened).queue("next", decision_after(reopened))
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        updated = structured(
            await client.call_tool("zelinqa_adjust", {"conversation": "demo", "summary": "Hi."})
        )

    assert updated["questions"]
    assert updated["degraded"] is True


async def test_no_known_attribute_is_an_empty_list_after_a_read():
    fake = fixture_client().queue("get_session", updated_state())
    async with Client(build_server(lambda: fake)) as client:
        structured(await client.call_tool("zelinqa_start", {"conversation": "demo"}))
        status = structured(await client.call_tool("zelinqa_status", {"conversation": "demo"}))

    assert status["attributes"] == []
