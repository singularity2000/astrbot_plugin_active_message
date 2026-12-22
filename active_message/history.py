"""Keep proactive delivery provenance outside the platform transcript."""
from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any

from .storage import JsonStateFile


class DeliveryHistory:
    """Index only confirmed deliveries by AstrBot conversation and entry ID."""

    def __init__(self, path: Path, manager: Any, observer: Any) -> None:
        self.file = JsonStateFile(path)
        self.manager = manager
        self.observer = observer
        self.lock = asyncio.Lock()
        self.sessions = None

    async def _index(self) -> dict:
        if self.sessions is None:
            self.sessions = (await self.file.load()).get("sessions", {})
        return self.sessions

    async def _entries(self, cid: str) -> list:
        store = getattr(getattr(self.manager, "db", None), "conversation_store", None)
        if not callable(getattr(store, "read", None)):
            return []
        snapshot = await store.read(cid)
        return snapshot.entries if snapshot else []

    async def record(self, cid: str, history: list, meta: dict, sent_at: datetime) -> None:
        # A failed index write must never retry a confirmed send or history append.
        try:
            entries = await self._entries(cid)
            if not entries or len(entries) != len(history) or any(
                entry["message"] != message for entry, message in zip(entries, history)
            ):
                return
            async with self.lock:
                sessions = await self._index()
                rows = dict(sessions.get(cid, {}))
                rows[entries[-1]["id"]] = {
                    "sent_at": sent_at.isoformat(timespec="seconds"),
                    "run_id": meta["run_id"],
                    "trigger": "manual" if meta.get("manual_test") else "scheduled",
                    "sequence": len(meta["history_saved"]),
                }
                # Drop retired history on the next delivery. Bound inactive sessions too.
                live = {entry["id"] for entry in entries}
                updated = {key: value for key, value in sessions.items() if key != cid}
                updated[cid] = {k: v for k, v in list(rows.items())[-512:] if k in live}
                updated = dict(list(updated.items())[-512:])
                await self.file.save({"version": 1, "sessions": updated})
                self.sessions = updated
        except Exception as exc:
            self.observer.error("PROACTIVE_INDEX_WRITE_FAILED", exc)

    async def project(self, request: Any) -> None:
        """Project once per run on an unchanged suffix, ignoring persona prefixes."""
        cid = getattr(getattr(request, "conversation", None), "cid", None)
        contexts = getattr(request, "contexts", None)
        if not cid or not isinstance(contexts, list) or not contexts:
            return
        try:
            async with self.lock:
                rows = (await self._index()).get(cid)
            if not rows:
                return
            entries = await self._entries(cid)
            offset = len(contexts) - len(entries)
            if not entries or offset < 0 or any(
                contexts[offset + i] != entry["message"] for i, entry in enumerate(entries)
            ):
                return
            result = contexts[:offset]
            previous = None
            for i, entry in enumerate(entries):
                message = contexts[offset + i]
                row = rows.get(entry["id"]) if message["role"] == "assistant" else None
                if row and row["run_id"] != previous:
                    stamp = datetime.fromisoformat(row["sent_at"])
                    weekday = "一二三四五六日"[stamp.weekday()]
                    marker = {
                        "role": "user",
                        "_no_save": True,
                        "content": [{"type": "text", "text": (
                            f"【历史事件：{stamp.isoformat(sep=' ', timespec='seconds')} 周{weekday}，"
                            "助手主动发起了一轮独立聊天，无用户输入。】"
                        )}],
                    }
                    if not result or result[-1] != marker:
                        result.append(marker)
                previous = row["run_id"] if row else None
                result.append(message)
            request.contexts = result
        except Exception as exc:
            self.observer.error("PROACTIVE_INDEX_READ_FAILED", exc)
