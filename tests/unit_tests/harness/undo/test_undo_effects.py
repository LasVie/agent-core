# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Effects beyond workspace files: reverse commands, failures, outside paths, processes, packages (V-10, V-11, V-14).

Package managers are faked without the network: a virtual environment's
``bin/python`` is a shell script that implements ``-m pip install`` /
``uninstall`` by writing ``*.dist-info`` directories; ``npm`` on PATH does the same
for ``node_modules`` and for a directory standing in for the global packages.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from openjiuwen.harness.undo import EffectOutcome, UndoStatus
from openjiuwen.harness.undo.dependencies import list_packages
from openjiuwen.harness.undo.processes import _alive
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.undo.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    ops,
    runner,
    script,
    undo,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

FAKE_PIP = r"""#!/bin/sh
SP="$(cd "$(dirname "$0")/.." && pwd)/lib/python3.11/site-packages"
[ "$1" = "-m" ] && [ "$2" = "pip" ] || exit 1
shift 2
case "$1" in
  --version) echo "pip 0 (fake)"; exit 0 ;;
  uninstall) shift
    for a in "$@"; do [ "$a" = "-y" ] && continue; rm -rf "$SP/$a"-*.dist-info; done; exit 0 ;;
  install) shift
    for spec in "$@"; do
      name="${spec%%==*}"; ver="${spec##*==}"
      rm -rf "$SP/$name"-*.dist-info; d="$SP/$name-$ver.dist-info"; mkdir -p "$d"
      printf 'Metadata-Version: 2.1\nName: %s\nVersion: %s\n' "$name" "$ver" > "$d/METADATA"
    done; exit 0 ;;
esac
exit 1
"""

FAKE_NPM = r"""#!/bin/sh
G="$FAKE_NPM_GLOBAL"
cmd="$1"; shift
global=0
case "$cmd" in
  ls)
    printf '{"dependencies":{'; first=1
    for f in "$G"/*; do [ -f "$f" ] || continue
      [ $first = 1 ] || printf ','; printf '"%s":{"version":"%s"}' "$(basename "$f")" "$(cat "$f")"; first=0
    done; printf '}}\n'; exit 0 ;;
  install|i)
    for a in "$@"; do case "$a" in -g|--global) global=1 ;; esac; done
    for s in "$@"; do case "$s" in -*) continue ;; esac
      n="${s%@*}"; v="${s##*@}"; [ "$n" = "$s" ] && v="1.0.0"
      if [ $global = 1 ]; then echo "$v" > "$G/$n"
      else mkdir -p "node_modules/$n"; printf '{"name":"%s","version":"%s"}' "$n" "$v" > "node_modules/$n/package.json"; fi
    done; exit 0 ;;
  uninstall|remove|rm)
    for a in "$@"; do case "$a" in -g|--global) global=1 ;; esac; done
    for a in "$@"; do case "$a" in -*) continue ;; esac
      if [ $global = 1 ]; then rm -f "$G/$a"; else rm -rf "node_modules/$a"; fi
    done; exit 0 ;;
esac
exit 1
"""


def _venv(ws: Path, packages: dict[str, str]) -> Path:
    venv = ws / ".venv"
    (venv / "lib/python3.11/site-packages").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    python = script(venv / "bin/python", FAKE_PIP)
    if packages:
        subprocess.run([str(python), "-m", "pip", "install", *(f"{n}=={v}" for n, v in packages.items())], check=True)
    return python


@pytest.mark.asyncio
async def test_a_reverse_command_runs_and_its_undo_cannot_be_redone(tmp_path, runner):
    ws, outside = tmp_path / "ws", tmp_path / "outside"
    ws.mkdir()
    cache = outside / "cache"
    um = manager(tmp_path)
    with scripted(model(bash(f"mkdir -p {cache}", "c1", side_effect="reversible", reverse=f"rm -r {cache}"))):
        await run(agent(ws, um), "make a cache", "s1")
    assert cache.is_dir()
    [view] = (await ops(um)).values()
    assert view.undoable and view.undo == [f"run rm -r {cache}"]

    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED and not cache.exists()
    redo = next(op for op in (await um.list_rounds("s1"))[0].operations if op.op_id == 2)
    assert not redo.undoable and "no reverse" in redo.reason


@pytest.mark.asyncio
async def test_a_reverse_command_the_shell_checks_refuse_is_not_run(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("mkdir -p cache", "c1", side_effect="reversible", reverse="rm -r $(pwd)/cache"))):
        await run(agent(ws, um), "make a cache", "s1")
    (ws / "cache" / "keep.txt").write_text("mine")  # Made after the agent, so the directory is not deleted.

    _, result = await undo(um, [1])
    [command] = [a for a in result.operations[0].actions if a.kind.value == "command"]
    assert command.outcome == EffectOutcome.FAILED and "blocked" in command.message
    assert result.status == UndoStatus.PARTIAL


@pytest.mark.asyncio
async def test_a_failed_undo_skips_older_operations_on_the_same_object_and_continues(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    llm = model(
        bash("printf one > f.txt", "c1"),
        bash("printf two > f.txt", "c2", side_effect="reversible", reverse="exit 3"),
        bash("printf x > g.txt", "c3"),
    )
    with scripted(llm):
        await run(agent(ws, um), "go", "s1")

    plan, result = await undo(um, [1, 3])
    assert [op.op_id for op in plan.operations] == [3, 2, 1]
    by_id = {op.op_id: op for op in result.operations}
    assert by_id[3].undone and not (ws / "g.txt").exists(), "an operation on another object is still undone"
    assert not by_id[2].undone and any(a.outcome == EffectOutcome.FAILED for a in by_id[2].actions)
    assert all(a.outcome == EffectOutcome.SKIPPED for a in by_id[1].actions)
    assert (ws / "f.txt").read_text() == "one", "#1 was skipped, so f.txt stays as #2 found it"
    assert result.status == UndoStatus.PARTIAL
    assert "#1" in result.note and "#2" in result.note


@pytest.mark.asyncio
async def test_a_declared_outside_path_is_put_back(tmp_path, runner):
    ws, home = tmp_path / "ws", tmp_path / "home"
    ws.mkdir()
    home.mkdir()
    rc = home / ".toolrc"
    rc.write_text("theme=light\n")
    um = manager(tmp_path)
    with scripted(model(bash(f"echo plugin=on >> {rc}", "c1", external=[str(rc)]))):
        await run(agent(ws, um), "enable the plugin", "s1")
    assert rc.read_text() == "theme=light\nplugin=on\n"
    [view] = (await ops(um)).values()
    assert view.undoable and view.undo == [f"put back {rc}"]

    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED and rc.read_text() == "theme=light\n"


@pytest.mark.asyncio
async def test_an_outside_path_changed_afterwards_is_kept(tmp_path, runner):
    ws, home = tmp_path / "ws", tmp_path / "home"
    ws.mkdir()
    home.mkdir()
    rc = home / ".toolrc"
    um = manager(tmp_path)
    with scripted(model(bash(f"echo a > {rc}", "c1", external=[str(rc)]))):
        await run(agent(ws, um), "write it", "s1")
    rc.write_text("a\nmine\n")

    plan, result = await undo(um, [1])
    assert plan.changed_after == [str(rc)]
    assert rc.read_text() == "a\nmine\n" and result.operations[0].actions[0].outcome == EffectOutcome.KEPT


@pytest.mark.asyncio
async def test_a_background_process_is_stopped(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    with scripted(model(bash("sleep 60", "c1", run_in_background=True))):
        await run(agent(ws, um), "serve", "s1")
    [record] = await um._undo_store().ops("s1")
    assert record.pid is not None
    os.kill(record.pid, 0)  # Running.

    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED
    assert result.operations[0].actions[0].message == "stopped"
    assert not _alive(record.pid)


@pytest.mark.asyncio
async def test_a_package_install_in_the_workspace_environment_is_undone_and_redone(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _venv(ws, {"foo": "1.0"})
    um = manager(tmp_path)
    with scripted(model(bash(".venv/bin/python -m pip install bar==2.0 foo==1.1", "c1"))):
        await run(agent(ws, um), "install", "s1")
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}
    [view] = (await ops(um)).values()
    assert view.files == [] and view.undo == ["restore the packages of .venv"]

    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED and list_packages(ws / ".venv") == {"foo": "1.0"}
    _, result = await undo(um, [2])
    assert result.status == UndoStatus.COMPLETED and list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}


@pytest.mark.asyncio
async def test_an_environment_the_call_created_is_deleted(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    um = manager(tmp_path)
    make = (f"mkdir -p .venv/lib/python3.11/site-packages/x-1.0.dist-info && touch .venv/pyvenv.cfg "
            f"&& printf 'Name: x\\nVersion: 1.0\\n' > .venv/lib/python3.11/site-packages/x-1.0.dist-info/METADATA")
    with scripted(model(bash(make, "c1"))):
        await run(agent(ws, um), "make a venv", "s1")
    [view] = (await ops(um)).values()
    assert view.undo == ["delete the environment .venv"]
    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED and not (ws / ".venv").exists()


@pytest.mark.asyncio
async def test_a_global_install_is_undone_and_redone(tmp_path, runner, monkeypatch):
    ws, global_dir, bin_dir = tmp_path / "ws", tmp_path / "global", tmp_path / "bin"
    ws.mkdir()
    global_dir.mkdir()
    (global_dir / "typescript").write_text("5.0.0")
    script(bin_dir / "npm", FAKE_NPM)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_NPM_GLOBAL", str(global_dir))
    um = manager(tmp_path)
    with scripted(model(bash("npm install -g cowsay@1.6.0 typescript@5.4.0", "c1"))):
        await run(agent(ws, um), "install globally", "s1")
    assert (global_dir / "cowsay").exists()
    [view] = (await ops(um)).values()
    assert view.undoable and any("npm uninstall -g cowsay" in line for line in view.undo)

    _, result = await undo(um, [1])
    assert result.status == UndoStatus.COMPLETED
    assert not (global_dir / "cowsay").exists() and (global_dir / "typescript").read_text().strip() == "5.0.0"
    _, result = await undo(um, [2])
    assert result.status == UndoStatus.COMPLETED and (global_dir / "cowsay").read_text().strip() == "1.6.0"
