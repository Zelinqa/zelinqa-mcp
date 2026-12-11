"""What every host sees in tools/list: titles, annotations, lengths, wording.

The complete tools/list of each mode is frozen in tests/snapshots/. A change to a
name, title, annotation, description or schema fails here until the snapshot is
regenerated on purpose:

    ZELINQA_UPDATE_SNAPSHOTS=1 uv run pytest tests/test_tool_surface.py
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client

from zelinqa_mcp._errors import ATTRIBUTE_HINTS
from zelinqa_mcp.server import build_server

from .fakes import FakeRuntimeClient

SNAPSHOTS = Path(__file__).parent / "snapshots"
MODES = {"business": False, "advanced": True}
READ_ONLY_TOOLS = {
    "zelinqa_status",
    "zelinqa_get_session",
    "zelinqa_resume_session",
    "zelinqa_describe",
}
MAX_TOOL_DESCRIPTION = 512
MAX_PARAMETER_DESCRIPTION = 256
MAX_INSTRUCTIONS = 4096


async def _surface(advanced: bool) -> tuple[list[dict[str, Any]], str]:
    async with Client(build_server(FakeRuntimeClient, advanced=advanced)) as client:
        tools = (await client.list_tools()).tools
        instructions = client.instructions or ""
    dumped = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    return sorted(dumped, key=lambda tool: tool["name"]), instructions


def _descriptions(schema: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "description" and isinstance(value, str):
                yield path, value
            else:
                yield from _descriptions(value, f"{path}/{key}")
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            yield from _descriptions(value, f"{path}/{index}")


@pytest.mark.parametrize("mode", MODES)
async def test_tools_list_matches_the_snapshot(mode: str) -> None:
    tools, _ = await _surface(MODES[mode])
    rendered = json.dumps(tools, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    path = SNAPSHOTS / f"tools_list_{mode}.json"
    if os.environ.get("ZELINQA_UPDATE_SNAPSHOTS") == "1":
        path.parent.mkdir(exist_ok=True)
        path.write_text(rendered, encoding="utf-8")
    assert rendered == path.read_text(encoding="utf-8"), (
        f"tools/list changed in {mode} mode; regenerate {path.name} if intended"
    )


@pytest.mark.parametrize("mode", MODES)
async def test_every_tool_has_a_title_and_complete_annotations(mode: str) -> None:
    tools, _ = await _surface(MODES[mode])

    for tool in tools:
        assert tool.get("title"), tool["name"]
        hints = tool.get("annotations")
        assert hints, f"{tool['name']} has no annotations"
        read_only = tool["name"] in READ_ONLY_TOOLS
        assert hints["readOnlyHint"] is read_only, tool["name"]
        assert hints["destructiveHint"] is False, tool["name"]
        assert hints["openWorldHint"] is False, tool["name"]
        if not read_only:
            # Replaying a write could record a reply on the next question.
            assert hints["idempotentHint"] is False, tool["name"]


@pytest.mark.parametrize("mode", MODES)
async def test_every_tool_publishes_a_real_output_schema(mode: str) -> None:
    tools, _ = await _surface(MODES[mode])

    for tool in tools:
        schema = tool["outputSchema"]
        assert schema["type"] == "object"
        assert schema.get("properties"), f"{tool['name']} publishes an empty output schema"
        assert "DictOutput" not in schema.get("title", "")


@pytest.mark.parametrize("mode", MODES)
async def test_descriptions_stay_short_enough_for_every_host(mode: str) -> None:
    tools, instructions = await _surface(MODES[mode])

    assert len(instructions) <= MAX_INSTRUCTIONS
    for tool in tools:
        assert len(tool["description"]) <= MAX_TOOL_DESCRIPTION, tool["name"]
        for path, text in _descriptions(tool["inputSchema"]):
            assert len(text) <= MAX_PARAMETER_DESCRIPTION, f"{tool['name']}{path}: {len(text)}"


@pytest.mark.parametrize("mode", MODES)
async def test_the_wording_is_linked_question_everywhere(mode: str) -> None:
    tools, instructions = await _surface(MODES[mode])
    seen = json.dumps(tools) + instructions + json.dumps(ATTRIBUTE_HINTS)

    assert "sorting question" not in seen
    assert "sorted under" not in seen
    assert "linked question" in seen


async def test_the_deprecated_tool_says_so_first() -> None:
    tools, _ = await _surface(advanced=False)
    add_context = next(tool for tool in tools if tool["name"] == "zelinqa_add_context")

    assert add_context["title"] == "Add context (Deprecated)"
    assert add_context["description"].startswith(
        "Deprecated: use zelinqa_adjust with summary; removed in 2.0."
    )
