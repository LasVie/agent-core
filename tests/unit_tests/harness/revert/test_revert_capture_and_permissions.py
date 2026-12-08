# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Calls whose effect was not fully read, and directories whose permissions changed.

- A file outside the workspace that the call wrote but that is over the size cap after the call stays
  listed, with the reason it cannot be reverted; it is left on disk.
- A directory that only got other permissions gets them back; the revert counts as done only once
  they read back as before.
"""
from __future__ import annotations

import os
import stat

import pytest

from openjiuwen.core.common.exception.errors import BaseError
from openjiuwen.harness.revert import ActionKind, EffectOutcome, OpStatus, RevertEventKind, RevertStatus
from openjiuwen.harness.revert.tool import render_rounds
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    calls,
    manager,
    model,
    ops,
    revert,
    rounds_of,
    runner,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and permission bits are POSIX")

A_32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
B_33 = A_32 + "6"


def _mode(path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _notes_in(request) -> list[str]:
    texts = [str(m.get("content") if isinstance(m, dict) else getattr(m, "content", "")) for m in request]
    return [text for text in texts if text.startswith(("[撤销]", "[Revert]"))]


@pytest.mark.asyncio
async def test_an_outside_file_over_the_cap_after_the_call_is_listed_and_not_reverted(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    a, b = outside / "a.txt", outside / "b.txt"
    um = manager(tmp_path, file_size_cap=32)
    llm = model()
    rounds_of(llm, [calls(("write_file", {"file_path": str(a), "content": A_32}, "c1"))],
              [calls(("write_file", {"file_path": str(b), "content": B_33}, "c2"))])
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "write a", "s1")
        await run(ag, "write b", "s1")
    assert (a.stat().st_size, b.stat().st_size) == (32, 33)

    listed = await ops(um)
    assert set(listed) == {str(a), str(b)}, "both calls are listed"
    first, second = listed[str(a)], listed[str(b)]
    assert first.revertible and first.revert == [f"put back {a}"]
    assert second.op_id == 2 and second.status == OpStatus.SUCCEEDED and not second.revertible
    assert f"the call created {b}" in second.reason and "larger than 32 bytes" in second.reason
    assert second.revert == [], "nothing is offered for it"
    record = {r.op_id: r for r in await um._revert_store().ops("s1")}[2]
    [backup] = record.external_backups
    assert backup.before is None and backup.after_error == "larger than 32 bytes" and not backup.after_taken
    assert [(c.kind.value, c.key) for c in record.changes] == [("external", str(b))]
    text = render_rounds(await um.list_rounds("s1"))
    assert f"#2 write_file: {b} — cannot be reverted: {second.reason}" in text, "the model sees it and why"

    with pytest.raises(BaseError) as refused:
        await um.plan_revert("s1", [2])
    assert "#2 cannot be reverted" in str(refused.value) and "larger than 32 bytes" in str(refused.value)
    assert b.read_text() == B_33

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and [op.op_id for op in result.operations] == [1]
    assert not a.exists() and b.read_text() == B_33


@pytest.mark.asyncio
async def test_an_outside_file_under_the_cap_is_still_put_back(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    a = outside / "a.txt"
    um = manager(tmp_path, file_size_cap=33)
    with scripted(model(calls(("write_file", {"file_path": str(a), "content": B_33}, "c1")))):
        await run(agent(ws, um), "write a", "s1")
    [view] = (await ops(um)).values()
    assert view.revertible
    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED and not a.exists()


def _archive(ws):
    archive = ws / "archive"
    archive.mkdir()
    ledger = archive / "ledger.txt"
    ledger.write_text("ledger line 1\nledger line 2\n")
    ledger.chmod(0o640)
    archive.chmod(0o755)
    return archive, ledger


@pytest.mark.asyncio
async def test_a_directory_that_only_got_other_permissions_gets_them_back(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    archive, ledger = _archive(ws)
    um = manager(tmp_path)
    llm = model()
    rounds_of(llm, [bash("chmod 0700 archive", "c1")], [])
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "lock the archive", "s1")
        assert _mode(archive) == 0o700
        [view] = (await ops(um)).values()
        assert view.revertible and view.revert == ["restore the permissions of archive: 0700 → 0755"]

        plan, result = await revert(um, [1])
        await run(ag, "what changed?", "s1")

    [action] = plan.operations[0].actions
    assert (action.kind, action.target, action.detail) == (ActionKind.MODE, "archive", "0700 → 0755")
    assert plan.operations[0].blockers == []
    assert _mode(archive) == 0o755
    assert ledger.read_text() == "ledger line 1\nledger line 2\n" and _mode(ledger) == 0o640, "only the directory"
    [done] = result.operations[0].actions
    assert done.outcome == EffectOutcome.REVERTED
    assert result.status == RevertStatus.COMPLETED
    cn = result.note.startswith("[撤销]")
    assert ("已恢复 archive/ 权限：0700 → 0755" if cn else "restored the permissions of archive/: 0700 → 0755") \
        in result.note
    assert ("无需动作" if cn else "nothing to do") not in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note, "the model is told the same"


@pytest.mark.parametrize("chmod, reason", [
    ("raise", "chmod failed: Operation not permitted"),
    ("ignore", "its permissions read 0700 after chmod, not 0755"),
])
@pytest.mark.asyncio
async def test_a_permission_restore_that_does_not_take_is_reported_as_failed(tmp_path, runner, monkeypatch,
                                                                              chmod, reason):
    ws = tmp_path / "ws"
    ws.mkdir()
    archive, _ledger = _archive(ws)
    events = []

    async def on_event(event):
        events.append(event.kind)

    um = manager(tmp_path, on_event=on_event)
    llm = model()
    rounds_of(llm, [bash("chmod 0700 archive", "c1")], [])
    real_chmod = os.chmod

    def stuck_chmod(path, mode, *args, **kwargs):
        if os.fspath(path) != os.fspath(archive):
            return real_chmod(path, mode, *args, **kwargs)
        if chmod == "raise":
            raise PermissionError(1, "Operation not permitted", os.fspath(path))
        return None  # Claims success, changes nothing.

    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "lock the archive", "s1")
        monkeypatch.setattr(os, "chmod", stuck_chmod)
        _, result = await revert(um, [1])
        monkeypatch.undo()
        await run(ag, "what changed?", "s1")

    assert _mode(archive) == 0o700
    [action] = result.operations[0].actions
    assert (action.outcome, action.message) == (EffectOutcome.FAILED, reason)
    assert not result.operations[0].reverted and result.status == RevertStatus.PARTIAL
    cn = result.note.startswith("[撤销]")
    expected = (f"没有完成：恢复 archive/ 权限：0700 → 0755（{reason}）" if cn
                else f"not done: restore the permissions of archive/: 0700 → 0755 ({reason})")
    assert expected in result.note
    assert ("整体结果：部分完成" if cn else "Overall: partly done") in result.note
    [note] = _notes_in(llm.call_history[-1])
    assert note == result.note
    view = (await ops(um))["chmod 0700 archive"]
    assert view.reverted_by is None and view.revertible, "it can be reverted again once the cause is fixed"
    assert RevertEventKind.REVERT_PARTIAL in events and RevertEventKind.REVERT_APPLIED not in events


@pytest.mark.asyncio
async def test_permissions_the_person_changed_again_are_kept_unless_included(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    archive, _ledger = _archive(ws)
    um = manager(tmp_path)
    with scripted(model(bash("chmod 0700 archive", "c1"))):
        await run(agent(ws, um), "lock the archive", "s1")
    archive.chmod(0o750)  # The person opens it for the group afterwards.

    plan, result = await revert(um, [1])
    assert plan.changed_after == ["archive"]
    assert result.operations[0].actions[0].outcome == EffectOutcome.KEPT and _mode(archive) == 0o750

    um2 = manager(tmp_path / "again")
    with scripted(model(bash("chmod 0700 archive", "c1"))):
        archive.chmod(0o755)
        await run(agent(ws, um2), "lock the archive", "s1")
    archive.chmod(0o750)
    _, result = await revert(um2, [1], include_changed=["archive"])
    assert result.operations[0].actions[0].outcome == EffectOutcome.REVERTED and _mode(archive) == 0o755


@pytest.mark.asyncio
async def test_an_outside_path_unread_after_a_call_taken_along_is_left_as_it_is(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    b = outside / "b.txt"
    um = manager(tmp_path, file_size_cap=32)
    llm = model()
    rounds_of(llm, [calls(("write_file", {"file_path": str(b), "content": A_32}, "c1"))],
              [bash(f"printf %s {B_33} > {b}", "c2", external=[str(b)])])  # write_file must read it first.
    with scripted(llm):
        ag = agent(ws, um)
        await run(ag, "write b", "s1")
        await run(ag, "write b again", "s1")

    plan, result = await revert(um, [1])
    later = next(op for op in plan.operations if op.op_id == 2)
    assert later.pulled_in and later.pulled_by == 1 and later.shared == [str(b)]
    assert later.actions == [], "a path nobody could read back is not put back"
    assert any("larger than 32 bytes" in reason for reason in later.blockers)
    assert b.read_text() == B_33, "what the call left stays"
    assert result.status == RevertStatus.PARTIAL
