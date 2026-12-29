"""Work stopped by Claude's usage limit that the OpenAI fallback could not finish, saved until the limit resets.

One entry per thread and person, on disk so a restart keeps it. bot.py starts each entry once after the
reset, as the person who asked. No Slack or bot imports, so the record is testable.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Callable

from review_requests import _write_json_atomically
from turn_journal import EVENT_KEYS

logger = logging.getLogger(__name__)

# Past the longest (weekly) limit window, an entry is stale and is dropped with a note.
MAX_WAIT_SECONDS = 8 * 24 * 3600


class LimitWaitStore:
    """Thread-safe record of waiting work. An unreadable file is set aside, never overwritten."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self._path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, dict] | None = None
        self._unwritten = False

    def add(self, event: dict, *, not_before: float, stopped_at: str, handoff_from: str | None = None,
            note: bool = False, limit_resumes: int = 0) -> None:
        """Save the turn's message, after any of the same person's messages already waiting in the thread.

        ``note`` marks an event whose text is home-base's own resume note, not the person's words. It and
        ``handoff_from`` stay with joined work, so text the person did not write is never passed off as theirs.
        ``limit_resumes`` is the turn's count of hard-limit continuations.
        """
        saved = {key: event[key] for key in EVENT_KEYS if key in event}
        with self._lock:
            entries = self._load()
            earlier = entries.get(_key(event))
            if earlier and message_id(event) in _messages(earlier):
                # Slack sent it again after a restart; replacing the entry would lose the messages joined to it.
                return
            joined = []
            if earlier:
                texts = [earlier["event"].get("text"), event.get("text")]
                saved["text"] = "\n\n".join(text for text in texts if text)
                files = [*(earlier["event"].get("files") or ()), *(event.get("files") or ())]
                if files:
                    saved["files"] = files
                note = note or earlier["note"]
                joined = [*earlier.get("joined", ()), message_id(earlier["event"])]
                handoff_from = handoff_from or earlier.get("handoff_from")
            self._save({**entries, _key(event): {
                "event": saved, "handoff_from": handoff_from, "note": note, "stopped_at": stopped_at,
                "not_before": float(not_before), "added_at": self._clock(), "limit_resumes": limit_resumes,
                "joined": joined,
            }})

    def has(self, thread_ts: str, *, message: str | None) -> bool:
        """Whether the message is saved, alone or as part of joined work."""
        with self._lock:
            return any(_thread(entry["event"]) == thread_ts
                       and message in _messages(entry)
                       for entry in self._load().values())

    def remove(self, thread_ts: str, *, user: str | None = None, message: str | None = None,
               durable: bool = False) -> bool:
        """Drop the thread's entries, or only the person's or the message's; True when one was dropped.

        ``durable`` keeps them when the drop cannot be written, so work about to start never also starts after a restart.
        """
        with self._lock:
            entries = self._load()
            kept = {key: entry for key, entry in entries.items() if not (
                _thread(entry["event"]) == thread_ts
                and user in (None, entry["event"].get("user"))
                and message in (None, message_id(entry["event"]))
            )}
            if len(kept) == len(entries):
                return False
            # Gone from memory first: a failed write must not let dropped work start.
            self._entries = kept
            try:
                self._save(kept)
            except OSError as exc:
                if durable:
                    self._entries = entries
                    logger.warning("Waiting work stays saved, its removal could not be written: %s", type(exc).__name__)
                    return False
                # due() writes it again, so a restart does not bring dropped work back.
                self._unwritten = True
                logger.warning("Could not write the usage-limit waits: %s", type(exc).__name__)
            return True

    def due(self) -> tuple[list[dict], list[dict]]:
        """(due, expired) entries, oldest first. They stay recorded until removed."""
        now = self._clock()
        with self._lock:
            entries = sorted(self._load().values(), key=lambda entry: entry["added_at"])
            if self._unwritten:
                try:
                    self._save(self._entries)
                except OSError:
                    pass
        expired = [entry for entry in entries if now - entry["added_at"] > MAX_WAIT_SECONDS]
        return [entry for entry in entries if entry["not_before"] <= now and entry not in expired], expired

    def _load(self) -> dict[str, dict]:
        if self._entries is None:
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                self._entries = {key: entry for key, entry in data.items() if _valid(entry)}
            except FileNotFoundError:
                self._entries = {}
            except (ValueError, AttributeError):
                os.replace(self._path, self._path.with_name(f"{self._path.name}.corrupt-{int(time.time())}"))
                self._entries = {}
        return self._entries

    def _save(self, entries: dict[str, dict]) -> None:
        _write_json_atomically(self._path, entries, ".limit-waits.")
        self._entries = entries
        self._unwritten = False


def _thread(event: dict) -> str:
    return event.get("thread_ts") or event.get("ts") or ""


def message_id(event: dict) -> str | None:
    """What tells two messages apart: every button click on one message carries that message's ``ts``."""
    return event.get("client_msg_id") or event.get("ts")


def _messages(entry: dict) -> tuple:
    """The id of every message the entry holds."""
    return (message_id(entry["event"]), *entry.get("joined", ()))


def _key(event: dict) -> str:
    return f"{_thread(event)}:{event.get('user', '')}"


def _valid(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("event"), dict)
        and isinstance(entry.get("note"), bool)
        and isinstance(entry.get("stopped_at"), str)
        and all(isinstance(entry.get(key), (int, float)) for key in ("not_before", "added_at"))
    )
