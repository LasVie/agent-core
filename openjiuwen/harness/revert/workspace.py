# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scan a workspace into a manifest, compare two scans, and put chosen paths back.

A tool call's file changes are the difference between the scan before it and the
scan after it. Reverting the call writes each changed path back to its entry in the
scan before, or deletes it when it did not exist then: a directory with all that is in
it by then, except kept directories; a directory that only got other permissions gets
its old permissions back.

Three kinds of directory stay out of the scans:

- dependency directories, named in ``dependency_dirs`` at any depth, and conda
  environments (a directory with ``conda-meta/history``) whatever their name; their
  package lists are kept instead;
- build outputs, named in ``build_output_dirs`` **and** ignored by git, so a
  ``build/`` that holds sources is still scanned;
- kept directories, given as paths in ``kept_dirs``, such as the agent's memory.

``.git`` is scanned like any other directory and is exempt from the size cap.
Everything here is synchronous; callers run it in a worker thread.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from openjiuwen.core.common.logging import logger
from openjiuwen.harness.revert.dependencies import is_conda_env
from openjiuwen.harness.revert.manifest import Entry, EntryKind, Manifest
from openjiuwen.harness.revert.objects import ObjectStore

DEFAULT_DEPENDENCY_DIRS = frozenset({"node_modules", ".venv", "venv", ".tox"})
DEFAULT_BUILD_OUTPUT_DIRS = frozenset({"dist", "build", "target", ".next"})
_GIT_TIMEOUT_S = 10


def _git(root: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            input=stdin, capture_output=True, text=True, timeout=_GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


@dataclass
class ApplyReport:
    """What putting paths back did."""

    written: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    unrecoverable: list[str] = field(default_factory=list)
    """Paths whose earlier content was never stored (over the size cap or unreadable)."""
    failed: list[str] = field(default_factory=list)


def _depth(path: str) -> int:
    return path.count("/")


def changed_paths(before: Manifest, after: Manifest) -> dict[str, tuple[Entry | None, Entry | None]]:
    """Every path whose entry differs between two scans, with its entry in each (``None``: absent)."""
    changes: dict[str, tuple[Entry | None, Entry | None]] = {}
    for path in before.entries.keys() | after.entries.keys():
        old, new = before.entries.get(path), after.entries.get(path)
        if old is None or new is None or not old.same_content(new):
            changes[path] = (old, new)
    return dict(sorted(changes.items()))


class WorkspaceSnapshot:
    """Scans one workspace directory and writes paths back from an :class:`ObjectStore`."""

    def __init__(
        self,
        root: Path,
        objects: ObjectStore,
        *,
        dependency_dirs: frozenset[str] = DEFAULT_DEPENDENCY_DIRS,
        build_output_dirs: frozenset[str] = DEFAULT_BUILD_OUTPUT_DIRS,
        kept_dirs: frozenset[str] = frozenset(),
    ):
        self.root = root
        self.objects = objects
        self._dependency_dirs = dependency_dirs
        self._build_output_dirs = build_output_dirs
        self._kept_dirs = kept_dirs

    # --------------------------------------------------------------------- scan

    def scan(self, cache: Manifest | None) -> Manifest:
        """Record every path under the root; reuse digests whose stat ``cache`` still trusts."""
        manifest = Manifest(scan_ns=time.time_ns())
        if not self.root.is_dir():
            return manifest
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            base = Path(dirpath)
            candidates = [
                (base / name).relative_to(self.root).as_posix()
                for name in dirnames
                if name in self._build_output_dirs and not (base / name).is_symlink()
            ]
            ignored = self._git_ignored(candidates) if candidates else set()
            manifest.build_outputs.extend(sorted(ignored))
            kept = []
            for name in dirnames:
                full = base / name
                rel = full.relative_to(self.root).as_posix()
                if full.is_symlink():
                    manifest.entries[rel] = self._link_entry(full)
                elif name in self._dependency_dirs or is_conda_env(full):
                    manifest.dependency_dirs.append(rel)
                elif rel in ignored or rel in self._kept_dirs:
                    continue
                else:
                    manifest.entries[rel] = Entry(EntryKind.DIR, mode=full.lstat().st_mode)
                    kept.append(name)
            dirnames[:] = kept
            for name in filenames:
                full = base / name
                rel = full.relative_to(self.root).as_posix()
                entry = self._file_entry(full, rel, cache)
                if entry is not None:
                    manifest.entries[rel] = entry
        return manifest

    def _link_entry(self, full: Path) -> Entry:
        st = full.lstat()
        return Entry(EntryKind.LINK, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino,
                     mode=st.st_mode, link=os.readlink(full))

    def _file_entry(self, full: Path, rel: str, cache: Manifest | None) -> Entry | None:
        try:
            st = full.lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return self._link_entry(full)
        if not stat.S_ISREG(st.st_mode):
            return None  # Devices, pipes and sockets are not recorded.
        if cache is not None:
            trusted = cache.trusted(rel, st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode)
            if trusted is not None and (trusted.digest is None or self.objects.has(trusted.digest)):
                return trusted
        capped = not (rel == ".git" or rel.startswith(".git/"))
        try:
            digest = self.objects.put(full, st.st_size, capped=capped)
        except FileNotFoundError:
            return None
        except OSError:
            logger.warning("revert: cannot read %s; its content is not stored", rel)
            digest = None
        kind = EntryKind.FILE if digest is not None else EntryKind.SKIPPED
        return Entry(kind, digest, st.st_size, st.st_mtime_ns, st.st_ino, st.st_mode)

    def _git_ignored(self, paths: list[str]) -> set[str]:
        """The ``paths`` git ignores; none when this is not a git work tree."""
        completed = _git(self.root, "check-ignore", "--stdin", stdin="\n".join(p + "/" for p in paths))
        if completed is None or completed.returncode not in (0, 1):
            return set()
        return {line.rstrip("/") for line in completed.stdout.splitlines() if line}

    # -------------------------------------------------------------------- apply

    def apply(self, wanted: dict[str, Entry | None]) -> ApplyReport:
        """Make each path hold its wanted entry; ``None`` deletes the path.

        Deletions run deepest first, then directories are created shallowest first,
        then files and links are written. A directory is deleted with everything in it,
        scanned or not, except a kept directory and the directories that lead to it.
        """
        report = ApplyReport()
        for path, entry in sorted(wanted.items(), key=lambda item: _depth(item[0]), reverse=True):
            if entry is None:
                self._remove(path, report)
        for path, entry in sorted(wanted.items(), key=lambda item: _depth(item[0])):
            if entry is not None and entry.kind == EntryKind.DIR:
                full = self.root / path
                try:
                    if full.is_symlink() or (full.exists() and not full.is_dir()):
                        full.unlink()
                    full.mkdir(parents=True, exist_ok=True)
                except OSError:
                    report.failed.append(path)
        for path, entry in sorted(wanted.items()):
            if entry is None or entry.kind == EntryKind.DIR:
                continue
            if entry.kind == EntryKind.SKIPPED or (entry.kind == EntryKind.FILE and not self.objects.has(entry.digest)):
                report.unrecoverable.append(path)
            elif self._write(path, entry):
                report.written.append(path)
            else:
                report.failed.append(path)
        return report

    def set_mode(self, path: str, mode: int) -> str | None:
        """Give the directory at ``path`` the permission bits ``mode``, the directory only, not what is in it.

        Returns ``None`` once its permissions read back as ``mode``, else why not.
        """
        full = self.root / path
        try:
            if full.is_symlink() or not full.is_dir():
                return "it is no longer a directory"
            os.chmod(full, mode)
            now = stat.S_IMODE(full.lstat().st_mode)
        except OSError as exc:
            return f"chmod failed: {exc.strerror or exc}"
        if now != mode:
            return f"its permissions read {now:04o} after chmod, not {mode:04o}"
        return None

    def _write(self, path: str, entry: Entry) -> bool:
        full = self.root / path
        try:
            full.parent.mkdir(parents=True, exist_ok=True)
            if full.is_dir() and not full.is_symlink():
                shutil.rmtree(full)
            if entry.kind == EntryKind.LINK:
                if full.is_symlink() or full.exists():
                    full.unlink()
                os.symlink(entry.link, full)
            else:
                self.objects.materialize(entry.digest, full, entry.mode)
            return True
        except OSError:
            logger.warning("revert: failed to write back %s", path, exc_info=True)
            return False

    def _remove(self, path: str, report: ApplyReport) -> None:
        full = self.root / path
        try:
            if full.is_dir() and not full.is_symlink():
                self._remove_tree(path)
            else:
                full.unlink(missing_ok=True)
            report.deleted.append(path)
        except OSError:
            logger.warning("revert: failed to remove %s", path, exc_info=True)
            report.failed.append(path)

    def _remove_tree(self, path: str) -> None:
        """Delete the directory at ``path`` and what is in it, but no kept directory."""
        if path in self._kept_dirs:
            return
        if not any(kept.startswith(path + "/") for kept in self._kept_dirs):
            shutil.rmtree(self.root / path)
            return
        for child in (self.root / path).iterdir():
            rel = f"{path}/{child.name}"
            if child.is_dir() and not child.is_symlink():
                self._remove_tree(rel)
            else:
                child.unlink()
