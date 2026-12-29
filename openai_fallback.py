"""Governed one-turn Codex execution for Claude credit-limit fallback."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import re
import subprocess
import threading
import time
from typing import Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from session_lifecycle import wait_for_turn_completion


CLAUDE_LIMIT_RE = re.compile(
    r"You've hit your (?:(?:usage|weekly|monthly|spend|session|daily|opus|sonnet|haiku|fable|\d+-hour) ){0,3}limit",
    re.IGNORECASE,
)
LIMIT_RESET_RE = re.compile(
    r"resets\s+(?:([A-Z][a-z]{2})\s+(\d{1,2}),?\s+)?(?:at\s+)?(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(am|pm)"
    r"(?:\s*\(([^)]+)\))?",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
LIMIT_RESET_BUFFER = 120  # seconds, so a resume never lands a minute before the limit lifts
LIMIT_RESET_GRACE = timedelta(minutes=5)  # a reset this recent has just passed; it is not tomorrow's
# The model name the Claude CLI puts on messages it writes itself, such as a usage-limit notice
SYNTHETIC_MODEL = "<synthetic>"


def is_claude_limit_notice(text: str) -> bool:
    """Return whether Claude emitted an account usage-limit notice."""
    return CLAUDE_LIMIT_RE.search(text) is not None


def limit_reset_epoch(text: str, now: datetime | None = None, local_zone=None) -> float | None:
    """The next 'resets [Sep 2 at] 4pm (Zone)' time as an epoch, read in that zone, else the host's; None if absent."""
    match = LIMIT_RESET_RE.search(text)
    if not match:
        return None
    month_name, day, hour, minute, meridiem, zone_name = match.groups()
    hour = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
    minute = int(minute or 0)
    zone = local_zone
    if zone_name:
        try:
            zone = ZoneInfo(zone_name.strip())
        except Exception:
            pass
    if zone is not None:
        current = (now or datetime.now(timezone.utc)).astimezone(zone)
    else:
        # Naive local time, so the conversion below applies the host's DST rules for the reset date.
        current = now or datetime.now()
    try:
        if month_name:
            month = _MONTHS.index(month_name.lower()) + 1
            reset = current.replace(month=month, day=int(day), hour=hour, minute=minute,
                                    second=0, microsecond=0, fold=0)
            if reset <= current - LIMIT_RESET_GRACE:
                reset = reset.replace(year=reset.year + 1)
        else:
            reset = current.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
            if reset <= current - LIMIT_RESET_GRACE:
                reset += timedelta(days=1)
    except ValueError:
        return None
    if reset < current:
        reset = current
    return reset.timestamp() + LIMIT_RESET_BUFFER


def fallback_error_kind(error: str | None) -> str:
    """Return a content-free failure category safe for service logs."""
    return {
        "Codex fallback timed out": "timeout",
        "Codex fallback could not start": "start",
    }.get(error, "provider")


REASON_MAX_CHARS = 200
# Codex's own plain-text failures, reported in fixed words so nothing it quotes gets through.
_PLAIN_REASONS = (
    (re.compile(r"usage limit|out of credits|quota", re.IGNORECASE), "the OpenAI account is at its usage limit"),
    (re.compile(r"rate limit|too many requests|\b429\b", re.IGNORECASE), "OpenAI is rate limiting this account"),
    (re.compile(r"\b401\b|unauthorized|not logged in|log ?in again|refresh token", re.IGNORECASE),
     "Codex is not logged in to OpenAI"),
    (re.compile(r"context window|context length|too long", re.IGNORECASE), "the conversation is too long for the model"),
    (re.compile(r"stream disconnected|connection|timed? ?out|\b50[0234]\b|overloaded|at capacity", re.IGNORECASE),
     "OpenAI could not be reached or is overloaded"),
)
_UNSAFE_REASON_RE = re.compile(
    r"https?://\S+|\S+@\S+|\b(?:sk|org|proj|req|resp|sess)[-_][\w-]+|(?=[A-Za-z+/_=-]*\d)[A-Za-z0-9+/_=-]{20,}"
    r"|[A-Za-z0-9+/_=-]{32,}", re.IGNORECASE,
)


def _error_object(detail: object) -> dict:
    """The provider's own error envelope (an ``error`` object) in a Codex failure, parsed or ending its text; else {}."""
    if isinstance(detail, str) and "{" in detail:
        try:
            detail = json.loads(detail[detail.index("{"):])
        except ValueError:
            return {}
    if not isinstance(detail, dict):
        return {}
    inner = detail.get("error")
    if isinstance(inner, dict):
        return {"status": detail.get("status"), **inner}
    message = detail.get("message")
    return _error_object(message) if isinstance(message, str) else {}


def provider_error_reason(detail: object) -> str | None:
    """Why the provider failed a turn, short and safe to post in Slack; None when it gave nothing usable.

    Only a structured error's own message is quoted. Free text is matched to fixed wording, because it
    could repeat part of the prompt.
    """
    error = _error_object(detail)
    message = error.get("message")
    if isinstance(message, str) and (error.get("status") or error.get("type") or error.get("code")):
        text = _UNSAFE_REASON_RE.sub("[removed]", message)
        text = " ".join(re.sub(r"[<>`*_~|&\[\]()!\x00-\x1f\x7f]", " ", text).replace("@", " ").split())
        if len(text) > REASON_MAX_CHARS:
            text = text[:REASON_MAX_CHARS].rsplit(" ", 1)[0] + "..."
        if text:
            status = error.get("status")
            return f"{text.rstrip('.')} (HTTP {status})" if isinstance(status, int) else text.rstrip(".")
    outer = detail.get("message") if isinstance(detail, dict) else detail
    plain = message if isinstance(message, str) else outer
    if isinstance(plain, str):
        return next((reason for pattern, reason in _PLAIN_REASONS if pattern.search(plain)), None)
    return None


def fallback_error_reason(result: "CodexTurnResult") -> str:
    """The failed turn's reason for a person: the provider's own when it gave one, else the kind of failure."""
    return result.reason or {
        "timeout": "it ran out of time", "start": "Codex could not start",
    }.get(fallback_error_kind(result.error), "OpenAI gave no reason")


def model_notice_text(model: str, previous: str = "") -> str | None:
    """Build truthful model attribution, excluding CLI synthetic envelopes."""
    if not model or model == SYNTHETIC_MODEL or model == previous:
        return None
    if previous:
        return f"model changed: {previous} → {model}"
    return f"model: {model}"


@dataclass
class CodexTurnResult:
    session_id: str | None = None
    texts: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    error: str | None = None
    reason: str | None = None  # why the provider failed it, safe to post


def parse_codex_events(lines: Iterable[str]) -> CodexTurnResult:
    """Extract only routing metadata and assistant text from `codex exec --json`."""
    result = CodexTurnResult()
    for line in lines:
        try:
            event = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        event_type = event.get("type", "")
        if event_type == "thread.started":
            result.session_id = event.get("thread_id") or event.get("thread", {}).get("id")
        elif event_type == "item.completed":
            item = event.get("item") or {}
            if item.get("type") in {"agent_message", "agentMessage"}:
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and text.strip():
                    result.texts.append(text.strip())
        elif event_type == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                result.usage = usage
            # Codex also reports errors it recovers from, such as a dropped stream it reconnects.
            result.error = result.reason = None
        elif event_type in {"error", "turn.failed"}:
            detail = event.get("message") or event.get("error") or "Codex turn failed"
            result.error = str(detail)
            result.reason = provider_error_reason(event) or provider_error_reason(detail) or result.reason
    return result


def run_codex_turn(
    command: list[str],
    prompt: str,
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout: int,
    on_process: Callable[[subprocess.Popen | None], None] | None = None,
    delegate_active: Callable[[], bool] = lambda: False,
    max_duration: float | None = None,
    wait_for_completion: Callable = wait_for_turn_completion,
    stop: Callable[[subprocess.Popen], None] | None = None,
) -> CodexTurnResult:
    """Run one governed Codex turn with a progress-aware inactivity timeout.

    ``stop`` ends a timed-out or failed turn's process; the default kills it, which leaves a child
    running when the process is a wrapper that does not forward signals.
    """
    stop = stop or (lambda proc: proc.kill())
    process = None
    stdout_lines: list[str] = []
    stdout_done = threading.Event()
    activity_lock = threading.Lock()
    last_activity = time.monotonic()
    input_error = []

    def send_prompt() -> None:
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except OSError as exc:
            input_error.append(exc)

    def record_stdout() -> None:
        nonlocal last_activity
        try:
            for line in process.stdout:
                stdout_lines.append(line)
                with activity_lock:
                    last_activity = time.monotonic()
        finally:
            stdout_done.set()

    def discard_stderr() -> None:
        for _line in process.stderr:
            pass

    def activity_at() -> float:
        with activity_lock:
            return last_activity

    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=dict(env),
            text=True,
        )
        if on_process:
            on_process(process)
        stdout_reader = threading.Thread(target=record_stdout, daemon=True)
        stderr_reader = threading.Thread(target=discard_stderr, daemon=True)
        input_writer = threading.Thread(target=send_prompt, daemon=True)
        stdout_reader.start()
        stderr_reader.start()
        input_writer.start()
        completed = wait_for_completion(
            stdout_done,
            inactivity_timeout=timeout,
            activity_at=activity_at,
            delegate_active=delegate_active,
            max_duration=max_duration if max_duration is not None else 4 * timeout,
        )
        if not completed:
            raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)
        process.wait(timeout=5)
        input_writer.join(timeout=1)
        stdout_reader.join(timeout=1)
        stderr_reader.join(timeout=1)
        if input_error:
            return CodexTurnResult(error="Codex fallback could not start")
    except subprocess.TimeoutExpired:
        if process and process.poll() is None:
            stop(process)
            process.wait()
        return CodexTurnResult(error="Codex fallback timed out")
    except OSError:
        if process and process.poll() is None:
            stop(process)
            process.wait()
        return CodexTurnResult(error="Codex fallback could not start")
    finally:
        if on_process:
            on_process(None)
    result = parse_codex_events(stdout_lines)
    if process.returncode != 0 and not result.error:
        result.error = f"Codex fallback exited with status {process.returncode}"
    return result
