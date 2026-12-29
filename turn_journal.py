"""A durable record of person turns in flight, so a restart resumes them instead of dropping them.

Every person turn (and every message waiting for one) is written here when it arrives and removed
when ``process_message_async`` returns. A restart kills the process without running that cleanup,
so whatever is left at startup is work the restart interrupted. ``plan_recovery`` turns those leftovers
into one action per thread: resume the running turn, re-deliver messages that never ran, or park.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

# The event keys kept for a re-delivery; nothing else from Slack's payload is stored.
EVENT_KEYS = ("type", "user", "channel", "channel_type", "thread_ts", "ts", "text", "files", "client_msg_id")
# A message that never ran is re-delivered at most this many times across restarts.
MAX_REDELIVERIES = 2


class TurnJournal:
    """Thread-safe, file-backed journal of person turns; every change is written atomically."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        # Set when the previous run's journal could not be read or set aside: this run writes nothing over it.
        self._frozen = False
        # Set when a replaced entry is gone from memory but may still be on disk.
        self._unwritten = False

    @property
    def frozen(self) -> bool:
        """Nothing is written this run, so an ``add`` that returns an id has not reached the disk."""
        return self._frozen

    def start(self) -> list[dict]:
        """What the previous run left behind. Each stays recorded until the turn that replaces it starts
        (``add(..., replaces=)``) or it is removed, so a second restart before then finds it again."""
        with self._lock:
            try:
                text = self._path.read_text(encoding="utf-8")
            except FileNotFoundError:
                text = None
            except OSError:
                self._frozen = True
                raise
            previous = []
            if text is not None:
                try:
                    data = json.loads(text)
                    previous = [entry for entry in data.get("entries", []) if _valid(entry)]
                except (ValueError, AttributeError, TypeError):
                    # Kept aside for a person to read, never overwritten.
                    try:
                        os.replace(self._path, self._path.with_name(f"{self._path.name}.corrupt-{int(time.time())}"))
                    except OSError:
                        self._frozen = True
                        raise
            self._entries = {entry["id"]: entry for entry in previous}
            self._write()
            return [json.loads(json.dumps(entry)) for entry in previous]

    def add(self, event: dict, *, handoff_from: str | None = None, attempt: int = 0,
            replaces: str | None = None, note: bool = False, limit_resumes: int = 0,
            usage_resumed: bool = False) -> str:
        """Record a turn; ``limit_resumes`` is how many hard-limit continuations led to it, and ``usage_resumed``
        whether home-base already restarted it after a usage limit. Both are kept across restarts."""
        entry_id = uuid.uuid4().hex
        entry = {
            "id": entry_id,
            "event": {key: event[key] for key in EVENT_KEYS if key in event},
            "channel": event.get("channel", ""),
            "thread_ts": event.get("thread_ts") or event.get("ts") or "",
            "handoff_from": handoff_from,
            "attempt": attempt,
            "note": note,
            "limit_resumes": limit_resumes,
            "usage_resumed": usage_resumed,
            "state": "waiting",
            "status_ts": None,
            "added_at": time.time(),
        }
        with self._lock:
            replaced = self._entries.pop(replaces or "", None)
            self._entries[entry_id] = entry
            try:
                self._write()
            except Exception:
                # A failed add leaves no orphan for a later write to persist. The replaced entry stays gone:
                # its turn runs now, and an unrecorded turn is better than one that runs twice.
                del self._entries[entry_id]
                self._unwritten = self._unwritten or replaced is not None
                raise
        return entry_id

    def mark_running(self, entry_id: str | None, provider: str) -> None:
        """The turn started on ``provider`` ("claude" or "codex"); only that provider's session can resume it."""
        with self._lock:
            entry = self._entries.get(entry_id or "")
            if entry is not None and (entry["state"], entry.get("provider")) != ("running", provider):
                entry["state"] = "running"
                entry["provider"] = provider
                self._write()

    def set_status(self, channel: str, thread_ts: str, status_ts: str | None) -> None:
        """Remember the live status line of the turn running in that thread, to mark it after a restart."""
        if not status_ts:
            return
        with self._lock:
            for entry in self._entries.values():
                if entry["state"] == "running" and entry["channel"] == channel and entry["thread_ts"] == thread_ts:
                    entry["status_ts"] = status_ts
                    self._write()
                    return

    def reset_limit_resumes(self, entry_id: str | None) -> None:
        """A person joined that turn: it starts a new run of hard-limit continuations, also after a restart."""
        with self._lock:
            entry = self._entries.get(entry_id or "")
            if entry is not None and entry.get("limit_resumes"):
                entry["limit_resumes"] = 0
                self._write()

    def remove(self, entry_id: str | None) -> None:
        """Drop an entry, and write out any earlier drop that did not reach the disk."""
        with self._lock:
            if self._entries.pop(entry_id or "", None) is not None or self._unwritten:
                self._write()

    def _write(self) -> None:
        if self._frozen:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.writing")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"version": 1, "entries": list(self._entries.values())}, handle)
            os.replace(tmp, self._path)
            self._unwritten = False
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise


def _valid(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("id"), str) and bool(entry["id"])
        and isinstance(entry.get("event"), dict)
        and isinstance(entry.get("channel"), str) and bool(entry["channel"])
        and isinstance(entry.get("thread_ts"), str) and bool(entry["thread_ts"])
        and isinstance(entry.get("attempt"), int)
        and entry.get("state") in ("waiting", "running")
    )


def plan_recovery(entries: list[dict], has_session) -> list[dict]:
    """One plan per thread, in arrival order.

    A plan has the thread's stale status lines; ``park`` when its running turn was already a recovery
    (a person decides whether it goes on), otherwise an optional ``resume`` entry (a running turn whose
    provider still has its session: ``has_session(thread_ts, provider)``); then ``redeliver`` entries
    (messages that never ran, and a running turn with nothing to resume, sent again as sent).
    ``dropped`` counts messages over the re-delivery cap. ``entries`` is everything the thread left.
    """
    threads: dict[tuple[str, str], list[dict]] = {}
    for entry in sorted(entries, key=lambda item: (_ts(item), item.get("added_at", 0))):
        threads.setdefault((entry["channel"], entry["thread_ts"]), []).append(entry)
    plans = []
    for (channel, thread_ts), group in threads.items():
        plan = {
            "channel": channel, "thread_ts": thread_ts,
            "status": [entry["status_ts"] for entry in group if entry.get("status_ts")],
            "park": False, "resume": None, "redeliver": [], "dropped": 0, "entries": group,
        }
        running = [entry for entry in group if entry["state"] == "running"]
        waiting = [entry for entry in group if entry["state"] == "waiting"]
        if any(entry["attempt"] > 0 for entry in running):
            # The recovery itself was cut off: it does not run a third time, but messages that never ran still do.
            plan["park"] = True
        elif running:
            if has_session(thread_ts, running[-1].get("provider", "claude")):
                plan["resume"] = running[-1]
            else:
                waiting = running + waiting
        for entry in waiting:
            if entry["attempt"] >= MAX_REDELIVERIES:
                plan["dropped"] += 1
            else:
                plan["redeliver"].append(entry)
        plans.append(plan)
    return plans


def _ts(entry: dict) -> float:
    try:
        return float(entry["event"].get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0
