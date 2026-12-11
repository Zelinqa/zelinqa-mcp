"""Translate SDK exceptions into readable MCP tool errors.

Every message is built from the contract error envelope (``code``, ``message``,
``request_id``, ``details``) so that an LLM host can act on it without guessing.
No message ever contains the API key: the payload builder scrubs the configured
keys out of every string it produces.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from zelinqa.errors import (
    ZelinqaAPIError,
    ZelinqaAuthenticationError,
    ZelinqaConnectionError,
)

from ._payloads import scrub_secrets

_MAX_DETAILS_CHARS = 2000

# pydantic names the branch of a union it tried (`constrained-str`,
# `list[constrained-str]`, ...) inside the error location: not a field name.
_UNION_BRANCH = re.compile(
    r"^(constrained-)?(str|int|float|bool|list|dict|tuple|set)(\[.*\])?$|^function-|^union\["
)


def _location(loc: tuple[int | str, ...]) -> str:
    parts: list[str] = []
    for part in loc:
        if isinstance(part, str) and _UNION_BRANCH.search(part):
            continue
        if part == "[key]":
            parts.append("key")
        elif part == "":
            parts.append('""')
        else:
            parts.append(str(part))
    return ".".join(parts)


# The deployed gateway answers 401 for a missing Authorization header and 403
# with no V1 envelope for a key that is invalid, revoked, expired, or lacking the
# scope the authorizer requires for the route. Those cases are indistinguishable
# from outside, so one message covers them and carries the HTTP status.
AUTH_HINT = (
    "the Zelinqa API key is missing, invalid, revoked, expired, or does not carry the "
    "`runtime` scope (check ZELINQA_API_KEY)"
)
AUTH_MESSAGE = f"unauthorized: {AUTH_HINT}"
CONFLICT_HINT = "call zelinqa_get_session then retry"


class MissingAPIKeyError(RuntimeError):
    """`ZELINQA_API_KEY` is absent from the server environment."""


# Visitor attributes: the host can only correct these by using what the project
# configures, so the hint says where the valid values come from.
ATTRIBUTE_HINTS = {
    "attribute_unknown": (
        "this project has no attribute with that ID or name; use only attributes "
        "configured in the project, or omit `attributes`"
    ),
    "attribute_value_unknown": (
        "that value is not a choice of the attribute's linked question; use one of its "
        "choices (value or label), or omit the attribute"
    ),
}


def auth_message(error: ZelinqaAPIError) -> str:
    """Readable message for an authentication or gateway authorization refusal."""

    status_code = getattr(error, "status_code", None)
    status = f" (HTTP {status_code})" if isinstance(status_code, int) else ""
    request_id = getattr(error, "request_id", None)
    suffix = f" (request_id={request_id})" if request_id else ""
    return f"unauthorized{status}: {AUTH_HINT}{suffix}"


def _compact_details(details: Any) -> str:
    if not isinstance(details, dict) or not details:
        return ""
    try:
        rendered = json.dumps(details, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        rendered = str(details)
    if len(rendered) > _MAX_DETAILS_CHARS:
        rendered = f"{rendered[:_MAX_DETAILS_CHARS]}…(truncated)"
    return scrub_secrets(rendered)


def _envelope_message(error: ZelinqaAPIError) -> str:
    code = getattr(error, "code", None) or str(getattr(error, "status_code", "error"))
    message = getattr(error, "message", None) or str(error)
    request_id = getattr(error, "request_id", None)
    suffix = f" (request_id={request_id})" if request_id else ""
    return scrub_secrets(f"{code}: {message}{suffix}")


def tool_error_for(error: Exception) -> ToolError:
    """Build the ``ToolError`` that describes ``error`` to the host."""

    if isinstance(error, ZelinqaAuthenticationError):
        return ToolError(auth_message(error))

    if isinstance(error, ZelinqaAPIError):
        parts = [_envelope_message(error)]
        details = _compact_details(getattr(error, "details", None))
        code = getattr(error, "code", None)
        if code == "state_version_conflict":
            parts.append(CONFLICT_HINT)
        if code in ATTRIBUTE_HINTS:
            parts.append(ATTRIBUTE_HINTS[code])
        if details:
            parts.append(details)
        return ToolError(" — ".join(parts))

    if isinstance(error, ZelinqaConnectionError):
        return ToolError(
            "connection_error: the Zelinqa API could not be reached after retrying "
            f"({scrub_secrets(str(error)) or type(error).__name__}). "
            "Check network access to the configured API URL (ZELINQA_BASE_URL) and retry."
        )

    if isinstance(error, ValidationError):
        issues = "; ".join(
            dict.fromkeys(
                f"{_location(issue['loc'])}: {issue['msg']}"
                for issue in error.errors(include_url=False)[:10]
            )
        )
        return ToolError(f"invalid_request: the arguments do not satisfy the contract — {issues}")

    if isinstance(error, ValueError):
        return ToolError(f"invalid_request: {scrub_secrets(str(error))}")

    return ToolError(scrub_secrets(f"{type(error).__name__}: {error}"))


@contextmanager
def translated_errors(*, business: bool = False) -> Iterator[None]:
    """Re-raise SDK and validation failures as readable tool errors."""

    try:
        yield
    except ToolError:
        raise
    except (ZelinqaAPIError, ZelinqaConnectionError, ValidationError, ValueError) as error:
        translated = tool_error_for(error)
        if business:
            translated = ToolError(
                str(translated).replace(
                    CONFLICT_HINT,
                    "call zelinqa_status, reconcile the pending question, and do not blindly replay",
                )
            )
        raise translated from error
