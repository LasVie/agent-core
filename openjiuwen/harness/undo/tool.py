# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The model's side of undo: read the undo list, and ask for an undo that a person confirms.

``list_undo_operations`` shows the model the operations of recent rounds with
their numbers. ``undo_operations`` never runs on the model's word alone:
:class:`UndoConfirmRail` plans the undo before the call, pauses it with the plan
for a person, and only an approval lets the call run the plan. A rejection
returns the person's answer instead.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Any, Optional

from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import Tool, ToolCard, ToolExposure
from openjiuwen.core.single_agent.interrupt.response import InterruptRequest
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.confirm_rail import ConfirmInterruptRail, ConfirmPayload
from openjiuwen.harness.rails.interrupt.interrupt_base import InterruptDecision
from openjiuwen.harness.undo.effects import parse_args
from openjiuwen.harness.undo.models import Initiator, RoundView, UndoApproval, UndoPlan

if TYPE_CHECKING:
    from openjiuwen.harness.undo.manager import UndoManager

UNDO_TOOL = "undo_operations"
LIST_TOOL = "list_undo_operations"
PLAN_ARG = "_undo_plan_id"
"""Argument the confirm rail adds once a person approved; the model never fills it."""

_TEXTS = {
    "cn": {
        LIST_TOOL: "列出最近几轮里可以撤销的操作及其编号（#n）。撤销用 undo_operations。",
        "rounds": "最多列出多少轮，默认 5。",
        UNDO_TOOL: "撤销 list_undo_operations 列出的操作，例如装错的包或改坏的文件。执行前会请用户确认，"
                   "之后改过同一文件或包的操作会一并撤销。只能撤销列表里标为可撤销的编号。",
        "op_ids": "要撤销的操作编号，例如 [7, 8]。",
        "reason": "为什么要撤销，会展示给用户。",
        "missing": "这次撤销没有经过用户确认，没有执行。",
        "approve": ("同意撤销", "按这张撤销单执行一次"),
        "reject": ("拒绝", "不撤销，并告诉模型"),
    },
    "en": {
        LIST_TOOL: "List the operations of recent rounds that can be undone, with their numbers (#n). "
                   "Undo them with undo_operations.",
        "rounds": "How many rounds to list; 5 by default.",
        UNDO_TOOL: "Undo operations listed by list_undo_operations, such as a wrong install or a broken edit. "
                   "The user confirms first; later operations on the same files or packages are undone too. "
                   "Only numbers listed as undoable can be undone.",
        "op_ids": "Numbers of the operations to undo, for example [7, 8].",
        "reason": "Why to undo them; shown to the user.",
        "missing": "This undo was not confirmed by the user, so it did not run.",
        "approve": ("Undo", "Run this undo plan once"),
        "reject": ("Reject", "Do not undo; the model is told"),
    },
}


def _session_id(kwargs: dict) -> str | None:
    session = kwargs.get("session")
    return session.get_session_id() if session is not None and hasattr(session, "get_session_id") else None


def render_rounds(rounds: list[RoundView]) -> str:
    """The undo list as plain text, one line per operation."""
    lines = []
    for view in rounds:
        lines.append(f"round {view.round}: {view.query}")
        for op in view.operations:
            if op.undone_by is not None:
                state = f"undone by #{op.undone_by}"
            elif op.undoable:
                state = "undoable: " + "; ".join(op.undo)
            else:
                state = f"cannot be undone: {op.reason}"
            what = f"undo of {', '.join(f'#{n}' for n in op.undo_of)}" if op.undo_of else op.args_summary
            lines.append(f"  #{op.op_id} {op.tool_name}: {what} — {state}")
    return "\n".join(lines) or "no operations yet"


def render_plan(plan: UndoPlan) -> str:
    """What the person is asked to confirm."""
    lines = [f"Undo requested by the model: {plan.reason}" if plan.reason else "Undo requested by the model"]
    for op in plan.operations:
        tag = " (taken along: it changed the same things later)" if op.pulled_in else ""
        lines.append(f"#{op.op_id} {op.tool_name}: {op.args_summary}{tag}")
        lines.extend(f"  - {action.kind.value} {action.target}" for action in op.actions)
        lines.extend(f"  ! cannot undo: {reason}" for reason in op.blockers)
    if plan.changed_after:
        lines.append("Changed by someone after the agent, kept as they are: " + ", ".join(plan.changed_after))
    return "\n".join(lines)


class ListUndoOperationsTool(Tool):
    def __init__(self, manager: "UndoManager", language: str = "cn"):
        texts = _TEXTS["en" if language == "en" else "cn"]
        super().__init__(ToolCard(
            id=f"{LIST_TOOL}_{uuid.uuid4().hex[:8]}", name=LIST_TOOL, description=texts[LIST_TOOL],
            exposure=ToolExposure.DIRECT,  # Shown even when other tools wait behind tool_search.
            input_params={"type": "object", "properties": {
                "rounds": {"type": "integer", "description": texts["rounds"]},
            }},
        ))
        self._manager = manager

    async def invoke(self, inputs: dict, **kwargs: Any) -> dict:
        session_id = _session_id(kwargs)
        if session_id is None:
            return {"success": False, "error": "no session"}
        rounds = inputs.get("rounds") if isinstance(inputs.get("rounds"), int) else 5
        views = await self._manager.list_rounds(session_id, limit=max(1, rounds))
        return {"success": True, "content": render_rounds(views)}

    async def stream(self, inputs: dict, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)


class UndoOperationsTool(Tool):
    def __init__(self, manager: "UndoManager", language: str = "cn"):
        self._texts = _TEXTS["en" if language == "en" else "cn"]
        super().__init__(ToolCard(
            id=f"{UNDO_TOOL}_{uuid.uuid4().hex[:8]}", name=UNDO_TOOL, description=self._texts[UNDO_TOOL],
            exposure=ToolExposure.DIRECT,
            input_params={"type": "object", "properties": {
                "op_ids": {"type": "array", "items": {"type": "integer"}, "description": self._texts["op_ids"]},
                "reason": {"type": "string", "description": self._texts["reason"]},
            }, "required": ["op_ids", "reason"]},
        ))
        self._manager = manager

    async def invoke(self, inputs: dict, **kwargs: Any) -> dict:
        plan_id = inputs.get(PLAN_ARG)
        if not isinstance(plan_id, str) or not plan_id:
            return {"success": False, "error": self._texts["missing"]}
        approval = UndoApproval(
            plan_id=plan_id,
            include_changed=[str(p) for p in inputs.get("_include_changed") or []],
            cancelled_actions=[str(a) for a in inputs.get("_cancelled_actions") or []],
        )
        result = await self._manager.apply_undo(approval)
        return {"success": result.status.value == "completed", "content": result.note, "status": result.status.value}

    async def stream(self, inputs: dict, **kwargs: Any):
        yield await self.invoke(inputs, **kwargs)


class UndoConfirmRail(ConfirmInterruptRail):
    """Pauses every ``undo_operations`` call with its plan until a person answers.

    The answer is a :class:`ConfirmPayload`; a dict answer may also carry
    ``include_changed`` and ``cancelled_actions`` as in :class:`UndoApproval`.
    Auto-confirmation does not apply.
    """

    def __init__(self, manager: "UndoManager"):
        super().__init__(tool_names=[UNDO_TOOL])
        self._manager = manager
        self._plans: dict[str, str] = {}
        """Plan shown for each paused call, by tool call id."""

    def _options(self) -> list[dict[str, str]]:
        """Approve once or reject: a host must not offer to remember the answer, every undo is asked."""
        agent = self._manager.rail().deep_agent
        language = getattr(getattr(agent, "system_prompt_builder", None), "language", "cn")
        texts = _TEXTS["en" if language == "en" else "cn"]
        return [{"label": texts[key][0], "value": value, "description": texts[key][1]}
                for key, value in (("approve", "allow_once"), ("reject", "reject"))]

    async def resolve_interrupt(
        self,
        ctx: AgentCallbackContext,
        tool_call: Optional[ToolCall],
        user_input: Optional[Any],
        auto_confirm_config: Optional[dict] = None,
    ) -> InterruptDecision:
        call_id = getattr(tool_call, "id", "") or ""
        if user_input is None:
            args = parse_args(getattr(tool_call, "arguments", None))
            session_id = ctx.session.get_session_id() if ctx.session is not None else ""
            try:
                op_ids = [int(n) for n in args.get("op_ids") or []]
                plan = await self._manager.plan_undo(session_id, op_ids, initiator=Initiator.MODEL,
                                                     reason=str(args.get("reason") or ""))
            except Exception as exc:  # Bad numbers or a greyed operation: tell the model, ask nobody.
                return self.reject(tool_result=f"Undo was not planned: {exc}")
            self._plans[call_id] = plan.plan_id
            return self.interrupt(InterruptRequest(
                message=render_plan(plan), payload_schema=self.request.payload_schema,
                ui_options=self._options(), metadata={"undo_plan": plan.model_dump(mode="json")},
            ))
        plan_id = self._plans.pop(call_id, None)
        payload = user_input.model_dump() if isinstance(user_input, ConfirmPayload) else user_input
        if not isinstance(payload, dict) or plan_id is None:
            return self.reject(tool_result="Undo was not run: the confirmation was lost; ask again.")
        if not payload.get("approved"):
            await self._manager.decline_undo(plan_id)
            return self.reject(tool_result=f"The user declined the undo. {payload.get('feedback') or ''}".strip())
        args = parse_args(getattr(tool_call, "arguments", None))
        args.update({PLAN_ARG: plan_id, "_include_changed": payload.get("include_changed") or [],
                     "_cancelled_actions": payload.get("cancelled_actions") or []})
        return self.approve(new_args=json.dumps(args))
