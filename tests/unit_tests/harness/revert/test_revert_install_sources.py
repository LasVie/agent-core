# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reinstalling an old version looks where the call installed from (B_20261209_0940_revert-install-sources).

A call that installed with ``--no-index --find-links ./wheels`` had its packages from
that directory only; reinstalling the old version without those options asks an index
that may not have it. The options are kept with the call, a local directory made
absolute, and passed again.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from openjiuwen.harness.revert import RevertStatus
from openjiuwen.harness.revert.dependencies import global_revert, list_packages, pip_source_options
from tests.unit_tests.fixtures.deep_agent_interrupts import run, scripted
from tests.unit_tests.harness.revert.support import (  # noqa: F401
    agent,
    bash,
    manager,
    model,
    rounds_of,
    runner,
    script,
    revert,
)

posix = pytest.mark.skipif(os.name != "posix", reason="the shell commands and fakes are POSIX")

OFFLINE_PIP = r"""#!/bin/sh
# pip without an index: a package installs only from a --find-links directory holding its wheel.
SP="$(cd "$(dirname "$0")/.." && pwd)/lib/python3.11/site-packages"
[ "$1" = "-m" ] && [ "$2" = "pip" ] || exit 1
shift 2
case "$1" in
  --version) echo "pip 0 (fake)"; exit 0 ;;
  uninstall) shift
    for a in "$@"; do [ "$a" = "-y" ] && continue; rm -rf "$SP/$a"-*.dist-info; done; exit 0 ;;
  install) shift
    links=""; specs=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --no-index) shift ;;
        -f|--find-links) links="$2"; shift 2 ;;
        *) specs="$specs $1"; shift ;;
      esac
    done
    for spec in $specs; do
      if [ -z "$links" ] || [ ! -f "$links/${spec%%==*}-${spec##*==}-py3-none-any.whl" ]; then
        echo "ERROR: Could not find a version that satisfies the requirement $spec (from versions: none)" >&2
        exit 1
      fi
    done
    for spec in $specs; do
      name="${spec%%==*}"; ver="${spec##*==}"
      rm -rf "$SP/$name"-*.dist-info; d="$SP/$name-$ver.dist-info"; mkdir -p "$d"
      printf 'Metadata-Version: 2.1\nName: %s\nVersion: %s\n' "$name" "$ver" > "$d/METADATA"
    done; exit 0 ;;
esac
exit 1
"""


def test_the_source_options_of_a_pip_install_are_kept(tmp_path):
    ws = tmp_path / "ws"
    command = ".venv/bin/python -m pip install --no-index --find-links ./wheels foo==1.1"
    assert pip_source_options(command, ws) == ["--no-index", "--find-links", str(ws / "wheels")]


@pytest.mark.parametrize("command, expected", [
    ("pip install -f wheels --index-url=https://mirror/simple -ihttps://other/simple foo",
     ["--find-links", "{ws}/wheels", "--index-url", "https://mirror/simple", "--index-url", "https://other/simple"]),
    ("cd env && pip3 install --find-links=../wheels foo", ["--find-links", "{ws}/wheels"]),
    ("uv pip install -f/opt/wheels --extra-index-url https://x/simple --trusted-host x foo",
     ["--find-links", "/opt/wheels", "--extra-index-url", "https://x/simple", "--trusted-host", "x"]),
    ("pip install --no-index -f w a && pip install --no-index -f w b", ["--no-index", "--find-links", "{ws}/w"]),
    ("pip download -f wheels foo && pip install foo", []),
    ("pip install --find-links https://host/links/ foo", ["--find-links", "https://host/links/"]),
])
def test_source_options_are_read_as_pip_reads_them(tmp_path, command, expected):
    ws = tmp_path / "ws"
    assert pip_source_options(command, ws) == [word.format(ws=ws) for word in expected]


def test_a_local_source_in_an_unknown_directory_is_left_out(tmp_path):
    assert pip_source_options("pip install --no-index -f wheels -f /opt/wheels foo", None) == \
        ["--no-index", "--find-links", "/opt/wheels"]
    assert pip_source_options("cd - && pip install -f wheels foo", tmp_path) == []


def test_a_global_pip_revert_installs_from_the_same_sources():
    command, _ = global_revert("pip:/usr/bin/pip3", {"foo": "1.0"}, {"foo": "1.1", "bar": "2.0"},
                               sources=["--no-index", "--find-links", "/w/wheels"])
    assert command == "/usr/bin/pip3 uninstall -y bar && /usr/bin/pip3 install --no-index --find-links /w/wheels foo==1.0"


def _offline_venv(ws: Path, packages: dict[str, str], wheels: list[str]) -> None:
    venv = ws / ".venv"
    for name, version in packages.items():
        dist = venv / f"lib/python3.11/site-packages/{name}-{version}.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    script(venv / "bin/python", OFFLINE_PIP)
    (ws / "wheels").mkdir()
    for wheel in wheels:
        (ws / "wheels" / f"{wheel}-py3-none-any.whl").write_text("")


@posix
@pytest.mark.asyncio
async def test_an_offline_upgrade_is_reverted_from_its_local_wheels(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _offline_venv(ws, {"foo": "1.0"}, ["foo-1.0", "foo-1.1", "bar-2.0"])
    um = manager(tmp_path)
    pip = ".venv/bin/python -m pip install --no-index --find-links ./wheels"
    llm = model()
    rounds_of(llm, [bash(f"{pip} foo==1.1", "c1")], [bash(f"{pip} bar==2.0", "c2")])
    ag = agent(ws, um)
    with scripted(llm):
        await run(ag, "upgrade foo", "s1")
        await run(ag, "add bar", "s1")
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.1"}

    _, result = await revert(um, [1])
    assert result.status == RevertStatus.COMPLETED, [a.message for op in result.operations for a in op.actions]
    assert list_packages(ws / ".venv") == {"bar": "2.0", "foo": "1.0"}, "bar, installed later, stays"


@posix
@pytest.mark.asyncio
async def test_an_old_version_missing_from_the_source_is_reported_and_can_be_retried(tmp_path, runner):
    ws = tmp_path / "ws"
    ws.mkdir()
    _offline_venv(ws, {"foo": "1.0"}, ["foo-1.1"])
    um = manager(tmp_path)
    with scripted(model(bash(".venv/bin/python -m pip install --no-index -f wheels foo==1.1", "c1"))):
        await run(agent(ws, um), "upgrade foo", "s1")

    _, result = await revert(um, [1])
    [action] = result.operations[0].actions
    assert result.status == RevertStatus.PARTIAL and "foo==1.0" in action.message
    assert f"--find-links {ws / 'wheels'}" in action.message, "the error names where pip looked"

    (ws / "wheels" / "foo-1.0-py3-none-any.whl").write_text("")
    _, retried = await revert(um, [1])
    assert retried.status == RevertStatus.COMPLETED and list_packages(ws / ".venv") == {"foo": "1.0"}
