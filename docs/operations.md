# Operating the server

This page keeps the operational details that the README only summarises: how
replies are validated, how `zelinqa_adjust` behaves, how state and retries work,
and how the test suites are run.

## Answering rules

- An open question requires the person's words in `user_text`. An outcome alone
  is accepted only for `refused` or `asked_no_answer`, for any question type.
- Closed and semi-open questions accept exact `choice_labels`; semi-open choices
  can also include `free_text`.
- `assistant_text` records the wording actually asked. Use `candidate_rank` when
  asking a candidate other than rank 1; it defaults to 1.
- Never invent an answer or outcome. A reply with no pending question is an error.
- Invalid local answers leave the pending question unchanged and can be corrected
  without an API call. Calling `zelinqa_next_question` without reply fields
  redisplays the pending question, or requests one if none is pending in an
  active conversation. It does not consume a turn.
- Session, decision and question IDs, as well as state versions, are never tool
  inputs in the default mode.

## Applying known data with `zelinqa_adjust`

When a CRM already knows an answer, use `zelinqa_adjust` instead of asking again.
It accepts, alone or together in one call:

- `summary`: something useful said outside a question, analysed by the engine;
- `dimensions: [{"id": "configured_dimension_id", "status": "excluded"}]` with the
  statuses `achieved`, `not_achieved` and `excluded`;
- `data: [{"id": "configured_information_id", "value": 2500}]`, or the operations
  `unset` and `not_applicable` without a value;
- `objective: "not_achieved"`;
- `attributes: {"Customer type": "Business"}`: visitor attribute values, by
  attribute ID or name, each one choice of its linked question (its value or
  its label), or a list of choices when that question accepts several answers.
  The linked question is then never asked, and only the questions filed under
  that value, or asked to everyone, can come up.

`zelinqa_start` accepts the same `attributes` when the conversation starts.
`attribute_unknown` and `attribute_value_unknown` mean the attribute or the
choice is not configured in the project: fix the call, nothing was applied.

These are configured business IDs, not session or decision IDs.
`zelinqa_describe` lists them from the published configuration; it needs an API
key with the `configuration:read` scope. Use only verified information. `adjust` does not consume a turn and returns the usual business view.
After a conflict, call `zelinqa_status` and reconcile before retrying.

## When the pending question changes

`zelinqa_adjust` updates the conversation state, then
the API recomputes the pending question on that state, without a model call:

- if the same questions remain the best ones, the returned view is unchanged;
- otherwise the returned view carries the new question. Supplying the
  information that the pending question asked for is the common case: that
  question is withdrawn;
- if no question is left, the conversation stops.

A correction sent after a `no_question_available` stop can set the conversation
back to active without selecting a question. `zelinqa_adjust` then requests the
next question itself, once and without consuming a turn, and returns it with
`action: "ask"`. If there is still nothing to ask, it returns `action: "stop"`
and the stop reason. No question is requested when one is already pending, or
when the conversation is still finished or stopped after the update.

Always ask the question returned by the last call. Prefer applying known data
before asking. If the person already answered a question that was then
replaced, send that answer as `summary` in `zelinqa_adjust`, not with
`zelinqa_next_question`: the reply tool always attaches the answer to the
question currently pending.

## What results contain

Results include question text, ranks, choice labels, objective progress and
counters, always under the same keys. A call that requests the next question
fills `action`, the stop reason, warnings and degraded-mode reasons; reads and
other updates fill `status` and leave the others null or empty. `questions` is
empty when the conversation is finished or stopped. If `zelinqa_status` returns
no question while `status` is `active`, call `zelinqa_next_question` without a
reply to request it. Reads and all updates also fill `attributes`, the visitor
attributes whose value is known (`id`, `name`, `values`, `source`: `client` or
`inferred`); after a reply it is null. Every tool publishes this shape as its
output schema. The full target and ID maps are deliberately absent.

At `max_turns`, the result has `action: "stop"` and
`stop_reason: "max_turns_reached"`, and later calls return the same stop.
Reaching the turn limit is **not** proof of objective completion.

## State, retries and memory

- The registry holds at most **128 conversations**. It never silently evicts one;
  use `zelinqa_forget` when finished. It stores current state, not a transcript.
- Calls mutating the same conversation must be sequential. A simultaneous call is
  rejected, not queued with a stale answer. Different conversations stay separate.
- The SDK reuses one idempotency key across retries of a single HTTP mutation.
  Repeating a tool call manually is a new operation, not an automatic replay.
- On a conflict or interrupted request, call `zelinqa_status` and reconcile with
  the pending question before answering again. Errors are not hidden. A request
  the API refused as invalid (HTTP 400 or 422, for example `attribute_unknown`)
  applied nothing: correct it and call again, no `zelinqa_status` needed.
- An update can succeed while the request for the next question fails. The error
  then says that the update was applied: do not send it again. Call
  `zelinqa_status`, then `zelinqa_next_question` without a reply if no question
  is pending.
- Names are process-local. For restart persistence the host must retain the API
  session ID and inject `ZELINQA_SESSION_ID` and `ZELINQA_CONVERSATION` outside
  the model.

## Transport and isolation

The supported transport is **stdio**, one isolated process per trusted host and
user. HTTP hosting is disabled pending authentication and session isolation.
Logs use stderr; stdout is reserved for MCP. Do not share one process across
untrusted users, and never paste keys into a chat, repository or report.

## Advanced mode

`zelinqa-mcp --advanced` exposes the six low-level tools instead of the business
tools: `zelinqa_create_session`, `zelinqa_resume_session`, `zelinqa_next`,
`zelinqa_apply_events`, `zelinqa_get_session` and `zelinqa_submit_feedback`,
plus `zelinqa_describe`. This mode intentionally exposes API identifiers and full
state. `zelinqa_describe` only reads the published configuration; changing the
configuration is not an MCP tool: use the SDK's separate configuration client and
scopes.

`zelinqa_apply_events` can return a new `pending_decision`, with a new
`decision_id`. A `previous_turn` that still cites the replaced `decision_id` is
accepted once by `zelinqa_next`: the reply goes to its question if that question
is still a candidate, otherwise it is read as context, without recording an
outcome or consuming a turn.

After a `no_question_available` stop, a correction sent with
`zelinqa_apply_events` can set `status` back to `active` with a null
`pending_decision`. Call `zelinqa_next` without a `previous_turn` to get the
question.

## Tests

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest
uv build
uv run twine check dist/*
```

CI runs functional tests over the in-memory MCP transport with a fake SDK, plus
lint, types and packaging. Live tests are separate and opt-in: `ZELINQA_LIVE=1`
with `ZELINQA_LIVE_RUNTIME_KEY`, then `uv run pytest -m live tests/live`.
Optional revoked and read-only keys exercise authorization failures. Use a
dedicated synthetic domain: the live tests create sessions and feedback. Unit
tests alone do not prove the deployed API or database persistence.
