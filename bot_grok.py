"""Grok backend for the Slack bot — one headless `grok -p` process per turn.

The bot normally drives Claude Code's CLI as a long-lived stream-json process
(see `_spawn_claude_process` in bot.py). This module is the alternate backend
for xAI's `grok` CLI. A room whose selected model starts with `grok` routes
here (see `resolve_backend` in bot.py); everything else is untouched.

Why one process per turn rather than one per thread: the grok CLI has no
stream-json *input* mode, so there is no stdin to feed follow-up messages
into. Each Slack message becomes `grok -p <text> --resume <session>`; the CLI
persists the conversation on disk and picks it up next turn. Two consequences:

  * No mid-turn steering. A message that lands while a turn is running waits
    on the turn lock and starts the next turn. (`stop` still isn't wired; a
    stuck turn is killed by TURN_TIMEOUT.)
  * The spawn cost — a few hundred ms plus the resume — is paid every turn.

What is the same: the output. `--output-format streaming-messages-json` is
the Anthropic Messages wire format, byte-compatible with Claude Code's
stream-json, so the reader below is the Claude reader with the stdin half
removed: `system` carries the session id, `assistant` carries text blocks,
`result` ends the turn.

Identity: grok reads `AGENTS.md` from its cwd as project instructions. The
bot runs it in $HOME, where `AGENTS.md` should point at `CLAUDE.md` so a
grok-backed Bill is still Bill. Per-model prompts from model-config.json go
in via `--rules`, which appends to the system prompt.

Requires the `grok` CLI on PATH (https://x.ai) signed in via `grok login`.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("bot.grok")

SESSION_DIR = Path.home() / ".claude-home-base" / "grok-sessions"
SESSION_DIR.mkdir(parents=True, exist_ok=True)
TURN_TIMEOUT = int(os.environ.get("GROK_TIMEOUT", "7200"))  # match CLAUDE_TIMEOUT
# Fallback when a room's model-config entry names no model.
DEFAULT_GROK_MODEL = os.environ.get("GROK_MODEL", "grok-4.6")
# grok rejects unknown effort levels outright (the turn fails), so anything
# outside this set is dropped rather than passed through. Claude's "max" has
# no grok equivalent; it maps to xhigh.
GROK_EFFORTS = {"low", "medium", "high", "xhigh"}
EFFORT_ALIASES = {"max": "xhigh"}


@dataclass
class GrokSession:
    """Per-Slack-thread state. `proc` is the current turn's process, or the
    last one — `busy()` is the liveness check, not `proc.poll()`."""
    thread_ts: str
    channel: str
    user_id: str
    grok_session_id: Optional[str] = None
    proc: Optional[subprocess.Popen] = None
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    last_activity: float = field(default_factory=time.time)
    _on_text: Optional[Callable[[str], None]] = field(default=None, repr=False)
    # Called with message.model from each assistant event — the served model.
    _on_model: Optional[Callable[[str], None]] = field(default=None, repr=False)
    # Observability hooks (bot.py → Raindrop): tool_use block + parent id; tool_result block
    _on_tool_use: Optional[Callable[[dict, Optional[str]], None]] = field(default=None, repr=False)
    _on_tool_result: Optional[Callable[[dict], None]] = field(default=None, repr=False)
    turns_sent: int = 0
    # Model last announced in the Slack thread (bot.py's model notice).
    model_notified: str = ""

    def busy(self) -> bool:
        return self.turn_lock.locked()


def _session_file(thread_ts: str) -> Path:
    return SESSION_DIR / f"{thread_ts}.json"


def _save_session_id(thread_ts: str, sid: str) -> None:
    _session_file(thread_ts).write_text(json.dumps({"grok_session_id": sid}))


def _load_session_id(thread_ts: str) -> Optional[str]:
    p = _session_file(thread_ts)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text()).get("grok_session_id")
    except Exception:
        return None


def new_session(thread_ts: str, channel: str, user_id: str,
                on_text: Callable[[str], None]) -> GrokSession:
    """In-memory handle for a Slack thread. Cheap — no process is started
    until the first turn. Picks up a saved grok session id if the thread has
    talked to grok before."""
    return GrokSession(
        thread_ts=thread_ts, channel=channel, user_id=user_id,
        grok_session_id=_load_session_id(thread_ts), _on_text=on_text,
    )


def _build_cmd(session: GrokSession, text: str, model: str, effort: str,
               rules: str, permission_mode: str) -> tuple[list[str], str]:
    """The argv for one turn, and the session id it will run under."""
    cmd = [
        "grok", "-p", text,
        "--output-format", "streaming-messages-json",
        "--permission-mode", permission_mode,
        "-m", model or DEFAULT_GROK_MODEL,
    ]
    effort = EFFORT_ALIASES.get(effort, effort)
    if effort in GROK_EFFORTS:
        cmd.extend(["--effort", effort])
    elif effort:
        logger.warning(f"grok: dropping unsupported effort {effort!r}")
    if rules:
        cmd.extend(["--rules", rules])
    if session.grok_session_id:
        cmd.extend(["--resume", session.grok_session_id])
        sid = session.grok_session_id
    else:
        sid = str(uuid.uuid4())
        cmd.extend(["--session-id", sid])
    return cmd, sid


def send_to_grok(session: GrokSession, text: str, model: str = "", effort: str = "",
                 rules: str = "", permission_mode: str = "dontAsk",
                 cwd: Optional[str] = None) -> None:
    """Run one turn. Blocks until grok's `result` line or TURN_TIMEOUT.

    Text blocks stream to session._on_text as they arrive, same as the
    Claude path. Raises RuntimeError if grok exits without a result — the
    caller posts the error to the thread."""
    cwd = cwd or str(Path.home())
    with session.turn_lock:
        session.last_activity = time.time()
        session.turns_sent += 1
        cmd, sid = _build_cmd(session, text, model, effort, rules, permission_mode)

        stderr_tmp = tempfile.NamedTemporaryFile(mode="w+", suffix=".grok.stderr", delete=False)
        env = {**os.environ,
               "CLAUDE_THREAD_TS": session.thread_ts,
               "CLAUDE_CHANNEL_ID": session.channel}
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr_tmp,
            text=True, cwd=cwd, env=env,
        )
        session.proc = proc
        logger.info(f"Spawned grok pid={proc.pid} (session={sid}, resume={bool(session.grok_session_id)}, "
                    f"model={model or DEFAULT_GROK_MODEL}, permissions={permission_mode})")

        got_result = threading.Event()
        state = {"result": None, "error": None}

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
                    mtype = data.get("type")
                    if mtype == "system":
                        if data.get("session_id"):
                            session.grok_session_id = data["session_id"]
                    elif mtype == "assistant":
                        if session._on_tool_use:
                            for block in data.get("message", {}).get("content", []) or []:
                                if isinstance(block, dict) and block.get("type") == "tool_use":
                                    session._on_tool_use(block, data.get("parent_tool_use_id"))
                        if data.get("parent_tool_use_id"):
                            continue  # subagent chatter, not a reply
                        served = data.get("message", {}).get("model")
                        if served and session._on_model:
                            session._on_model(served)
                        for block in data.get("message", {}).get("content", []):
                            if isinstance(block, dict) and block.get("type") == "text":
                                t = block.get("text", "").strip()
                                if t and session._on_text:
                                    session._on_text(t)
                    elif mtype == "user":
                        if session._on_tool_result:
                            for block in data.get("message", {}).get("content", []) or []:
                                if isinstance(block, dict) and block.get("type") == "tool_result":
                                    session._on_tool_result(block)
                    elif mtype == "result":
                        if data.get("session_id"):
                            session.grok_session_id = data["session_id"]
                        if data.get("is_error"):
                            state["error"] = data.get("result") or data.get("error") or "unknown error"
                        state["result"] = data
                        got_result.set()
                    elif mtype == "error":
                        state["error"] = data.get("message", str(data))
                        got_result.set()
            except Exception as e:
                logger.error(f"grok reader error in thread {session.thread_ts}: {e}")
            finally:
                got_result.set()

        threading.Thread(target=reader, daemon=True).start()

        if not got_result.wait(timeout=TURN_TIMEOUT):
            logger.error(f"grok turn timed out after {TURN_TIMEOUT}s in thread {session.thread_ts}")
            proc.kill()
            raise RuntimeError(f"grok turn timed out after {TURN_TIMEOUT // 60} minutes")
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()

        # Persist the session id once the CLI has actually written the
        # session — a failed first turn would otherwise leave a dangling id
        # that --resume trips over next time.
        if state["result"] is not None and not state["error"]:
            _save_session_id(session.thread_ts, session.grok_session_id or sid)

        if state["error"] or state["result"] is None:
            err = state["error"]
            if not err:
                try:
                    stderr_tmp.seek(0)
                    err = stderr_tmp.read().strip().splitlines()[-1:] or ["no output"]
                    err = err[0]
                except Exception:
                    err = f"exit {proc.returncode}"
            raise RuntimeError(f"grok: {err}")
        session.last_activity = time.time()


def shutdown(session: GrokSession) -> None:
    proc = session.proc
    if proc and proc.poll() is None:
        proc.kill()
