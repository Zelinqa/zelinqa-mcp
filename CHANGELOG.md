# Changelog

## 1.2.1 — 2026-12-29

- `zelinqa_adjust` and `zelinqa_add_context` return the next question when a
  correction reopens a conversation that had stopped with
  `no_question_available`. They used to return an empty `questions` list with
  `status: "active"`, which read as the end of the conversation. The question is
  requested only when none is pending and the conversation is active, and no
  turn is consumed. The result then carries `action`, as after a reply, and
  keeps `attributes`.
- `zelinqa_start` on an existing conversation keeps `attributes` when it has to
  request a question; it returned `null`.
- When an update succeeds but the request for the next question fails, the error
  says that the update was applied and must not be sent again.
- Tool descriptions, server instructions, READMEs and skill describe this case.
  In advanced mode, `zelinqa_apply_events` still does not select a question:
  when it returns `status: "active"` with a null `pending_decision`, call
  `zelinqa_next`.

## 1.2.0 — 2026-12-11

- The business view gains `attributes`, the visitor attributes whose value is
  known: `id`, `name`, `values` (choice labels) and `source` (`client` when
  your system gave the latest value, `inferred` when Zelinqa took it from the
  conversation). `zelinqa_status`, `zelinqa_start` on an existing conversation
  and `zelinqa_adjust` return them; after a reply (`zelinqa_next_question`),
  `attributes` is `null`. In advanced mode, the session state returned by
  `zelinqa_create_session`, `zelinqa_resume_session`, `zelinqa_get_session` and
  `zelinqa_apply_events` carries the same `attributes`.
- Require `zelinqa>=1.2.0,<2`, the SDK version that reads them.

## 1.1.0 — 2026-12-11

### Added

- Visitor attributes. `zelinqa_start` accepts optional `attributes`, the values
  your system already knows about the visitor, for example
  `{"Customer type": "Business"}`: the linked question is never asked, and only
  the questions filed under that value (or asked to everyone) can come up. On
  an existing conversation, the values are applied without consuming a turn.
  `zelinqa_adjust` accepts `attributes` too. In advanced mode,
  `zelinqa_create_session` takes `attributes`, and `client_updates` accepts
  `attributes` in `zelinqa_next` and `zelinqa_apply_events`.
- `zelinqa_describe`, in both modes: the visitor attributes with their allowed
  values, the dimensions and the information of the published configuration,
  to use in `zelinqa_start` and `zelinqa_adjust`. Read-only; it needs an API key
  with the `configuration:read` scope and says so when the scope is missing.
- `zelinqa_adjust` accepts `summary`, something useful said outside a question,
  alone or with other updates in one call.
- Every tool has a `title` and annotations: `zelinqa_status`,
  `zelinqa_get_session`, `zelinqa_resume_session` and `zelinqa_describe` are
  read-only; the other tools are not idempotent; no tool is destructive or
  reaches beyond Zelinqa.
- Every tool publishes a typed output schema. In advanced mode, the results
  follow the SDK models, plus the top-level `state_version`.

### Changed

- The business view always has the same keys: `action`, `stop_reason` and
  `status` are null when the call does not set them, `warnings` and
  `degraded_reasons` are empty lists.
- An update the API refuses as invalid (HTTP 400 or 422, for example
  `attribute_unknown`) no longer requires `zelinqa_status` before the next
  call: nothing was applied.
- Argument errors read like the other tool errors: `invalid_request: ...` with
  the field and the reason.
- `free_text` in `zelinqa_next_question` is limited to 4,000 characters, as in
  the SDK. In advanced mode, integers in `metadata` stay integers.
- Tool descriptions are shorter. The turn rules of `zelinqa_next` moved to its
  parameters and to the server instructions.
- The texts seen by the agent say "linked question".
- `zelinqa-mcp --help` no longer lists `--transport`, `--host` and `--port`:
  HTTP stays disabled until it has authentication.
- `zelinqa_adjust` and `zelinqa_add_context` can replace the pending question
  when the conversation state changes, for example when the information it
  asked for becomes known; the guide, tool descriptions, READMEs and skill say
  to ask the returned question. In advanced mode, `zelinqa_apply_events` and
  `zelinqa_next` describe the replaced `decision_id` that a `previous_turn` may
  still cite once.
- Require `zelinqa>=1.1.0,<2`, the SDK version that sends `attributes` when a
  session is created, and `mcp>=2.3,<3`. Calls without attributes send the same
  request as before.

### Deprecated

- `zelinqa_add_context`: use `zelinqa_adjust` with `summary`. It sends the same
  request and will be removed in 2.0.

## 1.0.1 — 2026-09-29

- Require `zelinqa>=1.0.1,<2`. That SDK version accepts the
  `max_turns_reached` stop, as well as stop reasons and warnings added by later
  API releases. With `zelinqa` 1.0.0, the response ending a session at
  `max_turns` failed with a validation error.
- Server instructions, tool descriptions, the conversation guide and the
  READMEs describe the stop at `max_turns`: `action: "stop"` with
  `stop_reason: "max_turns_reached"`, and later calls return the same stop.
  `max_turns_reached` is no longer described as a warning.

## 1.0.0 — 2026-09-27

- Rename distribution, executable and environment variables to Zelinqa.
- Default business tools hide API identifiers and preserve independent named conversations.
- Resolve answer choice labels with the official SDK; report the question actually asked.
- Require the person's text for open answers. Explicit no-answer and refusal
  outcomes remain valid without text, as do choices for closed and semi-open questions.
- Merge reply submission into `zelinqa_next_question`; the default surface has
  seven business tools. `zelinqa_start` returns the first or pending question.
- Share one guide between server instructions and `zelinqa://guide`; expose one
  argument-free `zelinqa_integration_check` prompt and a shorter portable skill.
- Add the portable `skills/zelinqa` agent skill.
- Bound the local registry to 128 conversations; reject simultaneous mutations
  of one conversation and require reconciliation after interrupted calls.
- Keep the low-level tools available through `--advanced`.
- Disable HTTP hosting pending authentication and tenant/session isolation.
