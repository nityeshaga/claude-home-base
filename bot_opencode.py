"""OpenCode backend for the Slack bot — one `opencode run` per turn.

OpenCode (https://opencode.ai) is an open-source coding agent that talks to
any provider. Here it is the door to open-weight models: with
OPENROUTER_API_KEY in the environment it needs no login and no config, and
`opencode models openrouter` lists a few hundred ids. A room whose selected
model contains a slash — opencode's `provider/model` form, e.g.
`openrouter/deepseek/deepseek-v4-flash` — routes here (see `resolve_backend`
in bot.py).

Shape is the grok backend's: no stdin mode, so each Slack message is one
`opencode run --format json -s <session> <text>` process, and the CLI keeps
the conversation on disk between turns. Same consequences — no mid-turn
steering, spawn cost every turn.

Output is opencode's own NDJSON, not the Anthropic wire format: `text` events
carry a complete text part (not deltas), `tool_use` events carry a finished
tool call, `step_finish` with reason "stop" ends the turn. No event names the
model, so bot.py's model notice reports the requested one.

Permissions: `--auto` approves every tool call. In practice a headless run
without it still executed bash on this box (1.18.20), so the flag is not a
real gate for non-supervisors; it is passed for supervisors only and the
gap is noted rather than papered over.

Identity: opencode reads `AGENTS.md` from its cwd. The bot runs it in $HOME,
where `AGENTS.md` points at `CLAUDE.md`. There is no system-prompt flag, so a
per-model prompt from model-config.json is prepended to the message text.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("bot.opencode")

SESSION_DIR = Path.home() / ".claude-home-base" / "opencode-sessions"
SESSION_DIR.mkdir(parents=True, exist_ok=True)
TURN_TIMEOUT = int(os.environ.get("OPENCODE_TIMEOUT", "7200"))
DEFAULT_OPENCODE_MODEL = os.environ.get("OPENCODE_MODEL", "openrouter/deepseek/deepseek-v4-flash")


@dataclass
class OpenCodeSession:
    thread_ts: str
    channel: str
    user_id: str
    oc_session_id: Optional[str] = None
    proc: Optional[subprocess.Popen] = None
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    last_activity: float = field(default_factory=time.time)
    _on_text: Optional[Callable[[str], None]] = field(default=None, repr=False)
    # Observability hook (bot.py → Raindrop): the `part` of each finished tool_use event
    _on_tool: Optional[Callable[[dict], None]] = field(default=None, repr=False)
    turns_sent: int = 0
    # The requested model, for bot.py's model notice (no event reports the served one).
    model: str = ""
    model_notified: str = ""

    def busy(self) -> bool:
        return self.turn_lock.locked()


def _session_file(thread_ts: str) -> Path:
    return SESSION_DIR / f"{thread_ts}.json"


def _save_session_id(thread_ts: str, sid: str) -> None:
    _session_file(thread_ts).write_text(json.dumps({"opencode_session_id": sid}))


def _load_session_id(thread_ts: str) -> Optional[str]:
    p = _session_file(thread_ts)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text()).get("opencode_session_id")
    except Exception:
        return None


def new_session(thread_ts: str, channel: str, user_id: str,
                on_text: Callable[[str], None]) -> OpenCodeSession:
    return OpenCodeSession(
        thread_ts=thread_ts, channel=channel, user_id=user_id,
        oc_session_id=_load_session_id(thread_ts), _on_text=on_text,
    )


def _build_cmd(session: OpenCodeSession, text: str, model: str, auto: bool,
               cwd: str) -> list[str]:
    # --dir is not optional: without it opencode 1.18.20 reused the previous
    # session's project directory even when the child's cwd was set.
    cmd = ["opencode", "run", "--format", "json", "--dir", cwd,
           "-m", model or DEFAULT_OPENCODE_MODEL]
    if auto:
        cmd.append("--auto")
    if session.oc_session_id:
        cmd.extend(["-s", session.oc_session_id])
    cmd.append(text)  # a message starting with "[" is fine, verified on 1.18.20
    return cmd


def send_to_opencode(session: OpenCodeSession, text: str, model: str = "",
                     prompt: str = "", auto: bool = False,
                     cwd: Optional[str] = None) -> None:
    """Run one turn. Blocks until the final step_finish or TURN_TIMEOUT.
    Raises RuntimeError if opencode exits without producing a turn end."""
    cwd = cwd or str(Path.home())
    if prompt:
        text = f"[standing instructions]\n{prompt}\n\n{text}"
    with session.turn_lock:
        session.last_activity = time.time()
        session.turns_sent += 1
        session.model = model or DEFAULT_OPENCODE_MODEL
        cmd = _build_cmd(session, text, model, auto, cwd)
        stderr_tmp = tempfile.NamedTemporaryFile(mode="w+", suffix=".opencode.stderr", delete=False)
        env = {**os.environ,
               "CLAUDE_THREAD_TS": session.thread_ts,
               "CLAUDE_CHANNEL_ID": session.channel}
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr_tmp,
            text=True, cwd=cwd, env=env,
        )
        session.proc = proc
        logger.info(f"Spawned opencode pid={proc.pid} (session={session.oc_session_id or 'new'}, "
                    f"model={session.model}, auto={auto})")

        done = threading.Event()
        state = {"finished": False, "error": None, "sid": None}

        def reader():
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    session.last_activity = time.time()
                    sid = data.get("sessionID")
                    if sid:
                        state["sid"] = sid
                    etype = data.get("type")
                    part = data.get("part") or {}
                    if etype == "text":
                        t = (part.get("text") or "").strip()
                        if t and session._on_text:
                            session._on_text(t)
                    elif etype == "tool_use":
                        if session._on_tool:
                            session._on_tool(part)
                    elif etype == "step_finish":
                        if part.get("reason") == "stop":
                            state["finished"] = True
                    elif etype == "error":
                        state["error"] = json.dumps(data.get("error") or data)[:300]
            except Exception as e:
                logger.error(f"opencode reader error in thread {session.thread_ts}: {e}")
            finally:
                done.set()

        threading.Thread(target=reader, daemon=True).start()

        if not done.wait(timeout=TURN_TIMEOUT):
            logger.error(f"opencode turn timed out after {TURN_TIMEOUT}s in thread {session.thread_ts}")
            proc.kill()
            raise RuntimeError(f"opencode turn timed out after {TURN_TIMEOUT // 60} minutes")
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()

        if state["sid"]:
            session.oc_session_id = state["sid"]
            _save_session_id(session.thread_ts, state["sid"])

        if state["error"] or not state["finished"]:
            err = state["error"]
            if not err:
                try:
                    stderr_tmp.seek(0)
                    tail = stderr_tmp.read().strip().splitlines()
                    err = tail[-1] if tail else f"exit {proc.returncode}, no turn end"
                except Exception:
                    err = f"exit {proc.returncode}"
            raise RuntimeError(f"opencode: {err}")
        session.last_activity = time.time()


def shutdown(session: OpenCodeSession) -> None:
    proc = session.proc
    if proc and proc.poll() is None:
        proc.kill()
