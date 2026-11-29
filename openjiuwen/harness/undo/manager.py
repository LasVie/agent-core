# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Undo of tool operations: records each call's effects and undoes chosen calls on confirmation.

Design: ``.agents/agent-docs/designs/active/D-20261129-1937-tool-undo``.

The conversation is never rolled back. Around every tool call that may change
something, the workspace is scanned before and after; the difference, the
dependency environments' package lists, global installs, declared outside paths,
a background process and a model-given reverse command make up the call's
*operation record*. At the end of a round the round's operations form the undo
list. Operations are picked for undo (``initiator`` says by whom);
:meth:`UndoManager.plan_undo` adds every later operation on the same objects and
:meth:`UndoManager.apply_undo` undoes them newest first once a person confirmed.
The undo is recorded as an operation of its own, so it can be undone again, and
the model is told what was undone.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from sqlalchemy.ext.asyncio import create_async_engine

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.common.logging import logger
from openjiuwen.core.foundation.llm import ToolMessage, UserMessage
from openjiuwen.core.foundation.llm.schema.message import OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.core.foundation.store.kv.db_based_kv_store import DbBasedKVStore
from openjiuwen.core.foundation.tool.mcp.base import McpToolCard
from openjiuwen.core.sys_operation.execution_environment import ExecutionEnvironment, execution_environment_scope
from openjiuwen.harness.undo import planning
from openjiuwen.harness.undo.dependencies import (
    diff_packages,
    env_kind,
    fingerprint,
    global_manager,
    global_undo,
    list_global,
    list_packages,
    resolve_global,
    restore_environment,
)
from openjiuwen.harness.undo.effects import (
    DEFAULT_OUTWARD_COMMANDS,
    EXTERNAL_PATHS_ARG,
    FILE_WRITING_TOOLS,
    PER_CALL_TOOLS,
    REVERSE_COMMAND_ARG,
    SHELL_TOOL,
    SIDE_EFFECT_ARG,
    UNTRACKED_TOOLS,
    DeclarationTable,
    EffectCategory,
    EffectDeclaration,
    build_undo_args,
    declaration_schema,
    is_failure,
    parse_args,
    result_data,
)
from openjiuwen.harness.undo.external import back_up_paths, changed_since, put_back, record_after, resolve_paths
from openjiuwen.harness.undo.lock import WorkspaceLock
from openjiuwen.harness.undo.manifest import Entry, EntryKind, Manifest, ManifestRecord
from openjiuwen.harness.undo.models import (
    ActionKind,
    Change,
    ChangeKind,
    EffectOutcome,
    Initiator,
    OperationRecord,
    OperationView,
    OpStatus,
    PathBackup,
    PlannedOperation,
    RoundRecord,
    RoundView,
    UndoAction,
    UndoApproval,
    UndoEvent,
    UndoEventKind,
    UndoPlan,
    UndoResult,
    UndoStatus,
)
from openjiuwen.harness.undo.objects import ObjectStore
from openjiuwen.harness.undo.processes import process_start_time, stop_process_group
from openjiuwen.harness.undo.rail import UndoRail
from openjiuwen.harness.undo.store import UndoStore
from openjiuwen.harness.undo.tool import UndoConfirmRail
from openjiuwen.harness.undo.workspace import (
    DEFAULT_BUILD_OUTPUT_DIRS,
    DEFAULT_DEPENDENCY_DIRS,
    WorkspaceSnapshot,
    changed_paths,
)

if TYPE_CHECKING:
    from openjiuwen.core.session import Session
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
    from openjiuwen.harness.deep_agent import DeepAgent

DEFAULT_STORAGE_DIR = Path("~/.openjiuwen/undo").expanduser()
DEFAULT_FILE_SIZE_CAP = 1 << 30
"""Largest file stored when the file system cannot clone (1 GB)."""
UNDO_NOTE_SOURCE_KIND = "undo_note"
"""``source_kind`` metadata of the message that tells the model about an undo."""
_DB_FILENAME = "undo.db"
_RECORD_KEY = "_undo_record"
_UNRECORDED = "this call was not run because undo could not record it; check the undo storage"
_SUMMARY_LIMIT = 300

EventListener = Callable[[UndoEvent], Any]


def _summary(tool_name: str, args: dict) -> str:
    """The call in one line: the command for the shell, the file for file tools, else the arguments."""
    if tool_name in PER_CALL_TOOLS and isinstance(args.get("command"), str):
        text = args["command"]
    elif tool_name in FILE_WRITING_TOOLS and isinstance(args.get(FILE_WRITING_TOOLS[tool_name]), str):
        text = args[FILE_WRITING_TOOLS[tool_name]]
    else:
        shown = {k: v for k, v in args.items() if k not in (SIDE_EFFECT_ARG, REVERSE_COMMAND_ARG, EXTERNAL_PATHS_ARG)}
        text = json.dumps(shown, ensure_ascii=False, default=str)
    return text if len(text) <= _SUMMARY_LIMIT else text[:_SUMMARY_LIMIT] + "…"


@dataclass
class _Env:
    fingerprint: str
    packages: dict[str, str]


@dataclass
class _Before:
    """What the manager saw right before a call."""

    record: OperationRecord
    manifest: Manifest | None
    envs: dict[str, _Env] = field(default_factory=dict)
    global_before: tuple[str, dict[str, str]] | None = None


class UndoManager:
    """Records the effects of a DeepAgent's tool calls and undoes chosen calls once a person confirms.

    Register :meth:`rail` on the agent. Records persist in ``kv_store``, by
    default a SQLite file under ``storage_dir``; file content is kept under
    ``storage_dir/objects``. Both survive a restart.

    Args:
        kv_store: Store for operation records, rounds and plans. Defaults to SQLite
            at ``storage_dir/undo.db``.
        storage_dir: Directory for undo data, outside the workspace and ideally on
            the same volume so files can be cloned. Defaults to ``~/.openjiuwen/undo``.
        workspace_root: The directory to scan, when the agent edits another
            directory than its workspace (the CLI edits the current directory).
        dependency_dirs: Directory names left out of the scans at any depth; their
            package lists are kept instead.
        build_output_dirs: Directory names left out of the scans when git ignores them.
        file_size_cap: Largest file stored when the file system cannot clone;
            ``None`` for no cap. ``.git`` is never capped.
        use_clones: Try file clones before copying.
        declarations: Side-effect declarations of the host's tools, by tool name.
        outward_commands: Programs whose shell calls cannot be undone.
        on_event: Called with every :class:`UndoEvent`.
        model_tool: Give the model ``list_undo_operations`` and ``undo_operations``.
            Every model undo waits for a person through the rail from :meth:`rails`.
    """

    def __init__(
        self,
        *,
        kv_store: BaseKVStore | None = None,
        storage_dir: str | Path | None = None,
        workspace_root: str | Path | None = None,
        dependency_dirs: frozenset[str] = DEFAULT_DEPENDENCY_DIRS,
        build_output_dirs: frozenset[str] = DEFAULT_BUILD_OUTPUT_DIRS,
        file_size_cap: int | None = DEFAULT_FILE_SIZE_CAP,
        use_clones: bool = True,
        declarations: dict[str, EffectDeclaration] | None = None,
        outward_commands: frozenset[str] = DEFAULT_OUTWARD_COMMANDS,
        on_event: EventListener | None = None,
        model_tool: bool = True,
    ):
        self._storage_dir = Path(storage_dir).expanduser().resolve() if storage_dir else DEFAULT_STORAGE_DIR
        self._kv_store = kv_store
        self._store: UndoStore | None = None
        self._workspace_root = Path(workspace_root).expanduser().resolve() if workspace_root else None
        self._dependency_dirs = frozenset(dependency_dirs)
        self._build_output_dirs = frozenset(build_output_dirs)
        self._file_size_cap = file_size_cap
        self._use_clones = use_clones
        self._declarations = DeclarationTable(declarations, frozenset(outward_commands))
        self._on_event = on_event
        self._model_tool = model_tool
        self._rail = UndoRail(self)
        self._confirm_rail = UndoConfirmRail(self)
        self._workspace: WorkspaceSnapshot | None = None
        self._outside_objects: ObjectStore | None = None
        self._workspace_key = ""
        self._workspace_lock: WorkspaceLock | None = None
        self._baseline: Manifest | None = None
        self._baseline_task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()
        self._envs: dict[str, _Env] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._running: set[str] = set()
        self._inflight: set[tuple[str, int]] = set()
        self._unavailable: dict[str, str] = {}
        self._language = "cn"

    # ------------------------------------------------------------------ setup

    @property
    def storage_dir(self) -> Path:
        return self._storage_dir

    @property
    def workspace_root(self) -> Path | None:
        """The directory named at construction to scan instead of the agent's workspace."""
        return self._workspace_root

    @property
    def model_tool(self) -> bool:
        return self._model_tool

    def rail(self) -> UndoRail:
        """The recording rail; register it, and :meth:`rails` when the model may ask for undo."""
        return self._rail

    def rails(self) -> list:
        """Every rail to register on the DeepAgent: recording, and confirmation of the model's undo."""
        return [self._rail, self._confirm_rail] if self._model_tool else [self._rail]

    def check_workspace(self, workspace_root: str | Path) -> None:
        """Refuse storage inside the workspace, where the agent's tools could rewrite it."""
        root = Path(workspace_root).expanduser().resolve()
        if self._storage_dir == root or root in self._storage_dir.parents:
            raise build_error(
                StatusCode.DEEPAGENT_CONFIG_PARAM_ERROR,
                error_msg=f"undo storage {self._storage_dir} is inside the workspace {root}; "
                          "pass a storage_dir outside the workspace",
            )

    def bind_workspace(
        self, workspace_root: str | Path, *, sandboxed: bool, kept_dirs: frozenset[str] = frozenset(),
    ) -> None:
        """Scan ``workspace_root``; a sandboxed workspace is not on this machine and is not scanned."""
        self.check_workspace(workspace_root)
        if sandboxed:
            if self._workspace_lock is not None:
                self._workspace_lock.release()
            self._workspace, self._outside_objects, self._workspace_lock = None, None, None
            logger.warning("undo: the workspace is in a sandbox; its files cannot be undone")
            return
        root = Path(workspace_root).expanduser().resolve()
        key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        if self._workspace is not None and self._workspace.root == root:
            return
        self._workspace_key = key
        lock_path = self._storage_dir / "locks" / f"{key}.lock"
        if self._workspace_lock is None or self._workspace_lock.path != lock_path:
            if self._workspace_lock is not None:
                self._workspace_lock.release()
            self._workspace_lock = WorkspaceLock(lock_path)
        objects = ObjectStore(self._storage_dir / "objects" / key, size_cap=self._file_size_cap,
                              use_clones=self._use_clones)
        # Same objects, own instance: an outside file on another volume must not turn clones off here.
        self._outside_objects = ObjectStore(self._storage_dir / "objects" / key, size_cap=None,
                                            use_clones=self._use_clones)
        self._workspace = WorkspaceSnapshot(root, objects, dependency_dirs=self._dependency_dirs,
                                            build_output_dirs=self._build_output_dirs, kept_dirs=kept_dirs)
        self._baseline, self._baseline_task, self._envs = None, None, {}

    def prepare_agent(self, deep_agent: "DeepAgent") -> None:
        """Add the declaration arguments to shell and code calls; run calls that may write one at a time."""
        react_agent = deep_agent.react_agent
        if react_agent is None:
            return
        language = str(getattr(deep_agent.deep_config, "language", "") or "").lower()
        self._language = "en" if language.startswith("en") else "cn"
        manager = react_agent.ability_manager
        for name in PER_CALL_TOOLS:
            card = manager.get(name) if self._declarations.declared_per_call(name) else None
            params = getattr(card, "input_params", None)
            if isinstance(params, dict) and SIDE_EFFECT_ARG not in params.get("properties", {}):
                params.setdefault("properties", {}).update(declaration_schema(self._language))
                required = params.setdefault("required", [])
                if SIDE_EFFECT_ARG not in required:
                    required.append(SIDE_EFFECT_ARG)
        for card in manager.list():
            name = getattr(card, "name", "")
            # An MCP tool's hints sit on the server's card, not on the agent's copy.
            if hasattr(card, "parallel_safe") and self._tracked(name, self._mcp_card(name) or card):
                card.parallel_safe = False  # The scans around a call must not see another call's changes.

    def release_session(self, session_id: str) -> bool:
        """Let another session have undo in this workspace; False when ``session_id`` did not hold it."""
        return self._workspace_lock is not None and self._workspace_lock.release(session_id)

    async def delete_session(self, session_id: str) -> None:
        """Delete a session's records. Stored file content is kept for other sessions of the workspace."""
        await self._undo_store().delete_session(session_id)
        self.release_session(session_id)

    # ---------------------------------------------------------------- listing

    async def list_rounds(self, session_id: str, *, limit: int | None = None) -> list[RoundView]:
        """The session's rounds with their operations, newest first."""
        store = self._undo_store()
        ops = await store.ops(session_id)
        by_round: dict[int, list[OperationRecord]] = {}
        for record in ops:
            if planning.listed(record):
                by_round.setdefault(record.round, []).append(record)
        views = []
        for round_record in reversed(await store.rounds(session_id)):
            views.append(RoundView(
                round=round_record.round, query=round_record.query, started_at=round_record.started_at,
                ended_at=round_record.ended_at,
                operations=[self._view(session_id, r) for r in by_round.get(round_record.round, [])],
            ))
            if limit is not None and len(views) >= limit:
                break
        return views

    def _view(self, session_id: str, record: OperationRecord) -> OperationView:
        reasons = self._blockers(session_id, record)
        return OperationView(
            op_id=record.op_id, round=record.round, tool_name=record.tool_name, args_summary=record.args_summary,
            status=record.status, undoable=not reasons and record.undone_by is None, reason="; ".join(reasons),
            undone_by=record.undone_by, undo_of=record.undo_of, initiator=record.initiator,
            files=[c.key for c in record.changes if c.kind == ChangeKind.PATH],
            undo=planning.summary(record),
        )

    def _blockers(self, session_id: str, record: OperationRecord) -> list[str]:
        if record.status == OpStatus.INTENDED and (session_id, record.op_id) in self._inflight:
            return ["it is still running"]
        objects = self._workspace.objects if self._workspace is not None else None
        return planning.blockers(record, objects.has if objects is not None else (lambda _d: False))

    # --------------------------------------------------------------- planning

    async def plan_undo(
        self, session_id: str, op_ids: list[int], *, initiator: Initiator = Initiator.HUMAN, reason: str = "",
    ) -> UndoPlan:
        """Work out what undoing ``op_ids`` does, with every later operation on the same objects.

        A person may only undo while the session runs no round; the model undoes
        from inside its own round. The plan is stored and runs after a person
        confirms it with :meth:`apply_undo`.
        """
        if initiator == Initiator.HUMAN and session_id in self._running:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg="the agent is running; undo after the round ends")
        plan = await self._build_plan(session_id, sorted(set(op_ids)), initiator, reason)
        await self._undo_store().put_plan(plan)
        return plan

    async def _build_plan(
        self, session_id: str, selected: list[int], initiator: Initiator, reason: str,
    ) -> UndoPlan:
        records = [r for r in await self._undo_store().ops(session_id) if (session_id, r.op_id) not in self._inflight]
        known = {r.op_id: r for r in records}
        for op_id in selected:
            record = known.get(op_id)
            if record is None or not planning.listed(record):
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"there is no operation #{op_id}")
            if record.undone_by is not None:
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                                  error_msg=f"#{op_id} was already undone by #{record.undone_by}")
            blocked = self._blockers(session_id, record)
            if blocked:  # Only taken along by a newer choice; then its undoable part runs.
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                                  error_msg=f"#{op_id} cannot be undone: {'; '.join(blocked)}")
        if not selected:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg="no operation was chosen")
        ordered = planning.closure(records, set(selected))
        current = await self._scan() if self._workspace is not None else None
        operations, changed_after, newest = [], [], set()
        for record in ordered:
            operations.append(PlannedOperation(
                op_id=record.op_id, round=record.round, tool_name=record.tool_name,
                args_summary=record.args_summary, pulled_in=record.op_id not in selected,
                actions=self._actions(record), blockers=self._blockers(session_id, record),
            ))
            # The newest operation on a path decides whether someone changed it since.
            for change in planning.path_changes(record):
                if change.key in newest or current is None:
                    continue
                newest.add(change.key)
                now = current.entries.get(change.key)
                after = Entry.from_list(change.after) if change.after is not None else None
                if not _same_entry(now, after):
                    changed_after.append(change.key)
            for backup in record.external_backups:
                if backup.path not in newest:
                    newest.add(backup.path)
                    if await asyncio.to_thread(changed_since, backup):
                        changed_after.append(backup.path)
        plan = UndoPlan(
            plan_id=uuid.uuid4().hex, session_id=session_id, initiator=initiator, reason=reason, selected=selected,
            operations=operations, changed_after=sorted(changed_after),
        )
        plan.signature = _signature(plan)
        return plan

    def _actions(self, record: OperationRecord) -> list[UndoAction]:
        """What undoing one operation runs, in order: processes, commands, files, environments, outside paths."""
        actions: list[UndoAction] = []

        def add(kind: ActionKind, target: str, detail: str = "") -> None:
            actions.append(UndoAction(action_id=f"{record.op_id}:{len(actions) + 1}", op_id=record.op_id,
                                      kind=kind, target=target, detail=detail))

        if record.pid is not None:
            add(ActionKind.STOP, str(record.pid))
        if record.undo_tool and record.undo_args is not None:
            command = record.undo_args.get("command")
            add(ActionKind.COMMAND, str(command) if record.undo_tool == SHELL_TOOL and command else record.undo_tool,
                "given by the model" if record.undo_tool == SHELL_TOOL else json.dumps(record.undo_args, default=str))
        for command in record.generated_undo:
            add(ActionKind.COMMAND, command, "built from the package lists")
        for change in planning.path_changes(record):
            if change.before is None:
                add(ActionKind.DELETE, change.key)
            elif Entry.from_list(change.before).kind != EntryKind.DIR or change.after is None:
                add(ActionKind.WRITE, change.key)
        for env, before in sorted(record.packages_before.items()):
            if before is None:
                add(ActionKind.REMOVE_ENV, env)
            else:
                add(ActionKind.RESTORE_ENV, env)
        for backup in record.external_backups:
            if backup.error is None:
                add(ActionKind.EXTERNAL, backup.path)
        return actions

    async def decline_undo(self, plan_id: str) -> UndoPlan:
        store = self._undo_store()
        plan = await store.get_plan(plan_id)
        if plan is None or plan.status != UndoStatus.PLANNED:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR, error_msg=f"undo {plan_id} is not waiting")
        plan.status = UndoStatus.DECLINED
        await store.put_plan(plan)
        return plan

    # ---------------------------------------------------------------- applying

    async def apply_undo(self, approval: UndoApproval, *, round_number: int | None = None) -> UndoResult:
        """Run a confirmed plan; the undo becomes an operation of its own.

        The plan is recomputed first; when anything it would do changed since it
        was shown, the plan is refused and must be confirmed again.
        """
        store = self._undo_store()
        plan = await store.get_plan(approval.plan_id)
        if plan is None or plan.status != UndoStatus.PLANNED:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg=f"undo {approval.plan_id} is not waiting for confirmation")
        session_id = plan.session_id
        if plan.initiator == Initiator.HUMAN and session_id in self._running:
            raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                              error_msg="the agent is running; undo after the round ends")
        async with self._session_lock(session_id):
            fresh = await self._build_plan(session_id, plan.selected, plan.initiator, plan.reason)
            if fresh.signature != plan.signature:
                plan.status = UndoStatus.DECLINED
                await store.put_plan(plan)
                raise build_error(StatusCode.DEEPAGENT_INPUT_PARAM_ERROR,
                                  error_msg="what this undo would do changed since it was shown; plan it again")
            records = {r.op_id: r for r in await store.ops(session_id)}
            undo_record = OperationRecord(
                session_id=session_id, op_id=await store.next_op_id(session_id),
                round=round_number if round_number is not None else await store.current_round(session_id),
                tool_name="undo", args_summary=", ".join(f"#{op.op_id}" for op in plan.operations),
                undo_of=[op.op_id for op in plan.operations], initiator=plan.initiator,
            )
            await store.put_op(undo_record)
            plan.status, plan.undo_op_id = UndoStatus.APPLYING, undo_record.op_id
            await store.put_plan(plan)
            before = await self._observe_before(undo_record, [records[op.op_id] for op in plan.operations])
            failed_objects: set[planning.Obj] = set()
            ran_reverse = False
            for planned in plan.operations:
                record = records[planned.op_id]
                if any(planning.related(a, b) for a in planning.objects(record) for b in failed_objects):
                    for action in planned.actions:
                        action.outcome, action.message = EffectOutcome.SKIPPED, "an undo on the same object failed"
                    continue
                ran_reverse |= bool(record.undo_tool) and not any(
                    a.action_id in approval.cancelled_actions for a in planned.actions if a.kind == ActionKind.COMMAND
                )
                await self._undo_operation(record, planned, plan, approval)
                outcomes = [a.outcome for a in planned.actions]
                if EffectOutcome.FAILED in outcomes:
                    failed_objects |= planning.objects(record)
                elif EffectOutcome.CANCELLED not in outcomes:
                    planned.undone = True
                    record.undone_by = undo_record.op_id
                    await store.put_op(record)
            undo_record = await self._observe_after(before, None, None)
            if ran_reverse:
                undo_record.category = EffectCategory.IRREVERSIBLE
                undo_record.detail = "it ran a reverse command, which has no reverse of its own"
            undo_record.status, undo_record.completed_at = OpStatus.SUCCEEDED, time.time()
            await store.put_op(undo_record)
            done = all(op.undone for op in plan.operations)
            plan.status = UndoStatus.COMPLETED if done else UndoStatus.PARTIAL
            await store.put_plan(plan)
        result = UndoResult(plan_id=plan.plan_id, session_id=session_id, status=plan.status,
                            undo_op_id=undo_record.op_id, operations=plan.operations,
                            note=self._note(plan, records))
        if plan.initiator == Initiator.HUMAN:
            await store.add_note(session_id, result.note)
        kind = UndoEventKind.UNDO_APPLIED if done else UndoEventKind.UNDO_PARTIAL
        await self._emit(UndoEvent(kind=kind, session_id=session_id, round=undo_record.round, result=result))
        return result

    async def _undo_operation(
        self, record: OperationRecord, planned: PlannedOperation, plan: UndoPlan, approval: UndoApproval,
    ) -> None:
        wanted: dict[str, Entry | None] = {}
        writes: dict[str, UndoAction] = {}
        for action in planned.actions:
            if action.action_id in approval.cancelled_actions:
                action.outcome = EffectOutcome.CANCELLED
                continue
            if action.kind == ActionKind.STOP:
                message = await asyncio.to_thread(stop_process_group, record.pid, record.pid_started)
                action.outcome, action.message = EffectOutcome.UNDONE, message
            elif action.kind == ActionKind.COMMAND:
                error = await self._run_command(record, action)
                action.outcome, action.message = (EffectOutcome.FAILED, error) if error else (EffectOutcome.UNDONE, "")
            elif action.kind in (ActionKind.WRITE, ActionKind.DELETE):
                if action.target in plan.changed_after and action.target not in approval.include_changed:
                    action.outcome, action.message = EffectOutcome.KEPT, "changed after the agent; kept as it is"
                    continue
                change = next(c for c in planning.path_changes(record) if c.key == action.target)
                wanted[action.target] = Entry.from_list(change.before) if change.before is not None else None
                writes[action.target] = action
        if wanted:  # Files before environments: a Node project's package manager reads package.json.
            report = await asyncio.to_thread(self._workspace.apply, wanted)
            for path, action in writes.items():
                if path in report.failed or path in report.unrecoverable:
                    reason = "its earlier content was not stored" if path in report.unrecoverable else "write failed"
                    action.outcome, action.message = EffectOutcome.FAILED, reason
                else:
                    action.outcome = EffectOutcome.UNDONE
        for action in planned.actions:
            if action.outcome is not None:
                continue
            if action.kind == ActionKind.REMOVE_ENV:
                await asyncio.to_thread(shutil.rmtree, self._workspace.root / action.target, True)
                action.outcome = EffectOutcome.UNDONE
            elif action.kind == ActionKind.RESTORE_ENV:
                error = await self._restore_env(action.target, record.packages_before[action.target] or {})
                action.outcome, action.message = (EffectOutcome.FAILED, error) if error else (EffectOutcome.UNDONE, "")
            elif action.kind == ActionKind.EXTERNAL:
                backup = next(b for b in record.external_backups if b.path == action.target)
                forced = action.target in approval.include_changed
                if action.target in plan.changed_after and not forced:
                    action.outcome, action.message = EffectOutcome.KEPT, "changed after the agent; kept as it is"
                    continue
                outcome, message = await asyncio.to_thread(put_back, backup, self._outside_objects,
                                                           check_after=not forced)
                action.outcome, action.message = outcome, message

    async def _restore_env(self, env: str, target: dict[str, str]) -> str | None:
        from openjiuwen.harness.undo.dependencies import PackageChange

        root = self._workspace.root
        current = await asyncio.to_thread(list_packages, root / env)
        diff = diff_packages(env, current, target)
        if not (diff.remove or diff.install):
            return None
        step = PackageChange(env=env, remove=diff.remove, install=diff.install)
        return await asyncio.to_thread(restore_environment, root, step, target)

    async def _run_command(self, record: OperationRecord, action: UndoAction) -> str | None:
        """Run one undo command or tool through the agent's tool environment, without the model."""
        if record.undo_tool and action.detail != "built from the package lists":
            tool_name, args = record.undo_tool, dict(record.undo_args or {})
        else:
            tool_name, args = SHELL_TOOL, {"command": action.target}
        if tool_name == SHELL_TOOL:
            blocked = self._blocked_command(str(args.get("command") or ""))
            if blocked is not None:
                return blocked
            if self._workspace is not None:
                args.setdefault("workdir", str(self._workspace.root))
        try:
            result = await self._invoke_tool(tool_name, args)
        except Exception as exc:  # Reported on the action; the other objects are still undone.
            return f"{tool_name} raised {type(exc).__name__}: {exc}"[:300]
        if is_failure(result):
            return f"{tool_name} reported failure: {str(result_data(result))[:200]}"
        return None

    def _blocked_command(self, command: str) -> str | None:
        """Check a command again before it runs unattended."""
        from openjiuwen.harness.rails.security.tool_security_rail import PermissionInterruptRail
        from openjiuwen.harness.security.permission_engine.models import PermissionLevel
        from openjiuwen.harness.tools.shell.bash._security import check_injection

        injection = check_injection(command)
        if injection.blocked:
            return f"the command was blocked: {injection.reason}"
        deep_agent = self._rail.deep_agent
        for rail in deep_agent.configured_rails() if deep_agent is not None else []:
            engine = getattr(rail, "engine", None) if isinstance(rail, PermissionInterruptRail) else None
            if engine is not None:
                level, rule = engine.evaluate_global_policy_directly(SHELL_TOOL, {"command": command})
                if level == PermissionLevel.DENY:
                    return f"the command is denied by the permission policy ({rule})"
        return None

    async def _invoke_tool(self, tool_name: str, args: dict) -> object:
        from openjiuwen.core.runner import Runner

        deep_agent = self._rail.deep_agent
        react_agent = deep_agent.react_agent if deep_agent is not None else None
        if react_agent is None:
            raise build_error(StatusCode.DEEPAGENT_RUNTIME_ERROR,
                              error_msg="the agent is not initialized; call DeepAgent.ensure_initialized() first")
        ability_manager = react_agent.ability_manager
        card = ability_manager.get(tool_name)
        tool = Runner.resource_mgr.get_tool(tool_id=card.id or card.name) if card is not None else None
        if tool is None:
            raise build_error(StatusCode.DEEPAGENT_RUNTIME_ERROR,
                              error_msg=f"tool {tool_name} is not available to the agent")
        resolver = ability_manager.execution_environment_resolver
        environment = await resolver() if resolver is not None else ExecutionEnvironment()
        with execution_environment_scope(environment):
            return await tool.invoke(args)

    def _note(self, plan: UndoPlan, records: dict[int, OperationRecord]) -> str:
        """What the model is told: each operation and what undoing it did."""
        cn = self._language == "cn"
        lines = []
        for planned in plan.operations:
            record = records.get(planned.op_id)
            what = f"#{planned.op_id} {planned.tool_name}: {planned.args_summary}"
            done = [_action_text(a, cn) for a in planned.actions if a.outcome == EffectOutcome.UNDONE]
            missed = [_action_text(a, cn) + f"（{a.message}）" if cn else _action_text(a, cn) + f" ({a.message})"
                      for a in planned.actions if a.outcome not in (EffectOutcome.UNDONE, None)]
            if cn:
                head = f"- 第 {record.round if record else planned.round} 轮 {what}"
                status = "已撤销" if planned.undone else "未完全撤销"
                body = f"{status}：{'；'.join(done) or '无需动作'}"
                if missed:
                    body += f"；未完成：{'；'.join(missed)}"
            else:
                head = f"- round {record.round if record else planned.round} {what}"
                status = "undone" if planned.undone else "not fully undone"
                body = f"{status}: {'; '.join(done) or 'nothing to do'}"
                if missed:
                    body += f"; not done: {'; '.join(missed)}"
            lines.append(f"{head} — {body}")
        if cn:
            who = "用户撤销了下列操作" if plan.initiator == Initiator.HUMAN else "已按你的请求撤销下列操作"
            return f"[撤销] {who}。已撤销的操作留下的效果已不存在，之后不要再依赖它们：\n" + "\n".join(lines)
        who = "The user undid these operations" if plan.initiator == Initiator.HUMAN else "Undone as you asked"
        return f"[Undo] {who}. Effects of undone operations no longer exist; do not rely on them:\n" + "\n".join(lines)

    # --------------------------------------------------------------- recording

    def _tracked(self, tool_name: str, card: Any = None) -> bool:
        """Whether calls of ``tool_name`` are scanned and recorded."""
        if tool_name in UNTRACKED_TOOLS:
            return False
        if isinstance(card, McpToolCard) and tool_name not in PER_CALL_TOOLS:
            return self._declarations.for_call(tool_name, {}, card).declaration.category != EffectCategory.NONE
        return True

    async def begin_round(self, session: "Session", deep_agent: "DeepAgent", query: Any = None) -> None:
        """Hold the workspace, number the round, give the model pending undo notes, prepare the first scan."""
        session_id = session.get_session_id()
        if self._workspace_lock is not None:
            refusal = self._workspace_lock.claim(session_id)
            if refusal is not None:
                if session_id not in self._unavailable:
                    self._unavailable[session_id] = refusal
                    logger.warning("undo: off for session %s: %s", session_id, refusal)
                    await self._emit(UndoEvent(kind=UndoEventKind.UNAVAILABLE, session_id=session_id, detail=refusal))
                return
        self._unavailable.pop(session_id, None)
        self._running.add(session_id)
        store = self._undo_store()
        number = await store.next_round(session_id)
        await store.put_round(RoundRecord(session_id=session_id, round=number, query=_query_text(query)))
        notes = await store.take_notes(session_id)
        if notes:
            await self._append_notes(session, deep_agent, notes)
        if self._workspace is not None and self._baseline is None and self._baseline_task is None:
            self._baseline_task = asyncio.create_task(self._first_scan(), name="undo-first-scan")

    async def end_round(self, session: "Session") -> None:
        """Mark the session idle, keep the latest scan, and publish the round's undo list."""
        session_id = session.get_session_id()
        if session_id not in self._running:
            return
        self._running.discard(session_id)
        store = self._undo_store()
        number = await store.current_round(session_id)
        record = await store.get_round(session_id, number)
        if record is not None:
            record.ended_at = time.time()
            await store.put_round(record)
        if self._workspace is not None and self._baseline is not None:
            await store.put_baseline(self._workspace_key, ManifestRecord.build("baseline", self._baseline, None))
        views = await self.list_rounds(session_id, limit=1)
        view = views[0] if views and views[0].round == number else None
        await self._emit(UndoEvent(kind=UndoEventKind.ROUND_READY, session_id=session_id, round=number,
                                   round_view=view))

    async def before_tool(self, session: "Session", ctx: "AgentCallbackContext") -> None:
        """Scan before a call that may change something, back up its declared outside paths, record its intent.

        If the intent cannot be recorded the call is skipped with an error result:
        a change nobody recorded could never be undone.
        """
        session_id = session.get_session_id()
        if session_id in self._unavailable or session_id not in self._running:
            return
        inputs = ctx.inputs
        call_id = str(getattr(getattr(inputs, "tool_call", None), "id", "") or "")
        tool_name = str(getattr(inputs, "tool_name", "") or "")
        skips = ctx.extra.get("_skip_tool_calls")
        if ctx.extra.get("_skip_tool") or (isinstance(skips, dict) and skips.get(call_id)):
            return  # An earlier rail already decided this call does not run.
        card = self._mcp_card(tool_name)
        if not self._tracked(tool_name, card):
            return
        args = parse_args(getattr(inputs, "tool_args", None))
        call = self._declarations.for_call(tool_name, args, card)
        try:
            store = self._undo_store()
            record = OperationRecord(
                session_id=session_id, op_id=0, round=await store.current_round(session_id),
                tool_call_id=call_id, tool_name=tool_name, args_summary=_summary(tool_name, args),
                category=call.declaration.category, detail=call.detail,
            )
            async with self._session_lock(session_id):
                record.op_id = await store.next_op_id(session_id)
                await store.put_op(record)
            self._inflight.add((session_id, record.op_id))
            before = await self._observe_before(record, [], args=args)
        except Exception:  # Fail closed: the call must not run unrecorded.
            logger.exception("undo: cannot record the intent of %s; the call is skipped", tool_name)
            inputs.tool_result = {"success": False, "error": _UNRECORDED}
            inputs.tool_msg = ToolMessage(content=f"Error: {_UNRECORDED}.", tool_call_id=call_id)
            ctx.extra.setdefault("_skip_tool_calls", {})[call_id] = True
            return
        ctx.extra[_RECORD_KEY] = before

    async def after_tool(self, ctx: "AgentCallbackContext", exception: BaseException | None) -> None:
        """Scan again and complete the call's record with what changed and how to undo it."""
        before: _Before | None = ctx.extra.pop(_RECORD_KEY, None)
        if before is None:
            return
        record = before.record
        session_id = record.session_id
        store = self._undo_store()
        try:
            inputs = ctx.inputs
            result = getattr(inputs, "tool_result", None)
            args = parse_args(getattr(inputs, "tool_args", None))
            record = await self._observe_after(before, args, result)
            failed = exception is not None or is_failure(result)
            record.status = OpStatus.FAILED if failed else OpStatus.SUCCEEDED
            if failed:
                record.error = str(exception or result_data(result))[:200]
            declaration = self._declarations.for_call(record.tool_name, args, self._mcp_card(record.tool_name))
            if declaration.declaration.category == EffectCategory.REVERSIBLE:
                record.undo_tool = declaration.declaration.undo_tool
                record.undo_args = build_undo_args(declaration.declaration, args, None if failed else result)
                if record.undo_tool == SHELL_TOOL and not (record.undo_args or {}).get("command"):
                    record.undo_args = None
            data = result_data(result)
            if isinstance(data, dict) and data.get("status") == "started" and isinstance(data.get("pid"), int):
                record.pid = data["pid"]
                record.pid_started = await asyncio.to_thread(process_start_time, data["pid"])
                record.changes.append(Change(kind=ChangeKind.PROCESS, key=str(data["pid"]), after="running"))
            record.completed_at = time.time()
            await store.put_op(record)
        except Exception:  # The intent stays and reads as "outcome unknown".
            logger.exception("undo: cannot record the outcome of %s", record.tool_name)
        finally:
            self._inflight.discard((session_id, record.op_id))

    async def _observe_before(
        self, record: OperationRecord, undoing: list[OperationRecord], *, args: dict | None = None,
    ) -> _Before:
        """Scan, list packages and back up outside paths before ``record`` changes anything."""
        manifest = await self._scan() if self._workspace is not None else None
        envs = await self._list_envs(manifest) if manifest is not None else {}
        managers: list[str] = []
        if args is not None and record.tool_name == SHELL_TOOL:
            manager = global_manager(str(args.get("command") or ""))
            if manager is not None and manager.startswith("conda:"):  # Asks conda where the environment is.
                root = self._workspace.root if self._workspace is not None else None
                manager = await asyncio.to_thread(resolve_global, manager, root)
            if manager is not None:
                managers.append(manager)
        for undone in undoing:  # Redo of an undo needs the lists its commands change.
            managers += [c.key.split("::", 1)[0] for c in undone.changes if c.kind == ChangeKind.GLOBAL]
        global_before = None
        if managers:
            manager = managers[0]
            listed = await asyncio.to_thread(list_global, manager)
            if listed is not None:
                global_before = (manager, listed)
        declared: list[str] = []
        if args is not None:
            paths = args.get(EXTERNAL_PATHS_ARG) if self._declarations.declared_per_call(record.tool_name) else None
            declared = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
            declared += self._outside_file(record.tool_name, args)
            cwd = Path(str(args.get("workdir") or (self._workspace.root if self._workspace else Path.cwd())))
        else:
            declared = [b.path for undone in undoing for b in undone.external_backups if b.error is None]
            cwd = self._workspace.root if self._workspace else Path.cwd()
        if declared:
            record.external_backups = await asyncio.to_thread(self._back_up, declared, cwd)
            await self._undo_store().put_op(record)
        return _Before(record=record, manifest=manifest, envs=envs, global_before=global_before)

    async def _observe_after(self, before: _Before, args: dict | None, result: Any) -> OperationRecord:
        """Scan again and fill the record's changes."""
        record = before.record
        changes: list[Change] = []
        if before.manifest is not None:
            after = await self._scan()
            for path, (old, new) in changed_paths(before.manifest, after).items():
                changes.append(Change(kind=ChangeKind.PATH, key=path,
                                      before=old.to_list() if old else None, after=new.to_list() if new else None))
            envs = await self._list_envs(after)
            packages_before: dict[str, dict[str, str] | None] = {}
            for env in sorted(before.envs.keys() | envs.keys()):
                old_env, new_env = before.envs.get(env), envs.get(env)
                if old_env is None or new_env is None:
                    changes.append(Change(kind=ChangeKind.ENVIRONMENT, key=env,
                                          before="present" if old_env else None, after="present" if new_env else None))
                    if old_env is None:
                        packages_before[env] = None
                    continue
                if old_env.fingerprint == new_env.fingerprint and old_env.packages == new_env.packages:
                    continue
                old_list, new_list = old_env.packages, new_env.packages
                for name in sorted(old_list.keys() | new_list.keys()):
                    if old_list.get(name) != new_list.get(name):
                        changes.append(Change(kind=ChangeKind.PACKAGE, key=f"{env}::{name}",
                                              before=old_list.get(name), after=new_list.get(name)))
                if old_list != new_list:
                    packages_before[env] = old_list
            record.packages_before = packages_before
        if before.global_before is not None:
            manager, old_global = before.global_before
            new_global = await asyncio.to_thread(list_global, manager)
            if new_global is not None:
                command, cannot = global_undo(manager, old_global, new_global)
                record.generated_undo = [command] if command else []
                record.generated_cannot = cannot
                for name in sorted(old_global.keys() | new_global.keys()):
                    if old_global.get(name) != new_global.get(name):
                        changes.append(Change(kind=ChangeKind.GLOBAL, key=f"{manager}::{name}",
                                              before=old_global.get(name), after=new_global.get(name)))
        if record.external_backups:  # Even after a failure: the call may have written part of them.
            record.external_backups = await asyncio.to_thread(
                lambda: [record_after(b, self._file_size_cap) for b in record.external_backups])
            for backup in record.external_backups:
                if backup.error is None and backup.before != backup.after:
                    changes.append(Change(kind=ChangeKind.EXTERNAL, key=backup.path))
            record.external_backups = [b for b in record.external_backups if b.error is not None or b.before != b.after]
        record.changes = changes
        return record

    def _outside_file(self, tool_name: str, args: dict) -> list[str]:
        """The file a file tool writes, when it lies outside the workspace; inside, the scans cover it."""
        target = args.get(FILE_WRITING_TOOLS.get(tool_name, ""))
        if not isinstance(target, str) or not target.strip() or self._workspace is None:
            return []
        root = self._workspace.root
        resolved = resolve_paths([target], root)
        return [target] if any(p != root and root not in p.parents for p in resolved) else []

    def _back_up(self, declared: list[str], cwd: Path) -> list[PathBackup]:
        if self._workspace is None or self._outside_objects is None:
            return [PathBackup(path=path, error="the workspace runs in a sandbox, outside this machine")
                    for path in declared]
        return back_up_paths(declared, cwd, self._workspace.root, self._storage_dir, self._outside_objects,
                             self._file_size_cap)

    def _mcp_card(self, tool_name: str) -> McpToolCard | None:
        """The card an MCP server listed for a model-facing tool name; else ``None``."""
        from openjiuwen.core.runner import Runner

        deep_agent = self._rail.deep_agent
        react_agent = deep_agent.react_agent if deep_agent is not None else None
        if react_agent is None or not tool_name.startswith("mcp_"):
            return None
        card = react_agent.ability_manager.get(tool_name)
        tool = Runner.resource_mgr.get_tool(tool_id=card.id) if card is not None and card.id else None
        listed = getattr(tool, "card", None)
        return listed if isinstance(listed, McpToolCard) else None

    # ---------------------------------------------------------------- scanning

    async def _first_scan(self) -> None:
        """The first scan of the session: reuse the stored one's digests, then scan."""
        try:
            stored = await self._undo_store().get_baseline(self._workspace_key)
            cache = stored.apply(None) if stored is not None else None
            manifest = await asyncio.to_thread(self._workspace.scan, cache)
            async with self._scan_lock:
                if self._baseline is None:
                    self._baseline = manifest
            await self._list_envs(manifest)
        except Exception:  # The next call scans from scratch.
            logger.exception("undo: the first workspace scan failed")

    async def _scan(self) -> Manifest:
        if self._baseline_task is not None:
            await asyncio.shield(self._baseline_task)
        async with self._scan_lock:
            manifest = await asyncio.to_thread(self._workspace.scan, self._baseline)
            self._baseline = manifest
            return manifest

    async def _list_envs(self, manifest: Manifest) -> dict[str, _Env]:
        """Package lists of the workspace's environments; re-listed only when their fingerprint changed."""
        root = self._workspace.root
        envs = [d for d in manifest.dependency_dirs if env_kind(root / d) is not None]

        def refresh() -> dict[str, _Env]:
            current = {}
            for env in envs:
                print_ = fingerprint(root / env)
                cached = self._envs.get(env)
                if cached is None or cached.fingerprint != print_:
                    cached = _Env(print_, list_packages(root / env))
                current[env] = cached
            return current

        current = await asyncio.to_thread(refresh)
        self._envs = dict(current)
        return current

    # ------------------------------------------------------------------ helpers

    def _undo_store(self) -> UndoStore:
        if self._store is None:
            if self._kv_store is None:
                self._storage_dir.mkdir(parents=True, exist_ok=True)
                engine = create_async_engine(f"sqlite+aiosqlite:///{self._storage_dir / _DB_FILENAME}")
                self._kv_store = DbBasedKVStore(engine)
            self._store = UndoStore(self._kv_store)
        return self._store

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        return self._session_locks.setdefault(session_id, asyncio.Lock())

    async def _append_notes(self, session: "Session", deep_agent: "DeepAgent", notes: list[str]) -> None:
        context_engine = deep_agent.react_agent.context_engine
        context = context_engine.get_context(session_id=session.get_session_id())
        if context is None:
            context = await context_engine.create_context(session=session)
        await context.add_messages(UserMessage(
            content="\n\n".join(notes), metadata={OPENJIUWEN_MESSAGE_SOURCE_KIND_METADATA: UNDO_NOTE_SOURCE_KIND},
        ))
        # ReAct reloads the context from the session state when the round starts; save it there too.
        await context_engine.save_contexts(session)

    async def _emit(self, event: UndoEvent) -> None:
        if self._on_event is None:
            return
        try:
            outcome = self._on_event(event)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception:  # A listener must not break recording or undo.
            logger.exception("undo: event listener failed on %s", event.kind.value)


def _same_entry(left: Entry | None, right: Entry | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return left.same_content(right)


def _signature(plan: UndoPlan) -> str:
    """What the plan does, without ids that change each time it is built."""
    shape = [(op.op_id, [(a.kind.value, a.target) for a in op.actions]) for op in plan.operations]
    return hashlib.sha256(json.dumps([shape, plan.changed_after]).encode()).hexdigest()


def _query_text(query: Any, limit: int = 200) -> str:
    text = query if isinstance(query, str) else getattr(query, "content", None) or ""
    text = text if isinstance(text, str) else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _action_text(action: UndoAction, cn: bool) -> str:
    verbs = {
        ActionKind.STOP: ("停止进程", "stopped process"),
        ActionKind.COMMAND: ("执行", "ran"),
        ActionKind.REMOVE_ENV: ("删除环境", "deleted environment"),
        ActionKind.RESTORE_ENV: ("恢复依赖", "restored packages of"),
        ActionKind.WRITE: ("写回", "wrote back"),
        ActionKind.DELETE: ("删除", "deleted"),
        ActionKind.EXTERNAL: ("写回", "put back"),
    }
    verb = verbs[action.kind][0 if cn else 1]
    return f"{verb} {action.target}"
