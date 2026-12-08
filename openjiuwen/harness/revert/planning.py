# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Which operations a revert must take along, and what reverting each one does.

Pure functions over operation records. An operation's *objects* are the keys of
its changes. Two objects are the same when their kind and key match; a workspace
or outside path is also the same as anything below it, and an environment is the
same as each package in it. Reverting an operation takes along every later
operation, not yet reverted, that changed one of its objects, and so on; all of
them are reverted newest first. A revert is final: it cannot be reverted and is never
taken along.
"""

from __future__ import annotations

from typing import Callable

from openjiuwen.harness.revert.dependencies import shown_version
from openjiuwen.harness.revert.effects import EffectCategory
from openjiuwen.harness.revert.manifest import Entry, EntryKind
from openjiuwen.harness.revert.models import Change, ChangeKind, OperationRecord, OpStatus

Obj = tuple[ChangeKind, str]

FINAL_REVERT = "it is a revert; a revert cannot be reverted"
INTERRUPTED = (
    "it was interrupted before its outcome was recorded; what it changed is unknown, so it cannot be reverted safely"
)


def objects(record: OperationRecord) -> set[Obj]:
    keys = {(change.kind, change.key) for change in record.changes}
    if record.revert_tool:  # A reverse command touches something no scan sees; only this operation owns it.
        keys.add((ChangeKind.PROCESS, f"command:{record.op_id}"))
    return keys


def _below(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def related(left: Obj, right: Obj) -> bool:
    (left_kind, left_key), (right_kind, right_key) = left, right
    if left_kind == right_kind:
        if left_kind in (ChangeKind.PATH, ChangeKind.EXTERNAL):
            return _below(left_key, right_key) or _below(right_key, left_key)
        return left_key == right_key
    kinds = {left_kind, right_kind}
    if kinds == {ChangeKind.ENVIRONMENT, ChangeKind.PACKAGE}:
        env, package = (left_key, right_key) if left_kind == ChangeKind.ENVIRONMENT else (right_key, left_key)
        return package.startswith(env + "::")
    return False


def listed(record: OperationRecord) -> bool:
    """Whether the operation appears in the revert list.

    It changed something, acts outside the workspace, or has no outcome yet. A call
    without an outcome is running or was interrupted; it may have changed things that
    no scan recorded, so it is listed rather than taken for a call that changed nothing.
    """
    return bool(
        record.status == OpStatus.INTENDED
        or record.changes or record.revert_of or record.generated_revert or record.generated_cannot
        or record.pid is not None or record.external_backups
        or record.category in (EffectCategory.REVERSIBLE, EffectCategory.IRREVERSIBLE)
    )


def irreversible(record: OperationRecord) -> bool:
    """Whether it acted outside the workspace in a way no revert undoes: that effect stays after a revert."""
    return record.category == EffectCategory.IRREVERSIBLE or (
        record.category == EffectCategory.REVERSIBLE and not record.revert_args
    )


def shared(earlier: OperationRecord, later: OperationRecord) -> list[str]:
    """The objects of ``later`` that are the same as one of ``earlier``'s, as change keys."""
    mine = objects(earlier)
    return sorted({key for kind, key in objects(later) if any(related((kind, key), obj) for obj in mine)})


def blockers(record: OperationRecord, has_object: Callable[[str], bool] = lambda _digest: True) -> list[str]:
    """Why (part of) the operation cannot be reverted; empty when all of it can.

    ``has_object`` says whether a file digest is still in the object store.
    """
    if record.revert_of:
        return [FINAL_REVERT]
    reasons: list[str] = []
    if record.status == OpStatus.INTENDED:
        reasons.append(INTERRUPTED)
    if record.category == EffectCategory.IRREVERSIBLE:
        reasons.append(record.detail or "it acts outside the workspace in a way that cannot be reverted")
    elif record.category == EffectCategory.REVERSIBLE and not record.revert_args:
        reasons.append("no revert command was given for its effect outside the workspace")
    reasons.extend(record.generated_cannot)
    for change in record.changes:
        if change.kind == ChangeKind.ENVIRONMENT and change.before is not None and change.after is None:
            reasons.append(f"the environment {change.key} was deleted; recreate it by hand")
        elif change.kind == ChangeKind.PATH and change.before is not None:
            entry = Entry.from_list(change.before)
            if entry.kind == EntryKind.SKIPPED or (entry.kind == EntryKind.FILE and not has_object(entry.digest)):
                reasons.append(f"the earlier content of {change.key} was not stored")
    for backup in record.external_backups:
        if backup.error is not None:
            reasons.append(f"{backup.path} was not backed up: {backup.error}")
        elif backup.after_error is not None:
            done = "created" if backup.before is None else "wrote"
            reasons.append(f"the call {done} {backup.path}, but its state after the call could not be recorded "
                           f"({backup.after_error}), so it cannot be checked or put back safely; it is left as it is")
    return reasons


def refusals(record: OperationRecord, reasons: list[str]) -> list[str]:
    """Of the operation's ``blockers`` (``reasons``), those that keep it from being chosen directly.

    All of them, unless each is a gap in its global package lists (``generated_cannot``)
    and something else of it can still be reverted: such an operation is chosen like
    any other, and its plan lists the gaps that stay.
    """
    gaps = set(record.generated_cannot)
    if reasons and all(reason in gaps for reason in reasons) and summary(record):
        return []
    return reasons


def closure(records: list[OperationRecord], selected: set[int]) -> list[OperationRecord]:
    """The selected operations and every later one, not yet reverted and not a revert, sharing an object; newest first.

    A revert between them put its objects back to what the operations before it left, so it stays as it is.
    """
    chosen = {record.op_id: record for record in records if record.op_id in selected}
    pending = list(chosen.values())
    while pending:
        current = pending.pop()
        mine = objects(current)
        for later in records:
            done = later.reverted_by is not None or bool(later.revert_of)
            if later.op_id <= current.op_id or later.op_id in chosen or done:
                continue
            if any(related(a, b) for a in mine for b in objects(later)):
                chosen[later.op_id] = later
                pending.append(later)
    return sorted(chosen.values(), key=lambda record: record.op_id, reverse=True)


def path_changes(record: OperationRecord) -> list[Change]:
    return [change for change in record.changes if change.kind == ChangeKind.PATH]


def package_changes(record: OperationRecord, env: str) -> dict[str, tuple[str | None, str | None]]:
    """Each package the call changed in ``env``: its version before the call and after it, ``None`` when absent."""
    prefix = env + "::"
    return {change.key[len(prefix):]: (change.before, change.after) for change in record.changes
            if change.kind == ChangeKind.PACKAGE and change.key.startswith(prefix) and change.key != prefix}


def package_detail(record: OperationRecord, env: str) -> str:
    """What putting back the call's packages in ``env`` does, such as ``foo 1.1 → 1.0, uninstall bar 2.0``."""
    parts = []
    for name, (before, after) in sorted(package_changes(record, env).items()):
        if before is None:
            parts.append(f"uninstall {name} {shown_version(after)}")
        elif after is None:
            parts.append(f"reinstall {name} {shown_version(before)}")
        else:
            parts.append(f"{name} {shown_version(after)} → {shown_version(before)}")
    return ", ".join(parts)


def summary(record: OperationRecord) -> list[str]:
    """What reverting the operation does, one short line per kind of action."""
    lines: list[str] = []
    if record.pid is not None:
        lines.append(f"stop background process {record.pid}")
    if record.revert_tool:
        command = (record.revert_args or {}).get("command")
        lines.append(f"run {command}" if command else f"call {record.revert_tool}")
    lines.extend(f"run {command}" for command in record.generated_revert)
    for change in record.changes:
        if change.kind == ChangeKind.ENVIRONMENT and change.before is None:
            lines.append(f"delete the environment {change.key}")
    envs = sorted(env for env, before in record.packages_before.items() if before is not None)
    for env in envs:
        detail = package_detail(record, env)
        lines.append(f"restore the packages of {env}: {detail}" if detail else f"restore the packages of {env}")
    paths = path_changes(record)
    deletes = [c.key for c in paths if c.before is None and c.after is not None]
    writes = [c.key for c in paths if c.before is not None and Entry.from_list(c.before).kind != EntryKind.DIR]
    if writes:
        lines.append("write back " + _names(writes))
    if deletes:
        lines.append("delete " + _names(deletes))
    lines.extend(f"restore the permissions of {change.key}: {mode_detail(change)}"
                 for change in paths if mode_detail(change))
    lines.extend(f"put back {backup.path}" for backup in record.external_backups
                 if backup.error is None and backup.after_error is None)
    return lines


def mode_detail(change: Change) -> str:
    """For a directory that is still there with other permissions: ``0700 → 0755``, after then before; else empty."""
    if change.before is None or change.after is None:
        return ""
    before, after = Entry.from_list(change.before), Entry.from_list(change.after)
    if before.kind != EntryKind.DIR or after.kind != EntryKind.DIR:
        return ""
    return f"{after.mode & 0o7777:04o} → {before.mode & 0o7777:04o}"


def _names(paths: list[str], limit: int = 3) -> str:
    shown = ", ".join(paths[:limit])
    return shown if len(paths) <= limit else f"{shown} and {len(paths) - limit} more"
