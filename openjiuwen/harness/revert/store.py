# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operation records, rounds, plans and pending notes over a ``BaseKVStore``.

Keys live under ``revert:``:

- ``revert:<session>:op:<12-digit id>``, ``revert:<session>:op_seq``
- ``revert:<session>:round:<6-digit number>``, ``revert:<session>:round_seq``
- ``revert:<session>:notes``: revert notes not yet saved in the session's model context, as
  ``{"id", "text"}`` objects (older entries are plain strings)
- ``revert:plan:<id>``
- ``revert:workspace:<key>:baseline``: the latest workspace scan
"""

from __future__ import annotations

import hashlib
import json
from typing import TypeVar

from pydantic import BaseModel

from openjiuwen.core.common.exception.codes import StatusCode
from openjiuwen.core.common.exception.errors import build_error
from openjiuwen.core.foundation.store.base_kv_store import BaseKVStore
from openjiuwen.harness.revert.manifest import ManifestRecord
from openjiuwen.harness.revert.models import SCHEMA_VERSION, OperationRecord, RoundRecord, RevertPlan

_PREFIX = "revert"
_RecordT = TypeVar("_RecordT", bound=BaseModel)


def _note_id(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _text(raw: str | bytes | None) -> str | None:
    return raw.decode() if isinstance(raw, bytes) else raw


def _load(model: type[_RecordT], raw: str | bytes | None) -> _RecordT | None:
    if raw is None:
        return None
    record = model.model_validate_json(raw)
    version = getattr(record, "schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise build_error(
            StatusCode.DEEPAGENT_RUNTIME_ERROR, error_msg=f"unknown {model.__name__} schema_version {version}",
        )
    return record


class RevertStore:
    def __init__(self, kv_store: BaseKVStore):
        self._kv = kv_store

    async def _next(self, key: str) -> int:
        current = int(_text(await self._kv.get(key)) or 0) + 1
        await self._kv.set(key, str(current))
        return current

    # ---------------------------------------------------------------- operations

    async def next_op_id(self, session_id: str) -> int:
        return await self._next(f"{_PREFIX}:{session_id}:op_seq")

    async def put_op(self, record: OperationRecord) -> None:
        await self._kv.set(f"{_PREFIX}:{record.session_id}:op:{record.op_id:012d}", record.model_dump_json())

    async def get_op(self, session_id: str, op_id: int) -> OperationRecord | None:
        return _load(OperationRecord, await self._kv.get(f"{_PREFIX}:{session_id}:op:{op_id:012d}"))

    async def ops(self, session_id: str) -> list[OperationRecord]:
        """Every operation of the session, oldest first."""
        raw = await self._kv.get_by_prefix(f"{_PREFIX}:{session_id}:op:")
        return [_load(OperationRecord, value) for _key, value in sorted(raw.items())]

    # -------------------------------------------------------------------- rounds

    async def next_round(self, session_id: str) -> int:
        return await self._next(f"{_PREFIX}:{session_id}:round_seq")

    async def current_round(self, session_id: str) -> int:
        return int(_text(await self._kv.get(f"{_PREFIX}:{session_id}:round_seq")) or 0)

    async def put_round(self, record: RoundRecord) -> None:
        await self._kv.set(f"{_PREFIX}:{record.session_id}:round:{record.round:06d}", record.model_dump_json())

    async def get_round(self, session_id: str, number: int) -> RoundRecord | None:
        return _load(RoundRecord, await self._kv.get(f"{_PREFIX}:{session_id}:round:{number:06d}"))

    async def rounds(self, session_id: str) -> list[RoundRecord]:
        raw = await self._kv.get_by_prefix(f"{_PREFIX}:{session_id}:round:")
        return [_load(RoundRecord, value) for _key, value in sorted(raw.items())]

    # --------------------------------------------------------------------- notes

    async def add_note(self, session_id: str, note: str, note_id: str | None = None) -> None:
        """Queue a note for the model; ``note_id`` marks it in the context, by default a digest of the text."""
        notes = await self.pending_notes(session_id)
        entries = [{"id": nid, "text": text} for nid, text in [*notes, (note_id or _note_id(note), note)]]
        await self._kv.set(f"{_PREFIX}:{session_id}:notes", json.dumps(entries, ensure_ascii=False))

    async def pending_notes(self, session_id: str) -> list[tuple[str, str]]:
        """Notes not yet saved in the session's context, oldest first, as ``(id, text)``. Reading keeps them."""
        raw = json.loads(_text(await self._kv.get(f"{_PREFIX}:{session_id}:notes")) or "[]")
        return [(entry["id"], entry["text"]) if isinstance(entry, dict) else (_note_id(entry), entry)
                for entry in raw]

    async def ack_notes(self, session_id: str, note_ids: set[str]) -> None:
        """Drop the notes now saved in the session's context; notes queued since stay."""
        key = f"{_PREFIX}:{session_id}:notes"
        left = [{"id": nid, "text": text} for nid, text in await self.pending_notes(session_id) if nid not in note_ids]
        if left:
            await self._kv.set(key, json.dumps(left, ensure_ascii=False))
        else:
            await self._kv.delete(key)

    # --------------------------------------------------------------------- plans

    async def put_plan(self, plan: RevertPlan) -> None:
        await self._kv.set(f"{_PREFIX}:plan:{plan.plan_id}", plan.model_dump_json())

    async def get_plan(self, plan_id: str) -> RevertPlan | None:
        return _load(RevertPlan, await self._kv.get(f"{_PREFIX}:plan:{plan_id}"))

    # ----------------------------------------------------------------- workspace

    async def get_baseline(self, workspace_key: str) -> ManifestRecord | None:
        raw = await self._kv.get(f"{_PREFIX}:workspace:{workspace_key}:baseline")
        return ManifestRecord.from_json(raw) if raw is not None else None

    async def put_baseline(self, workspace_key: str, record: ManifestRecord) -> None:
        await self._kv.set(f"{_PREFIX}:workspace:{workspace_key}:baseline", record.to_json())

    async def delete_session(self, session_id: str) -> None:
        await self._kv.delete_by_prefix(f"{_PREFIX}:{session_id}:")
