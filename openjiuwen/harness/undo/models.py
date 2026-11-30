# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Records of tool operations, undo plans and their results.

An *operation* is one tool call and everything it left behind. Each operation
lists its *changes*: one per object it touched (a workspace path, a package in a
dependency environment, a global package, a path outside the workspace, a
background process). Undoing an operation brings each of its objects back to the
state before the call. An undo is itself recorded as an operation; it is final
and cannot be undone.
"""

from __future__ import annotations

import time
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from openjiuwen.harness.undo.effects import EffectCategory

SCHEMA_VERSION = 1


class OpStatus(str, Enum):
    INTENDED = "intended"
    """Recorded before the call; no outcome yet. Read as unknown once its process is gone."""
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    """The tool raised or reported failure. What it changed before failing is still recorded."""


class ChangeKind(str, Enum):
    PATH = "path"
    """A workspace path; ``before`` and ``after`` are manifest entries as lists, ``None`` when absent."""
    PACKAGE = "package"
    """A package in a workspace dependency environment, keyed ``<env>::<name>``; values are versions."""
    ENVIRONMENT = "environment"
    """A workspace dependency environment itself, keyed by its path; values are ``"present"`` or ``None``."""
    GLOBAL = "global"
    """A globally installed package, keyed ``<manager>::<name>``; values are versions."""
    EXTERNAL = "external"
    """A declared path outside the workspace, keyed by its absolute path; see ``external_backups``."""
    PROCESS = "process"
    """A background process the call started, keyed by its pid."""


class Change(BaseModel):
    kind: ChangeKind
    key: str
    before: Any = None
    after: Any = None


class EffectOutcome(str, Enum):
    UNDONE = "undone"
    FAILED = "failed"
    KEPT = "kept"
    """Left as it is because someone changed it after the agent."""
    CANCELLED = "cancelled"
    """The person unchecked it in the confirmation."""
    SKIPPED = "skipped"
    """Not tried, because an undo on the same object failed first."""


class PathBackup(BaseModel):
    """One path outside the workspace that a call declared it writes, before and right after the call.

    Entries are ``Entry.to_list()`` values keyed by POSIX path relative to the
    parent of ``path``, so the path itself is keyed by its own name.
    """

    path: str
    before: dict[str, list] | None = None
    """``None`` when the path did not exist before the call."""
    error: str | None = None
    """Why the path was not backed up; it cannot be put back then."""
    after: dict[str, list] | None = None
    after_taken: bool = False


class Initiator(str, Enum):
    HUMAN = "human"
    MODEL = "model"


class OperationRecord(BaseModel):
    """One tool call and what it left behind."""

    schema_version: int = SCHEMA_VERSION
    session_id: str
    op_id: int
    """Number in the session, from 1; shown to people and the model as ``#op_id``."""
    round: int
    tool_call_id: str = ""
    tool_name: str
    args_summary: str = ""
    category: EffectCategory = EffectCategory.NONE
    """What the call does outside the workspace, from the declaration table or the call's own declaration."""
    detail: str = ""
    """Why ``category`` was chosen when it overrides a declaration, such as an outward command."""
    status: OpStatus = OpStatus.INTENDED
    error: str | None = None
    changes: list[Change] = Field(default_factory=list)
    undo_tool: str | None = None
    """Tool that reverses the call's effect outside the workspace: the shell for a model-given reverse command."""
    undo_args: dict[str, Any] | None = None
    generated_undo: list[str] = Field(default_factory=list)
    """Shell commands built from global package lists before and after the call."""
    generated_cannot: list[str] = Field(default_factory=list)
    packages_before: dict[str, dict[str, str] | None] = Field(default_factory=dict)
    """Full package list before the call of each environment the call changed; ``None``: it did not exist."""
    external_backups: list[PathBackup] = Field(default_factory=list)
    pid: int | None = None
    pid_started: str | None = None
    undo_of: list[int] = Field(default_factory=list)
    """For an undo: the operations it undid."""
    initiator: Initiator | None = None
    """For an undo: who asked for it."""
    undone_by: int | None = None
    """The undo operation that undid this one."""
    created_at: float = Field(default_factory=time.time)
    completed_at: float | None = None


class RoundRecord(BaseModel):
    schema_version: int = SCHEMA_VERSION
    session_id: str
    round: int
    query: str = ""
    """The start of the user's input for the round."""
    started_at: float = Field(default_factory=time.time)
    ended_at: float | None = None


class OperationView(BaseModel):
    """One line of the undo list."""

    op_id: int
    round: int
    tool_name: str
    args_summary: str
    status: OpStatus
    undoable: bool
    reason: str = ""
    """Why it cannot be undone, when ``undoable`` is false."""
    undone_by: int | None = None
    undo_of: list[int] = Field(default_factory=list)
    initiator: Initiator | None = None
    files: list[str] = Field(default_factory=list)
    """Workspace paths it changed."""
    undo: list[str] = Field(default_factory=list)
    """What undoing it does, one short line per action."""


class RoundView(BaseModel):
    round: int
    query: str
    started_at: float
    ended_at: float | None = None
    operations: list[OperationView] = Field(default_factory=list)


class ActionKind(str, Enum):
    STOP = "stop"
    COMMAND = "command"
    REMOVE_ENV = "remove_env"
    RESTORE_ENV = "restore_env"
    WRITE = "write"
    DELETE = "delete"
    EXTERNAL = "external"


class UndoAction(BaseModel):
    action_id: str
    """``<op_id>:<n>``; the person cancels a command by this id."""
    op_id: int
    kind: ActionKind
    target: str
    """The path, environment, command or pid acted on."""
    detail: str = ""
    outcome: EffectOutcome | None = None
    message: str = ""


class PlannedOperation(BaseModel):
    op_id: int
    round: int
    tool_name: str
    args_summary: str
    pulled_in: bool = False
    """Added because it changed the same object after a selected operation."""
    actions: list[UndoAction] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    """Parts of it that cannot be undone."""
    undone: bool = False


class UndoStatus(str, Enum):
    PLANNED = "planned"
    APPLYING = "applying"
    COMPLETED = "completed"
    PARTIAL = "partial"
    DECLINED = "declined"


class UndoPlan(BaseModel):
    """What undoing a set of operations would do; a person confirms it before it runs."""

    schema_version: int = SCHEMA_VERSION
    plan_id: str
    session_id: str
    initiator: Initiator = Initiator.HUMAN
    reason: str = ""
    selected: list[int] = Field(default_factory=list)
    operations: list[PlannedOperation] = Field(default_factory=list)
    """Newest first, the order they are undone in."""
    changed_after: list[str] = Field(default_factory=list)
    """Paths someone changed after the agent; left as they are unless the approval includes them."""
    status: UndoStatus = UndoStatus.PLANNED
    signature: str = ""
    """Digest of what the plan would do; the plan is recomputed and compared before it runs."""
    undo_op_id: int | None = None
    created_at: float = Field(default_factory=time.time)


class UndoApproval(BaseModel):
    plan_id: str
    include_changed: list[str] = Field(default_factory=list)
    """Paths in ``changed_after`` to overwrite anyway."""
    cancelled_actions: list[str] = Field(default_factory=list)
    """Action ids not to run."""


class UndoResult(BaseModel):
    plan_id: str
    session_id: str
    status: UndoStatus
    undo_op_id: int | None = None
    operations: list[PlannedOperation] = Field(default_factory=list)
    note: str = ""
    """What happened, in the words the model is given."""


class UndoEventKind(str, Enum):
    ROUND_READY = "round_ready"
    UNDO_APPLIED = "undo_applied"
    UNDO_PARTIAL = "undo_partial"
    UNAVAILABLE = "unavailable"


class UndoEvent(BaseModel):
    kind: UndoEventKind
    session_id: str
    round: int | None = None
    detail: str = ""
    round_view: RoundView | None = None
    result: UndoResult | None = None
