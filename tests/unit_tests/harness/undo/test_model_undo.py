# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The model reads the undo list and asks for an undo; a person confirms or declines (V-07, V-08)."""
from __future__ import annotations

import json

import pytest

from openjiuwen.core.foundation.tool import Tool, ToolCard, ToolExposure
from openjiuwen.harness.undo.tool import LIST_TOOL, UNDO_TOOL
from tests.unit_tests.fixtures.deep_agent_interrupts import APPROVE, by_call_id, pending, run, scripted, tool_results_seen
from tests.unit_tests.fixtures.mock_llm import create_tool_call_response
from tests.unit_tests.harness.undo.support import agent, bash, manager, model, ops, runner  # noqa: F401

GEN = "printf report > report.md && printf B > a.csv"


def _undo_call(op_ids, call_id="u1", reason="that was wrong"):
    return create_tool_call_response("undo_operations", json.dumps({"op_ids": op_ids, "reason": reason}),
                                     tool_call_id=call_id)


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.csv").write_text("A")
    return ws


@pytest.mark.asyncio
async def test_the_model_reads_the_undo_list(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    llm = model(bash(GEN, "c1"), create_tool_call_response("list_undo_operations", "{}", tool_call_id="l1"))
    with scripted(llm):
        await run(agent(ws, um), "make it", "s1")
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "l1"]
    assert "#1 bash" in str(content) and "undoable" in str(content)
    assert await ops(um) and all(view.tool_name == "bash" for view in (await ops(um)).values()), \
        "listing is not an operation"


@pytest.mark.asyncio
async def test_a_model_undo_runs_only_after_the_person_approves(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model(bash(GEN, "c1"), _undo_call([1]))
    with scripted(llm):
        paused = await run(ag, "make it", "s1")
        [(call_id, request)] = pending(paused)
        assert call_id == "u1" and (ws / "report.md").exists(), "nothing ran before the person answered"
        assert "#1 bash" in request.message and request.metadata["undo_plan"]["selected"] == [1]
        assert [o["value"] for o in request.ui_options] == ["allow_once", "reject"], \
            "a host offers no way to remember the answer: every model undo is asked"
        await run(ag, by_call_id("u1", APPROVE), "s1")

    assert not (ws / "report.md").exists() and (ws / "a.csv").read_text() == "A"
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "[撤销]" in str(content) or "[Undo]" in str(content), "the model gets the result as the tool result"
    undo_view = next(v for v in (await ops(um)).values() if v.undo_of == [1])
    assert undo_view.initiator.value == "model"


@pytest.mark.asyncio
async def test_a_model_undo_the_person_declines_changes_nothing(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    ag = agent(ws, um)
    llm = model(bash(GEN, "c1"), _undo_call([1]))
    with scripted(llm):
        await run(ag, "make it", "s1")
        await run(ag, by_call_id("u1", {"approved": False, "feedback": "keep it"}), "s1")

    assert (ws / "report.md").exists() and (ws / "a.csv").read_text() == "B"
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "declined" in str(content) and "keep it" in str(content)
    assert [v.op_id for v in (await ops(um)).values()] == [1], "no undo operation was recorded"


@pytest.mark.asyncio
async def test_a_model_undo_of_an_unknown_number_is_refused_without_asking(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    llm = model(bash(GEN, "c1"), _undo_call([42]))
    with scripted(llm):
        result = await run(agent(ws, um), "make it", "s1")
    assert pending(result) == []
    [(_, content)] = [r for r in tool_results_seen(llm, -1) if r[0] == "u1"]
    assert "not planned" in str(content) and "#42" in str(content)


class _OtherTool(Tool):
    def __init__(self):
        super().__init__(ToolCard(id="other_tool_probe", name="other_tool", description="Another tool.",
                                  input_params={"type": "object", "properties": {}}))

    async def invoke(self, inputs, **kwargs):
        return {"success": True}

    async def stream(self, inputs, **kwargs):
        yield await self.invoke(inputs, **kwargs)


@pytest.mark.asyncio
async def test_the_undo_tools_stay_visible_when_tools_load_progressively(tmp_path, runner):
    ws = _workspace(tmp_path)
    um = manager(tmp_path)
    deep = agent(ws, um, tools=[_OtherTool()], progressive_tool_enabled=True)
    with scripted(model()):
        await run(deep, "hello", "s1")
    exposure = {name: deep.ability_manager.get(name).exposure for name in ("other_tool", LIST_TOOL, UNDO_TOOL)}
    assert exposure == {"other_tool": ToolExposure.DEFERRED, LIST_TOOL: ToolExposure.DIRECT,
                        UNDO_TOOL: ToolExposure.DIRECT}, "the model can ask for an undo without tool_search"
