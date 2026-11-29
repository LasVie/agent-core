# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared setup for the tool undo tests: a scripted DeepAgent with a real shell in a temporary workspace."""
from __future__ import annotations

import json
import stat
import uuid
from pathlib import Path

import pytest_asyncio

from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall
from openjiuwen.core.foundation.store.kv.in_memory_kv_store import InMemoryKVStore
from openjiuwen.core.runner import Runner
from openjiuwen.core.single_agent.schema.agent_card import AgentCard
from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperationCard
from openjiuwen.harness.factory import create_deep_agent
from openjiuwen.harness.rails import SysOperationRail
from openjiuwen.harness.undo import UndoApproval, UndoManager
from tests.unit_tests.fixtures.deep_agent_interrupts import fake_model
from tests.unit_tests.fixtures.mock_llm import MockLLMModel, create_text_response, create_tool_call_response


@pytest_asyncio.fixture
async def runner():
    await Runner.start()
    try:
        yield
    finally:
        await Runner.stop()


def manager(tmp_path: Path, **kwargs) -> UndoManager:
    kwargs.setdefault("kv_store", InMemoryKVStore())
    return UndoManager(storage_dir=tmp_path / "undo", **kwargs)


def agent(ws: Path, undo: UndoManager, tools=(), rails=(), **options):
    card = SysOperationCard(
        id=f"undo_{uuid.uuid4().hex[:8]}", mode=OperationMode.LOCAL,
        work_config=LocalWorkConfig(work_dir=str(ws), shell_allowlist=None),
    )
    Runner.resource_mgr.add_sys_operation(card)
    return create_deep_agent(
        model=fake_model(), card=AgentCard(id=f"undo_{uuid.uuid4().hex[:8]}", name="UndoTest"),
        workspace=str(ws), sys_operation=Runner.resource_mgr.get_sys_operation(card.id),
        rails=[SysOperationRail(), *undo.rails(), *rails], tools=list(tools),
        enable_task_loop=False, max_iterations=10, system_prompt="Follow the scripted model.", **options,
    )


def bash(command: str, call_id: str, *, side_effect: str = "none", reverse: str = "", external=(), **extra):
    args = {"command": command, "side_effect": side_effect, "reverse_command": reverse,
            "external_paths": list(external), **extra}
    return create_tool_call_response("bash", json.dumps(args), tool_call_id=call_id)


def calls(*pairs: tuple[str, dict, str]) -> AssistantMessage:
    """One model step that calls several tools at once: ``(tool_name, args, call_id)`` each."""
    message = create_tool_call_response("noop", "{}")
    message.tool_calls = [ToolCall(id=call_id, type="function", name=name, arguments=json.dumps(args))
                          for name, args, call_id in pairs]
    return message


def model(*responses) -> MockLLMModel:
    llm = MockLLMModel()
    llm.set_responses(list(responses) + [create_text_response("done")] * 3)
    return llm


def rounds_of(llm: MockLLMModel, *steps) -> None:
    """Script several rounds: each step list ends with a final reply."""
    responses = []
    for step in steps:
        responses += [*step, create_text_response("done")]
    llm.set_responses(responses + [create_text_response("done")] * 3)


def messages_seen(llm: MockLLMModel) -> list[str]:
    seen = []
    for request in llm.call_history:
        for message in request:
            content = message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
            seen.append(str(content))
    return seen


async def undo(undo_manager: UndoManager, op_ids, session_id: str = "s1", **choices):
    plan = await undo_manager.plan_undo(session_id, list(op_ids))
    result = await undo_manager.apply_undo(UndoApproval(plan_id=plan.plan_id, **choices))
    return plan, result


async def ops(undo_manager: UndoManager, session_id: str = "s1") -> dict[str, object]:
    """The listed operations of the session by their command or argument summary."""
    views = [op for round_view in await undo_manager.list_rounds(session_id) for op in round_view.operations]
    return {view.args_summary: view for view in views}


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path
