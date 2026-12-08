#!/usr/bin/env python3
"""
Your AI Employee — Slack bot powered by Claude Code.

HTTP Events API version (production-standard). Uses Flask + Cloudflare Tunnel
instead of Socket Mode. Slack sends stateless HTTP POSTs to your public URL.

Key difference from Socket Mode: Slack requires a 200 response within 3 seconds.
Claude Code calls take minutes, so we respond immediately and process in a
background thread, posting the result when ready.

Also supports proactive messaging and read access via CLI:
    python bot.py --send USER_ID "message"
    python bot.py --channel "#general" "message"
    echo '{"result":"..."}' | python bot.py --send-result USER_ID
    python bot.py --history CHANNEL_ID [--limit 50] [--thread THREAD_TS]
    python bot.py --find-channel SUBSTRING
"""

from __future__ import annotations

import argparse
import atexit
import json
import logging
import logging.handlers
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, request, jsonify
from slack_bolt import App
from slack_bolt.adapter.flask import SlackRequestHandler
from slack_sdk import WebClient

# Load .env before bot_codex: it reads CODEX_HOME / CODEX_MODEL at import time.
load_dotenv()

try:
    import raindrop.analytics as raindrop  # observability; optional, see _raindrop_init
except ImportError:  # pragma: no cover
    raindrop = None

import bot_codex  # alternate backend: rooms with "backend": "codex" route here
import bot_grok   # alternate backend: rooms whose model is grok-* route here
import bot_opencode  # alternate backend: provider/model ids (open-weight via OpenRouter)
import claude_accounts  # which Claude subscription new sessions run on
import home_tab  # the Slack App Home tab

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR = Path(__file__).parent

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bot")

_rotating_handler = logging.handlers.RotatingFileHandler(
    LOG_DIR / "bot.log",
    maxBytes=5 * 1024 * 1024,
    backupCount=3,
    encoding="utf-8",
)
_rotating_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
logger.addHandler(_rotating_handler)

AUDIT_LOG = LOG_DIR / "audit.log"
audit_handler = logging.FileHandler(AUDIT_LOG, encoding="utf-8")
audit_handler.setFormatter(
    logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
audit_logger = logging.getLogger("bot.audit")
audit_logger.addHandler(audit_handler)
audit_logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_SIGNING_SECRET = os.environ["SLACK_SIGNING_SECRET"]
AUTHORIZED_USERS = set(
    u.strip() for u in os.environ.get("AUTHORIZED_USERS", "").split(",") if u.strip()
)
PROJECT_DIR = os.environ.get("PROJECT_DIR", "")
if not PROJECT_DIR:
    logger.error("PROJECT_DIR not set. Add it to .env")
    raise SystemExit(1)

CLAUDE_TIMEOUT = int(os.environ.get("CLAUDE_TIMEOUT", "7200"))  # 2 hour default

# Supervisor users get --dangerously-skip-permissions; everyone else gets --permission-mode dontAsk
SUPERVISOR_USERS = set(
    u.strip() for u in os.environ.get("SUPERVISOR_USERS", "").split(",") if u.strip()
) or AUTHORIZED_USERS  # default: all authorized users are supervisors

# Restricted users get limited tool access (--allowedTools / --disallowedTools).
# Non-supervisors who aren't in RESTRICTED_USERS get plain dontAsk with no tool filtering.
RESTRICTED_USERS = set(
    u.strip() for u in os.environ.get("RESTRICTED_USERS", "").split(",") if u.strip()
)
RESTRICTED_ALLOWED_TOOLS = [
    t.strip() for t in os.environ.get(
        "RESTRICTED_ALLOWED_TOOLS",
        "Read,Edit,Write,Grep,Glob,Bash,WebSearch,WebFetch,Agent"
    ).split(",") if t.strip()
]
RESTRICTED_DISALLOWED_TOOLS = [
    t.strip() for t in os.environ.get("RESTRICTED_DISALLOWED_TOOLS", "").split(",") if t.strip()
]

# Channel filtering — only respond in channels whose names contain one of these substrings.
# Applies to both public and private channels. DMs/MPIMs are unaffected — those are
# governed by AUTHORIZED_USERS. Leave empty to respond in all channels.
ALLOWED_CHANNEL_SUBSTRINGS = tuple(
    p.strip().lower() for p in os.environ.get("ALLOWED_CHANNELS", "").split(",") if p.strip()
)

# Trust battery — optional. Set to a directory containing per-user JSON battery files.
TRUST_BATTERY_DIR = os.environ.get("TRUST_BATTERY_DIR", "")

# Raindrop observability (app.raindrop.ai): one event per Slack turn, whichever
# engine served it. No key → tracking is silently off. The project slug keeps
# the bot's traffic apart from the eval runners' (see bench/raindrop.py there).
RAINDROP_WRITE_KEY = os.environ.get("RAINDROP_WRITE_KEY", "")
RAINDROP_PROJECT_ID = os.environ.get("RAINDROP_PROJECT_ID", "bill-slack")

MAX_SLACK_MSG_LEN = 3900
PORT = int(os.environ.get("PORT", "3000"))

# Per-channel/DM model + effort and per-model prompts live in model-config.json
# next to this script (start from model-config.json.example; the file explorer's
# /models page is a friendly editor). Read fresh on every claude spawn — no bot
# restart needed. No entry for a room → the config's own "default_model"; no
# default_model either → the CLI default from ~/.claude/settings.json.
MODEL_CONFIG_FILE = Path(__file__).resolve().parent / "model-config.json"
DEFAULT_EFFORT = "medium"
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def _load_model_config() -> dict:
    try:
        return json.loads(MODEL_CONFIG_FILE.read_text())
    except FileNotFoundError:
        return {}
    except Exception as e:  # corrupt JSON must not take the bot down
        logger.warning(f"model-config.json unreadable ({e}); using CLI defaults")
        return {}


def _settings_default_model() -> str:
    """The model claude falls back to when --model is absent (~/.claude/settings.json)."""
    try:
        return json.loads((Path.home() / ".claude" / "settings.json").read_text()).get("model", "") or ""
    except Exception:
        return ""


def _resolve_entry(channel_id: str, user_id: str) -> dict:
    """The merged model-config entry for a room: channel entry, with a DM
    per-user entry layered on top (its non-empty keys win)."""
    cfg = _load_model_config()
    entry = dict(cfg.get("channels", {}).get(channel_id, {}))
    if channel_id.startswith("D"):
        entry.update({k: v for k, v in cfg.get("dm_users", {}).get(user_id, {}).items() if v})
    return entry


# Models that route through the Codex backend rather than the Claude CLI. A room
# whose selected model matches routes to bot_codex — so picking one on the
# /models page is all it takes to make a channel Codex-backed. An explicit
# "backend" key in the config entry still wins (see resolve_backend).
_CODEX_MODEL_PREFIXES = ("gpt-", "o1", "o3", "o4", "codex")


def _is_codex_model(model: str) -> bool:
    return bool(model) and model.lower().startswith(_CODEX_MODEL_PREFIXES)


# Same idea for xAI: a grok-* model routes the room through bot_grok.
_GROK_MODEL_PREFIXES = ("grok",)


def _is_grok_model(model: str) -> bool:
    return bool(model) and model.lower().startswith(_GROK_MODEL_PREFIXES)


def _is_opencode_model(model: str) -> bool:
    """opencode addresses models as provider/model (openrouter/deepseek/...);
    no other backend's ids contain a slash."""
    return bool(model) and "/" in model


def _effective_model(cfg: dict, entry: dict) -> str:
    """The model a room actually gets: its own, else the config's default_model,
    else "" — meaning the CLI default from ~/.claude/settings.json."""
    return entry.get("model") or cfg.get("default_model") or ""


def resolve_backend(channel_id: str, user_id: str) -> str:
    """Which engine drives this room — "claude" (default), "codex", or "grok".

    An explicit `"backend"` in the room's model-config entry wins; otherwise the
    engine is inferred from the model in play (a gpt-*/o* model → codex, a
    grok-* model → grok). That way the single model dropdown on the /models
    page switches engines too, with no second control to keep in sync.
    """
    cfg = _load_model_config()
    entry = _resolve_entry(channel_id, user_id)
    explicit = entry.get("backend")
    if explicit:
        return explicit.lower()
    model = _effective_model(cfg, entry)
    if _is_opencode_model(model):
        return "opencode"
    if _is_codex_model(model):
        return "codex"
    if _is_grok_model(model):
        return "grok"
    return "claude"


def _permission_mode_for(user_id: str) -> str:
    """The CLI permission mode a user gets — shared by every backend."""
    return "bypassPermissions" if user_id in SUPERVISOR_USERS else "dontAsk"


def resolve_model_settings(channel_id: str, user_id: str) -> tuple[str, str, str]:
    """(model or "" for CLI default, effort, per-model prompt or "").

    DM per-user override beats the channel entry, which beats the config's own
    default_model; effort falls back to default_effort. The prompt is keyed by the
    model actually in play — including the settings.json default when nothing is
    set anywhere — so a per-model prompt follows the model everywhere.
    """
    cfg = _load_model_config()
    entry = _resolve_entry(channel_id, user_id)
    model = _effective_model(cfg, entry)
    effort = entry.get("effort") or cfg.get("default_effort") or DEFAULT_EFFORT
    if effort not in _EFFORTS:
        logger.warning(f"bad effort {effort!r} for {channel_id}; using {DEFAULT_EFFORT}")
        effort = DEFAULT_EFFORT
    prompt = (cfg.get("model_prompts", {}).get(model or _settings_default_model()) or "").strip()
    return model, effort, prompt


def resolve_prompt_cadence(channel_id: str, user_id: str) -> tuple[int, str]:
    """(every-N-messages, per-model prompt) for re-injecting the prompt mid-session.

    The prompt always goes in the system prompt at spawn; a cadence of N > 0 also
    appends it to every Nth message the human sends, so a standing instruction
    survives a long thread instead of decaying. 0 (the default) = spawn only.
    """
    cfg = _load_model_config()
    entry = _resolve_entry(channel_id, user_id)
    model = _effective_model(cfg, entry) or _settings_default_model()
    prompt = (cfg.get("model_prompts", {}).get(model) or "").strip()
    try:
        every = int(cfg.get("model_prompt_cadence", {}).get(model) or 0)
    except (TypeError, ValueError):
        every = 0
    return max(every, 0), prompt

VOTES_FILE = Path(__file__).parent / "votes.json"

# The Slack user ID of this bot — set via BOT_USER_ID env var.
# Used to identify the bot's own messages in thread history and to prevent
# duplicate handling of @mentions. Find it in your Slack app settings or
# by calling auth.test.
BOT_USER_ID = os.environ.get("BOT_USER_ID", "")
# The name people use to address this bot in chat — the SKIP relevance filter
# tells the model to answer only when this name (or a tag) appears.
BOT_NAME = os.environ.get("BOT_NAME", "Bill")

# Display name for the bot (used in thread context formatting)
BOT_DISPLAY_NAME = os.environ.get("BOT_DISPLAY_NAME", "Your AI Employee")

# Event deduplication — a redelivered Slack event must not start a second turn
_seen_events: dict[str, float] = {}
_seen_events_lock = threading.Lock()
DEDUP_TTL = 300  # 5 minutes


def _is_duplicate_event(event_id: str) -> bool:
    """Check if we've already processed this event. Thread-safe with TTL cleanup."""
    with _seen_events_lock:
        now = time.time()
        expired = [k for k, v in _seen_events.items() if now - v > DEDUP_TTL]
        for k in expired:
            del _seen_events[k]
        if event_id in _seen_events:
            return True
        _seen_events[event_id] = now
        return False

# ---------------------------------------------------------------------------
# Slack app (with signing secret for request verification)
# ---------------------------------------------------------------------------

app = App(
    token=SLACK_BOT_TOKEN,
    signing_secret=SLACK_SIGNING_SECRET,
)
slack_client = WebClient(token=SLACK_BOT_TOKEN)

# Cache for Slack user display names (user_id → display name)
_user_name_cache: dict[str, str] = {}

# Cache for Slack channel names (channel_id → channel name)
_channel_name_cache: dict[str, str] = {}


def _get_channel_name(channel_id: str) -> str:
    """Look up a Slack channel's name, with caching."""
    if channel_id in _channel_name_cache:
        return _channel_name_cache[channel_id]
    try:
        info = slack_client.conversations_info(channel=channel_id)
        name = info["channel"].get("name", channel_id)
        _channel_name_cache[channel_id] = name
    except Exception:
        name = channel_id
        _channel_name_cache[channel_id] = name
    return name


_channel_private_cache: dict[str, bool] = {}


def _is_channel_private(channel_id: str) -> bool:
    """Check whether a Slack channel is private, with caching.

    Modern Slack reports `channel_type: "channel"` in events for both public
    and private channels — the only reliable signal is the `is_private` flag
    on the channel object.
    """
    if channel_id in _channel_private_cache:
        return _channel_private_cache[channel_id]
    try:
        info = slack_client.conversations_info(channel=channel_id)
        priv = bool(info["channel"].get("is_private", False))
    except Exception:
        priv = False
    _channel_private_cache[channel_id] = priv
    return priv


def _channel_allowed(channel_id: str, channel_type: str) -> bool:
    """True if the bot should respond in this channel.

    - DMs (im) and group DMs (mpim): always pass; gated by AUTHORIZED_USERS elsewhere.
    - Private channels: always pass — Slack only delivers events for channels
      the bot is a member of, so receiving an event implies it has been explicitly
      invited. Membership = consent to participate. Note: modern private
      channels report `channel_type: "channel"` (not "group"), so we check
      `is_private` via the channel object.
    - Public channels: must contain at least one of ALLOWED_CHANNEL_SUBSTRINGS
      in the name (case-insensitive). Empty list = all pass.
    - model-config.json overrides (read fresh, no restart needed): a channel
      entry with "blocked": true is never answered, public or private; a
      top-level "public_channels": false silences every public channel.
    """
    if channel_type in ("im", "mpim", "group"):
        return True
    cfg = _load_model_config()
    if cfg.get("channels", {}).get(channel_id, {}).get("blocked"):
        return False  # explicit per-channel block in model-config.json
    if _is_channel_private(channel_id):
        return True
    if cfg.get("public_channels", True) is False:
        return False  # model-config.json: "public_channels": false → no public rooms at all
    if not ALLOWED_CHANNEL_SUBSTRINGS:
        return True
    name = _get_channel_name(channel_id).lower()
    return any(sub in name for sub in ALLOWED_CHANNEL_SUBSTRINGS)


def _get_user_name(user_id: str) -> str:
    """Look up a Slack user's display name, with caching."""
    if user_id in _user_name_cache:
        return _user_name_cache[user_id]
    try:
        info = slack_client.users_info(user=user_id)
        profile = info["user"].get("profile", {})
        name = (
            profile.get("display_name")
            or profile.get("real_name")
            or info["user"].get("real_name")
            or user_id
        )
        _user_name_cache[user_id] = name
    except Exception:
        name = user_id
        _user_name_cache[user_id] = name
    return name



def _fetch_thread_context(channel: str, thread_ts: str, current_msg_ts: str) -> str | None:
    """Fetch all prior messages in a thread and format them as context for Claude.

    Returns a formatted string of the conversation history, or None if there's
    nothing useful (e.g., the thread has only the current message).
    Excludes the current message (it's already in the prompt) and bot messages
    that are Claude's own responses (to avoid echoing back our own output).
    """
    try:
        result = slack_client.conversations_replies(
            channel=channel, ts=thread_ts, limit=50,
        )
        messages = result.get("messages", [])
    except Exception as e:
        logger.warning(f"Failed to fetch thread history: {e}")
        return None

    if len(messages) <= 1:
        return None

    lines = []
    for msg in messages:
        msg_ts = msg.get("ts", "")
        # Skip the current inbound message — it's already the prompt
        if msg_ts == current_msg_ts:
            continue

        msg_user = msg.get("user", "")
        msg_text = msg.get("text", "").strip()
        if not msg_text:
            continue

        if msg_user == BOT_USER_ID:
            lines.append(f"[You ({BOT_DISPLAY_NAME})]:\n{msg_text}")
        else:
            name = _get_user_name(msg_user)
            lines.append(f"[{name}]({msg_user}):\n{msg_text}")

    if not lines:
        return None

    return "\n\n".join(lines)


# ---------------------------------------------------------------------------
# Session store: thread_ts → Claude session_id (file-backed)
# ---------------------------------------------------------------------------

SESSION_FILE = LOG_DIR / ".sessions.json"
MAX_SESSIONS = 200
_session_file_lock = threading.Lock()


def _load_sessions() -> dict:
    try:
        return json.loads(SESSION_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_session(thread_ts: str, session_id: str) -> None:
    with _session_file_lock:
        sessions = _load_sessions()
        sessions[thread_ts] = session_id
        if len(sessions) > MAX_SESSIONS:
            for key in sorted(sessions.keys())[:-MAX_SESSIONS]:
                del sessions[key]
        SESSION_FILE.write_text(json.dumps(sessions))


def _get_session(thread_ts: str) -> str | None:
    return _load_sessions().get(thread_ts)


# ---------------------------------------------------------------------------
# Cross-thread forward map: when Claude DMs someone in a side thread to ask a
# question, register a forward so that any reply in that side thread routes
# back into the original conversation thread instead of starting a new one.
# Single-shot — the entry is removed once the first reply has been forwarded.
# ---------------------------------------------------------------------------

FORWARDS_FILE = LOG_DIR / ".forwards.json"
FORWARDS_MAX_AGE_SECONDS = 14 * 24 * 3600
_forwards_lock = threading.Lock()


def _load_forwards() -> dict:
    try:
        return json.loads(FORWARDS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_forwards(fwds: dict) -> None:
    FORWARDS_FILE.write_text(json.dumps(fwds))


def _add_forward(
    from_thread: str,
    to_thread: str,
    to_channel: str,
    session_id: str | None,
    user_id: str,
) -> None:
    with _forwards_lock:
        fwds = _load_forwards()
        fwds[from_thread] = {
            "thread": to_thread,
            "channel": to_channel,
            "session_id": session_id,
            "user_id": user_id,
            "registered_at": time.time(),
        }
        _write_forwards(fwds)


def _get_forward(from_thread: str) -> dict | None:
    return _load_forwards().get(from_thread)


def _remove_forward(from_thread: str) -> None:
    with _forwards_lock:
        fwds = _load_forwards()
        if fwds.pop(from_thread, None) is not None:
            _write_forwards(fwds)


def _gc_forwards() -> None:
    cutoff = time.time() - FORWARDS_MAX_AGE_SECONDS
    with _forwards_lock:
        fwds = _load_forwards()
        stale = [k for k, v in fwds.items() if v.get("registered_at", 0) < cutoff]
        if not stale:
            return
        for k in stale:
            del fwds[k]
        _write_forwards(fwds)
        logger.info(f"Garbage-collected {len(stale)} stale forward entries")


# ---------------------------------------------------------------------------
# Live session management: long-lived Claude processes with stream-json I/O
#
# Instead of spawning a new `claude -p` subprocess for every message (which
# causes race conditions when multiple messages arrive for the same thread),
# we keep Claude processes alive and pipe messages to their stdin as JSON.
# The CLI queues them automatically, matching terminal behavior.
# ---------------------------------------------------------------------------

IDLE_TIMEOUT = 10800  # 3 hours — kill process if no messages
MAX_LIVE_SESSIONS = 5  # max concurrent Claude processes (memory guard)


@dataclass
class LiveSession:
    """A long-lived Claude CLI process attached to a Slack thread."""
    proc: subprocess.Popen
    session_id: str | None = None
    stdin_lock: threading.Lock = field(default_factory=threading.Lock)
    last_activity: float = field(default_factory=time.time)
    channel: str = ""
    thread_ts: str = ""
    user_id: str = ""
    # Serializes the full send→wait cycle so only one message at a time
    # is being actively processed. Other messages queue in our Python code.
    turn_lock: threading.Lock = field(default_factory=threading.Lock)
    # Callback for posting text blocks to Slack
    _on_text: callable = field(default=None, repr=False)
    # Event that signals when a turn (result) is complete
    _turn_done: threading.Event = field(default_factory=threading.Event)
    # Eyes reactions from mid-turn steering messages, removed by the reader
    # loop when the absorbing turn's result arrives. CPython list append/pop
    # are atomic, so no extra lock for this traffic.
    pending_reactions: list = field(default_factory=list)
    # Highest 100k context threshold already announced in the thread
    ctx_notified_level: int = 0
    # Model last announced in the thread (from message.model on assistant
    # events — the served model, not the --model flag). "" = not yet announced.
    model_notified: str = ""
    # Messages sent into this process, for the per-model prompt cadence. Resets
    # when the thread's process is respawned after an idle-out.
    turns_sent: int = 0
    # Set when the human typed `stop` during the current turn. A stopped turn
    # ends with no text on purpose, so it gets no "no reply" notice.
    stopped: bool = False
    # Subscription this process authenticates as ("" = the machine's /login).
    account: str = ""


# thread_ts → LiveSession
_live_sessions: dict[str, LiveSession] = {}
_live_sessions_lock = threading.Lock()

# thread_ts → count of inbound messages seen in multi-person spaces (public
# channels + group DMs). Used to re-inject the relevance reminder every
# REMINDER_EVERY messages, since Claude drifts back to over-responding once a
# thread gets long. Guarded by _live_sessions_lock. Not GC'd — grows slowly.
_thread_msg_counts: dict[str, int] = {}
REMINDER_EVERY = 10

# Usage-limit notices: when the account is out of usage, the Claude CLI itself
# synthesizes an assistant message like "You've hit your limit · resets 4pm
# (UTC)" — the model never runs, so the SKIP relevance filter can't suppress
# it. We intercept that text before it reaches Slack, announce the outage
# once, and stop forwarding inbound messages until the reset time. Limits are
# account-wide, so the pause is a single global, not per-thread. With several
# subscriptions configured (claude_accounts.py) the ask is first rerun on one
# that still has room; the pause applies only when none does.
# Anchored to the start of the block so replies that merely quote the phrase
# aren't treated as limit hits.
LIMIT_RE = re.compile(r"^\s*You've (?:hit|reached) your (?:[\w-]+ )*limit\b", re.I)
LIMIT_RESET_RE = re.compile(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)
LIMIT_PAUSE_FALLBACK = 1800  # seconds, if the reset time can't be parsed
_limit_pause_lock = threading.Lock()
_limit_pause = {"until": 0.0, "announced": False}


def _parse_limit_reset(text: str) -> float:
    """Parse 'resets 4pm (UTC)' into an epoch timestamp (next occurrence)."""
    m = LIMIT_RESET_RE.search(text)
    if not m:
        return time.time() + LIMIT_PAUSE_FALLBACK
    hour = int(m.group(1)) % 12
    if m.group(3).lower() == "pm":
        hour += 12
    minute = int(m.group(2) or 0)
    now = datetime.now(timezone.utc)
    reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    # Small buffer so we don't resume a minute before the limit actually lifts
    return reset.timestamp() + 120


def _limit_paused() -> bool:
    """True while the usage-limit pause is active. Self-resets on expiry."""
    with _limit_pause_lock:
        if _limit_pause["until"] and time.time() >= _limit_pause["until"]:
            _limit_pause["until"] = 0.0
            _limit_pause["announced"] = False
        return _limit_pause["until"] > 0.0


def _enter_limit_pause(text: str) -> float | None:
    """Record a usage-limit notice. Returns the pause-end epoch if this call
    is the one that should announce the outage in Slack, else None."""
    with _limit_pause_lock:
        _limit_pause["until"] = max(_limit_pause["until"], _parse_limit_reset(text))
        if _limit_pause["announced"]:
            return None
        _limit_pause["announced"] = True
        return _limit_pause["until"]


def _get_trust_battery_context() -> str:
    """Read trust battery JSON files and format a context summary for Claude.

    Returns an empty string if trust batteries are not configured or no files exist.
    """
    if not TRUST_BATTERY_DIR:
        return ""
    battery_dir = Path(TRUST_BATTERY_DIR)
    if not battery_dir.exists():
        return ""
    tiers = [
        (0, 25, "Propose and Wait"),
        (25, 50, "Routine Execution"),
        (50, 75, "Judgment Calls"),
        (75, 100, "Full Autonomy"),
    ]
    lines = ["## Trust Battery — Current State"]
    for fpath in sorted(battery_dir.glob("*.json")):
        try:
            data = json.loads(fpath.read_text())
            name = data.get("team_member", fpath.stem)
            charge = data.get("current_charge", 0)
            last_updated = data.get("last_updated", "unknown")
            last_delta = 0.0
            if data.get("history"):
                last_delta = data["history"][-1].get("delta", 0.0)
            tier = next((t for lo, hi, t in tiers if lo <= charge < hi), "Full Autonomy")
            sign = "+" if last_delta >= 0 else ""
            lines.append(f"- {name}: {charge:.1f}% ({tier}) | Last: {sign}{last_delta:.1f} on {last_updated}")
        except Exception:
            continue
    if len(lines) == 1:
        return ""
    lines.append("")
    lines.append("Your autonomy level is determined by the battery charge for the")
    lines.append("team member you're interacting with:")
    lines.append("  0-25%  = Propose and Wait")
    lines.append("  25-50% = Routine Execution")
    lines.append("  50-75% = Judgment Calls")
    lines.append("  75-100% = Full Autonomy")
    return "\n".join(lines)


def _spawn_claude_process(
    session_id: str | None = None,
    user_id: str = "",
    thread_ts: str = "",
    channel: str = "",
    fork: bool = False,
    oauth_token: str = "",
) -> subprocess.Popen:
    """Spawn a long-lived Claude CLI process with stream-json I/O.

    fork=True (with session_id) starts a copy of that session under a new ID
    (--fork-session), leaving the original untouched. Used when the session
    to continue is shared, e.g. a scheduled job's session behind several
    notepad items.

    oauth_token: a `claude setup-token` token picked by claude_accounts. Empty
    means the machine's /login account.

    Injects CLAUDE_THREAD_TS / CLAUDE_CHANNEL_ID / CLAUDE_SESSION_ID env vars
    so the spawned Claude can read its own routing context (mainly for the
    cross-thread DM pattern — passing `--forward-to $CLAUDE_THREAD_TS`).
    """
    battery_context = _get_trust_battery_context()
    model, effort, model_prompt = resolve_model_settings(channel, user_id)
    entry = _resolve_entry(channel, user_id)
    cmd = [
        "claude",
        "-p", battery_context,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--effort", effort,
    ]
    if model:
        cmd.extend(["--model", model])
    if model_prompt:
        cmd.extend(["--append-system-prompt", model_prompt])
    if user_id in SUPERVISOR_USERS:
        cmd.extend(["--permission-mode", "bypassPermissions"])
    elif user_id in RESTRICTED_USERS:
        cmd.extend(["--permission-mode", "dontAsk"])
        if RESTRICTED_ALLOWED_TOOLS:
            cmd.extend(["--allowedTools", " ".join(RESTRICTED_ALLOWED_TOOLS)])
        if RESTRICTED_DISALLOWED_TOOLS:
            cmd.extend(["--disallowedTools", " ".join(RESTRICTED_DISALLOWED_TOOLS)])
    else:
        cmd.extend(["--permission-mode", "dontAsk"])
    if session_id:
        cmd.extend(["--resume", session_id])
        if fork:
            cmd.append("--fork-session")
    # Per-room MCP servers ("mcp_config": path to an mcpServers JSON file). Passed
    # via --mcp-config, it shadows a same-named server from user/project scope
    # and leaves the rest alone — e.g. one person's DM gets their own login to a
    # shared tool. A file still holding a REPLACE_WITH_ placeholder is skipped.
    mcp_config = os.path.expanduser(entry.get("mcp_config") or "")
    if mcp_config:
        try:
            if "REPLACE_WITH_" in Path(mcp_config).read_text():
                logger.info(f"mcp_config for {channel} has placeholder creds; skipping")
            else:
                cmd.extend(["--mcp-config", mcp_config])
        except OSError:
            logger.warning(f"mcp_config {mcp_config!r} for {channel} unreadable; skipping")
    # Per-room working directory ("cwd" in model-config.json). The cwd decides
    # which CLAUDE.md tree loads, so a project channel can start inside its repo.
    cwd = os.path.expanduser(entry.get("cwd") or "") or PROJECT_DIR
    if not os.path.isdir(cwd):
        logger.warning(f"model-config cwd {cwd!r} for {channel} is not a directory; using {PROJECT_DIR}")
        cwd = PROJECT_DIR

    stderr_tmp = tempfile.NamedTemporaryFile(
        mode="w+", suffix=".stderr", delete=False
    )

    proc_env = {**os.environ}
    if thread_ts:
        proc_env["CLAUDE_THREAD_TS"] = thread_ts
    if channel:
        proc_env["CLAUDE_CHANNEL_ID"] = channel
    # Always set, so a value inherited from the bot's own environment never
    # leaks in. A fork runs under a new ID; leave it empty so the CLI's own
    # CLAUDE_CODE_SESSION_ID (the fork's) is what proactive posts register.
    proc_env["CLAUDE_SESSION_ID"] = "" if fork else (session_id or "")
    # Set before the per-room env below, so a room can still override it.
    if oauth_token:
        proc_env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    # Per-room env from model-config.json ("env": {VAR: value, VAR: null}).
    # null unsets the variable — some models need an export, others an unset.
    for k, v in (entry.get("env") or {}).items():
        if v is None:
            proc_env.pop(k, None)
        else:
            proc_env[k] = str(v)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=stderr_tmp,
        text=True,
        cwd=cwd,
        env=proc_env,
    )
    perm_mode = "bypassPermissions" if user_id in SUPERVISOR_USERS else "dontAsk"
    logger.info(f"Spawned Claude process pid={proc.pid} (resume={session_id or 'none'}"
                f"{', fork' if fork and session_id else ''}, user={user_id}, permissions={perm_mode})")
    return proc


# Announce context utilization in the thread every N tokens (bot-side only —
# the notice never enters Claude's context)
CTX_NOTIFY_STEP = 100_000
CTX_WINDOW = 1_000_000


def _post_context_notice(session, ctx: int, window: int = CTX_WINDOW) -> None:
    """Post a small grey context-block notice about context utilization."""
    try:
        note = f"context window: ~{ctx / 1000:.0f}k of {window // 1000}k tokens ({ctx / window:.0%})"
        slack_client.chat_postMessage(
            channel=session.channel, thread_ts=session.thread_ts,
            text=note,
            blocks=[{"type": "context", "elements": [
                {"type": "mrkdwn", "text": f":brain: _{note}_"}]}],
        )
    except Exception as e:
        logger.warning(f"Failed to post context notice: {e}")


def _post_skill_notice(session: LiveSession, skill: str, args_str: str) -> None:
    """Post a small grey context-block notice that a skill was invoked."""
    try:
        note = f"skill: {skill}" + (f" · {args_str}" if args_str else "")
        slack_client.chat_postMessage(
            channel=session.channel, thread_ts=session.thread_ts,
            text=note,
            blocks=[{"type": "context", "elements": [
                {"type": "mrkdwn", "text": f":toolbox: _{note}_"}]}],
        )
    except Exception as e:
        logger.warning(f"Failed to post skill notice: {e}")


def _post_model_notice(session: LiveSession, model: str, prev: str) -> None:
    """Post a small grey context-block notice naming the serving model.

    `model` comes from message.model on the assistant event — the API's report
    of which model actually produced the response, so it stays truthful under
    silent fallbacks (e.g. opus-5 → opus-4-8). Posted once per session and
    again only if the served model ever changes.
    """
    try:
        note = f"model: {model}" if not prev else f"model changed: {prev} → {model}"
        slack_client.chat_postMessage(
            channel=session.channel, thread_ts=session.thread_ts,
            text=note,
            blocks=[{"type": "context", "elements": [
                {"type": "mrkdwn", "text": f":robot_face: _{note}_"}]}],
        )
    except Exception as e:
        logger.warning(f"Failed to post model notice: {e}")


def _announce_model(session, model: str) -> None:
    """Backend-agnostic form of _track_model: post the model notice once per
    session and again if the model changes. `session` is any backend session
    with channel, thread_ts and model_notified."""
    if model and model != session.model_notified:
        _post_model_notice(session, model, session.model_notified)
        session.model_notified = model


def _track_model(session: LiveSession, data: dict) -> None:
    """Announce the served model on the first main-loop assistant event of a
    session, and re-announce if it changes mid-thread (fallback routing).
    Subagent events are skipped — they may run a different model than the
    thread itself."""
    if data.get("parent_tool_use_id"):
        return
    model = data.get("message", {}).get("model") or ""
    if model and model != session.model_notified:
        _post_model_notice(session, model, session.model_notified)
        session.model_notified = model


def _track_context(session: LiveSession, data: dict) -> None:
    """Watch usage on assistant events; announce each new 100k threshold.

    Context shrinks when the CLI compacts the conversation — re-arm the
    thresholds then, so utilization gets re-announced on the way back up.
    """
    # Subagent (Task) events stream through the same stdout with the
    # subagent's own, much smaller context — counting them re-arms the
    # threshold and re-fires the alert every turn. Main-loop events only.
    if data.get("parent_tool_use_id"):
        return
    usage = data.get("message", {}).get("usage") or {}
    ctx = (usage.get("input_tokens", 0)
           + usage.get("cache_read_input_tokens", 0)
           + usage.get("cache_creation_input_tokens", 0))
    if not ctx:
        return
    level = ctx // CTX_NOTIFY_STEP
    if level > session.ctx_notified_level:
        session.ctx_notified_level = level
        _post_context_notice(session, ctx)
    elif level < session.ctx_notified_level:
        session.ctx_notified_level = level


def _track_codex_context(session: "bot_codex.CodexSession", ctx: int, window: int) -> None:
    """Codex twin of _track_context: the app-server reports the thread's
    context size after every request; announce each new 100k threshold and
    re-arm when Codex compacts the thread."""
    level = ctx // CTX_NOTIFY_STEP
    if level > session.ctx_notified_level:
        session.ctx_notified_level = level
        _post_context_notice(session, ctx, window)
    elif level < session.ctx_notified_level:
        session.ctx_notified_level = level


def _reader_loop(session: LiveSession) -> None:
    """Read stdout from a live Claude process and post responses to Slack.

    Runs in a dedicated thread for each live session.
    """
    try:
        for line in session.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue

            # Any output means the session is working — keep the idle reaper
            # away even when no new message has arrived for a long time
            # (e.g. a quiet multi-hour background workflow).
            session.last_activity = time.time()

            msg_type = data.get("type")

            if msg_type == "system":
                sid = data.get("session_id")
                if sid:
                    session.session_id = sid

            elif msg_type == "assistant":
                _track_model(session, data)
                _track_context(session, data)
                content = data.get("message", {}).get("content", [])
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        _rd_tool_use(session.thread_ts, block, data.get("parent_tool_use_id"))
                # Subagent (Agent/Task) events stream through the same stdout
                # with parent_tool_use_id set — their text is internal chatter,
                # not a reply to the human. Only main-loop text reaches Slack.
                if data.get("parent_tool_use_id"):
                    continue
                for block in content:
                    # Skill visibility: announce main-loop skill invocations in a
                    # grey context block (bot-side only, never enters Claude's
                    # context).
                    if (isinstance(block, dict) and block.get("type") == "tool_use"
                            and block.get("name") == "Skill"):
                        inp = block.get("input") or {}
                        args_str = str(inp.get("args") or "")[:120]
                        _post_skill_notice(session, inp.get("skill", "?"), args_str)
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "").strip()
                        if text and session._on_text:
                            session._on_text(text)

            elif msg_type == "user":
                # Tool results stream back as user events; close the tool span.
                for block in data.get("message", {}).get("content", []) or []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        _rd_tool_result(session.thread_ts, block)

            elif msg_type == "result":
                sid = data.get("session_id")
                if sid:
                    session.session_id = sid
                    _save_session(session.thread_ts, sid)
                # Clear eyes reactions from steering messages this turn absorbed
                while session.pending_reactions:
                    ch, ts = session.pending_reactions.pop(0)
                    try:
                        slack_client.reactions_remove(channel=ch, name="eyes", timestamp=ts)
                    except Exception:
                        pass
                session._turn_done.set()

    except Exception as e:
        logger.error(f"Reader loop error for thread {session.thread_ts}: {e}")
    finally:
        # Process ended — unblock any thread waiting on a response
        session._turn_done.set()
        logger.info(f"Reader loop ended for thread {session.thread_ts} (pid={session.proc.pid})")
        with _live_sessions_lock:
            # Only drop our own entry: an account switch may already have put
            # the thread's replacement process in this slot.
            if _live_sessions.get(session.thread_ts) is session:
                _live_sessions.pop(session.thread_ts)


def _pick_account(force: bool = False) -> dict | None:
    """The subscription new processes should use; None = the machine's /login."""
    try:
        return claude_accounts.pick(force=force)
    except Exception as e:
        logger.error(f"Account pick failed, using machine login: {e}")
        return None


def _get_or_create_live_session(thread_ts: str, channel: str, user_id: str = "",
                                fork_from: str | None = None,
                                force_switch: bool = False) -> LiveSession:
    """Get an existing live session or create a new one for a thread.

    fork_from: if the thread has no live process and no saved session, start
    it as a fork of this session ID. The reader loop saves the fork's new ID
    for the thread on the first result, so later turns resume the fork.

    A live process keeps the account it started on, so work in flight is never
    cut off. It is restarted on the picked account (--resume, same session)
    only between turns, and only once its own account is refusing requests or
    the caller is retrying an ask that just hit a limit (force_switch). With no
    accounts configured the pick is None and nothing here changes.
    """
    account = _pick_account()
    with _live_sessions_lock:
        session = _live_sessions.get(thread_ts)
        if session and session.proc.poll() is None:
            switch = (
                account and session.account != account["email"]
                and not session.turn_lock.locked()
                # No account = machine login, which expires: move off it.
                and (force_switch or not session.account
                     or claude_accounts.is_blocked(session.account))
            )
            if not switch:
                session.last_activity = time.time()
                return session
            logger.info(f"Moving thread {thread_ts} from {session.account or 'machine login'} "
                        f"to {account['email']} (pid={session.proc.pid})")
            _live_sessions.pop(thread_ts)
            # The result event normally saves this; make sure the replacement
            # resumes the same conversation even if none has arrived yet.
            if session.session_id:
                _save_session(thread_ts, session.session_id)
            try:
                session.proc.stdin.close()
                session.proc.wait(timeout=10)
            except Exception:
                session.proc.kill()

        # Evict oldest idle session if at capacity
        if len(_live_sessions) >= MAX_LIVE_SESSIONS:
            oldest_ts = min(_live_sessions, key=lambda k: _live_sessions[k].last_activity)
            oldest = _live_sessions.pop(oldest_ts)
            logger.info(f"Evicting idle session for thread {oldest_ts} (pid={oldest.proc.pid})")
            try:
                oldest.proc.stdin.close()
                oldest.proc.wait(timeout=10)
            except Exception:
                oldest.proc.kill()

        saved_session_id = _get_session(thread_ts)
        fork = bool(fork_from) and not saved_session_id
        proc = _spawn_claude_process(
            session_id=fork_from if fork else saved_session_id,
            user_id=user_id,
            thread_ts=thread_ts,
            channel=channel,
            fork=fork,
            oauth_token=account["token"] if account else "",
        )
        if account:
            logger.info(f"Thread {thread_ts} pid={proc.pid} on account {account['email']}")
        session = LiveSession(
            proc=proc,
            # A fork's ID is unknown until its init event; never record the
            # original here, or an early idle-out would save it for the thread.
            session_id=saved_session_id,
            channel=channel,
            thread_ts=thread_ts,
            user_id=user_id,
            account=account["email"] if account else "",
        )
        _live_sessions[thread_ts] = session

        threading.Thread(target=_reader_loop, args=(session,), daemon=True).start()
        return session


# Parallel registry for Codex-backed sessions (rooms with "backend": "codex").
# Kept separate from _live_sessions so the Claude path is untouched; both are
# consulted symmetrically when deciding whether a thread already has a session.
_codex_sessions: dict[str, "bot_codex.CodexSession"] = {}
_codex_sessions_lock = threading.Lock()


def _get_or_create_codex_session(thread_ts: str, channel: str, user_id: str,
                                 on_text, on_status=None) -> "bot_codex.CodexSession":
    """Get an existing Codex session for this Slack thread or spawn a fresh one.

    Mirrors _get_or_create_live_session but routes through bot_codex. The room's
    Codex model and effort come from model-config.json (resolve_model_settings),
    reread here on every message."""
    with _codex_sessions_lock:
        existing = _codex_sessions.get(thread_ts)
        if existing and existing.proc.poll() is None:
            existing.last_activity = time.time()
            existing._on_text = on_text
            existing._on_status = on_status
            existing._on_usage = lambda c, w, _s=existing: _track_codex_context(_s, c, w)
            # Reread effort so a /models change lands on the next message.
            _m, effort, _p = resolve_model_settings(channel, user_id)
            existing.effort = bot_codex._map_effort(effort)
            return existing

        model, effort, _prompt = resolve_model_settings(channel, user_id)
        session = bot_codex.spawn_codex_session(
            thread_ts=thread_ts, channel=channel, user_id=user_id,
            on_text=on_text, on_status=on_status,
            model=model or None, effort=effort,
        )
        session._on_usage = lambda c, w, _s=session: _track_codex_context(_s, c, w)
        _codex_sessions[thread_ts] = session
    # Same grey notice the Claude path posts on its first assistant event —
    # named from the model the app-server reported, not the one we asked for.
    _post_model_notice(session, session.served_model or model or "codex", "")
    return session


# Registry for grok-backed threads. A GrokSession holds no long-lived process
# (grok runs one `grok -p` per turn), so an entry is just the saved session id
# plus the turn lock that serializes messages within a thread.
_grok_sessions: dict[str, "bot_grok.GrokSession"] = {}
_grok_sessions_lock = threading.Lock()


def _get_or_create_grok_session(thread_ts: str, channel: str, user_id: str,
                                on_text) -> "bot_grok.GrokSession":
    with _grok_sessions_lock:
        existing = _grok_sessions.get(thread_ts)
        if existing:
            existing.last_activity = time.time()
            existing._on_text = on_text
            return existing
        session = bot_grok.new_session(thread_ts, channel, user_id, on_text)
        _grok_sessions[thread_ts] = session
        return session


# Registry for opencode-backed threads — same shape as the grok one.
_opencode_sessions: dict[str, "bot_opencode.OpenCodeSession"] = {}
_opencode_sessions_lock = threading.Lock()


def _get_or_create_opencode_session(thread_ts: str, channel: str, user_id: str,
                                    on_text) -> "bot_opencode.OpenCodeSession":
    with _opencode_sessions_lock:
        existing = _opencode_sessions.get(thread_ts)
        if existing:
            existing.last_activity = time.time()
            existing._on_text = on_text
            return existing
        session = bot_opencode.new_session(thread_ts, channel, user_id, on_text)
        _opencode_sessions[thread_ts] = session
        return session


def _send_to_claude(session: LiveSession, text: str) -> None:
    """Send a user message to a live Claude process via stdin."""
    session.turns_sent += 1
    every, model_prompt = resolve_prompt_cadence(session.channel, session.user_id)
    if model_prompt and every and session.turns_sent % every == 0:
        text += f"\n\n[reminder]\n{model_prompt}"
        logger.info(f"Re-injected model prompt at message {session.turns_sent} "
                    f"in thread {session.thread_ts}")
    msg = json.dumps({
        "type": "user",
        "session_id": "",
        "message": {"role": "user", "content": text},
        "parent_tool_use_id": None,
    })
    with session.stdin_lock:
        session.proc.stdin.write(msg + "\n")
        session.proc.stdin.flush()
    session.last_activity = time.time()


def _cleanup_idle_sessions() -> None:
    """Periodically kill Claude processes that have been idle too long."""
    while True:
        time.sleep(300)
        now = time.time()
        to_remove = []
        with _live_sessions_lock:
            for ts, session in list(_live_sessions.items()):
                if now - session.last_activity > IDLE_TIMEOUT:
                    to_remove.append((ts, session))

        for ts, session in to_remove:
            logger.info(f"Cleaning up idle session for thread {ts} (pid={session.proc.pid})")
            try:
                session.proc.stdin.close()
                session.proc.wait(timeout=15)
            except Exception:
                session.proc.kill()
            if session.session_id:
                _save_session(ts, session.session_id)
            with _live_sessions_lock:
                _live_sessions.pop(ts, None)

        # Codex processes idle out the same way; their thread id was saved to
        # disk at thread/start, so the next message resumes it.
        codex_remove = []
        with _codex_sessions_lock:
            for ts, session in list(_codex_sessions.items()):
                if now - session.last_activity > IDLE_TIMEOUT and not session.turn_lock.locked():
                    codex_remove.append((ts, session))
        for ts, session in codex_remove:
            logger.info(f"Cleaning up idle Codex session for thread {ts} (pid={session.proc.pid})")
            bot_codex.shutdown(session)
            with _codex_sessions_lock:
                if _codex_sessions.get(ts) is session:
                    _codex_sessions.pop(ts, None)
        # grok handles hold no process; drop idle ones so the registry
        # doesn't grow forever. The session id survives on disk.
        with _grok_sessions_lock:
            for ts, gs in list(_grok_sessions.items()):
                if not gs.busy() and now - gs.last_activity > IDLE_TIMEOUT:
                    _grok_sessions.pop(ts, None)
        with _opencode_sessions_lock:
            for ts, ocs in list(_opencode_sessions.items()):
                if not ocs.busy() and now - ocs.last_activity > IDLE_TIMEOUT:
                    _opencode_sessions.pop(ts, None)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def is_authorized(user_id: str) -> bool:
    return not AUTHORIZED_USERS or user_id in AUTHORIZED_USERS


def log_unauthorized(event: dict) -> None:
    user = event.get("user", "unknown")
    channel = event.get("channel", "unknown")
    text = event.get("text", "")[:100]
    audit_logger.warning(
        f'UNAUTHORIZED | USER:{user} | CHANNEL:{channel} | MSG:"{text}"'
    )


def audit_interaction(
    event: dict, response_text: str, duration: float, session_id: str | None
) -> None:
    user = event.get("user", "unknown")
    channel = event.get("channel", "unknown")
    text = event.get("text", "")[:200]
    audit_logger.info(
        f"USER:{user} | CHANNEL:{channel} | SESSION:{session_id or 'new'} "
        f"| DURATION:{duration:.1f}s | MSG_LEN:{len(text)} | RESP_LEN:{len(response_text)} "
        f'| MSG:"{text}"'
    )


# ---------------------------------------------------------------------------
# Claude CLI (uses long-lived processes with stream-json I/O — see above)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Raindrop observability — one interaction per Slack turn
#
# begin() when the fully assembled prompt goes to the engine, finish() where
# audit_interaction already runs. Steering messages ride along as input
# attachments on the running turn; a 👍/👎 on one of the bot's replies becomes a
# signal on the turn that produced it. Every call is best-effort and swallowed on
# failure: Raindrop observes the bot, it never changes what the bot does.
# ---------------------------------------------------------------------------

_raindrop_ready = False
_rd_lock = threading.Lock()
# thread_ts → the Interaction currently running in that thread
_rd_turns: dict[str, object] = {}
# reply message ts → raindrop event_id, so a reaction can find its turn (bounded)
_rd_replies: dict[str, str] = {}
RD_REPLIES_MAX = 2000
RD_REACTIONS = {
    "+1": ("thumbs_up", "POSITIVE"), "thumbsup": ("thumbs_up", "POSITIVE"),
    "-1": ("thumbs_down", "NEGATIVE"), "thumbsdown": ("thumbs_down", "NEGATIVE"),
}


def _raindrop_init() -> None:
    """Server mode only; the one-shot CLI modes (--send etc.) never track."""
    global _raindrop_ready
    if raindrop is None:
        logger.warning("Raindrop: raindrop-ai not installed — tracking off")
        return
    if not RAINDROP_WRITE_KEY:
        logger.warning("Raindrop: RAINDROP_WRITE_KEY not set — tracking off")
        return
    try:
        raindrop.init(RAINDROP_WRITE_KEY, project_id=RAINDROP_PROJECT_ID,
                      tracing_enabled=True, bypass_otel_for_tools=True)
        atexit.register(raindrop.shutdown)
        _raindrop_ready = True
        logger.info(f"Raindrop: tracking to project '{RAINDROP_PROJECT_ID}'")
    except Exception as e:
        logger.warning(f"Raindrop: init failed — tracking off: {e}")


def _rd_begin(user_id: str, text: str, thread_ts: str, channel: str,
              engine: str, model: str):
    """Open the turn's interaction. `text` is the exact prompt handed to the engine."""
    if not _raindrop_ready:
        return None
    try:
        raindrop.identify(user_id, {"name": _get_user_name(user_id)})
        it = raindrop.begin(
            user_id=user_id, event="slack_turn", input=text, convo_id=thread_ts,
            model=model or None,
            properties={"engine": engine, "channel": channel,
                        "channel_name": _get_channel_name(channel), "thread_ts": thread_ts},
        )
        with _rd_lock:
            _rd_turns[thread_ts] = it
        return it
    except Exception as e:
        logger.warning(f"Raindrop: begin failed: {e}")
        return None


def _rd_steer(thread_ts: str, text: str) -> None:
    """A message injected into a running turn is more input for that turn."""
    with _rd_lock:
        it = _rd_turns.get(thread_ts)
    if it is None:
        return
    try:
        it.add_attachments([{"type": "text", "name": "steering message",
                             "value": text, "role": "input"}])
    except Exception as e:
        logger.warning(f"Raindrop: steer attach failed: {e}")


# (thread_ts, tool_use_id) → (name, input, started_at, parent_tool_use_id) for
# tool calls whose result has not streamed back yet.
_rd_pending_tools: dict[tuple, tuple] = {}


def _rd_tool(thread_ts: str, name: str, tool_input, tool_output, started_at: float,
             error: str | None = None, **props) -> None:
    """One tool span on the running turn. Output lists (Claude content blocks)
    are flattened to text; anything else is passed through for the SDK to
    serialize. Never raises."""
    with _rd_lock:
        it = _rd_turns.get(thread_ts)
    if it is None:
        return
    if isinstance(tool_output, list):
        parts = [b.get("text") for b in tool_output
                 if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        tool_output = "\n".join(parts) if parts else json.dumps(tool_output)[:20000]
    if isinstance(tool_output, str) and len(tool_output) > 20000:
        tool_output = tool_output[:20000] + "\n[... truncated ...]"
    try:
        it.track_tool(name=name, input=tool_input, output=tool_output,
                      start_time=started_at, duration_ms=(time.time() - started_at) * 1000,
                      error=error, properties=props or None)
    except Exception as e:
        logger.warning(f"Raindrop: track_tool failed: {e}")


def _rd_tool_use(thread_ts: str, block: dict, parent_tool_use_id: str | None) -> None:
    """Claude/Grok stream-json: an assistant tool_use block starts a tool call."""
    if not _raindrop_ready or not block.get("id"):
        return
    with _rd_lock:
        _rd_pending_tools[(thread_ts, block["id"])] = (
            block.get("name") or "tool", block.get("input"), time.time(), parent_tool_use_id)


def _rd_tool_result(thread_ts: str, block: dict) -> None:
    """Claude/Grok stream-json: a user tool_result block closes the matching call."""
    if not _raindrop_ready:
        return
    with _rd_lock:
        call = _rd_pending_tools.pop((thread_ts, block.get("tool_use_id")), None)
    if call is None:
        return
    name, tool_input, t0, parent = call
    props = {"parent_tool_use_id": parent, "subagent": True} if parent else {}
    _rd_tool(thread_ts, name, tool_input, block.get("content"), t0,
             error="tool_result is_error" if block.get("is_error") else None, **props)


def _rd_tool_opencode(thread_ts: str, part: dict) -> None:
    """OpenCode `tool_use` event: a finished call with input, output and timing."""
    st = part.get("state") or {}
    tm = part.get("time") or st.get("time") or {}
    start = (tm.get("start") or time.time() * 1000) / 1000
    _rd_tool(thread_ts, part.get("tool") or "tool", st.get("input"), st.get("output"), start,
             error=str(st.get("error"))[:500] if st.get("status") == "error" else None)


def _rd_tool_codex(thread_ts: str, item: dict) -> None:
    """Codex app-server `item/completed` for a non-message item (commandExecution,
    fileChange, mcpToolCall, ...). The protocol doesn't give timing, so the span
    is zero-length at completion time."""
    itype = item.get("type") or item.get("itemType") or "tool"
    if itype in ("agentMessage", "reasoning", "userMessage"):
        return
    tool_input = item.get("command") or item.get("arguments") or item.get("changes") or item.get("query")
    tool_output = item.get("aggregatedOutput") or item.get("output") or item.get("result")
    status = str(item.get("status") or "")
    err = None
    if status.lower() in ("failed", "error", "declined") or (item.get("exitCode") not in (None, 0)):
        err = f"status={status} exit={item.get('exitCode')}"
    _rd_tool(thread_ts, itype, tool_input, tool_output, time.time(), error=err)


def _rd_finish(it, output: str, status: str, duration: float,
               model: str = "", session_id: str | None = None) -> None:
    if it is None:
        return
    try:
        it.set_properties({"status": status, "duration_s": round(duration, 1),
                           "session_id": session_id or ""})
        if model:
            it.set_model(model)
        it.finish(output=output or None)
    except Exception as e:
        logger.warning(f"Raindrop: finish failed: {e}")
    finally:
        with _rd_lock:
            for k, v in list(_rd_turns.items()):
                if v is it:
                    _rd_turns.pop(k, None)
                    for pk in [p for p in _rd_pending_tools if p[0] == k]:
                        _rd_pending_tools.pop(pk, None)


def _rd_remember_reply(reply_ts: str, thread_ts: str | None) -> None:
    """post_response calls this per chunk so a later reaction can find the turn."""
    if not _raindrop_ready or not thread_ts:
        return
    with _rd_lock:
        it = _rd_turns.get(thread_ts)
        if it is None:
            return
        if len(_rd_replies) >= RD_REPLIES_MAX:
            _rd_replies.pop(next(iter(_rd_replies)))
        _rd_replies[reply_ts] = it.id


def _rd_reaction(event: dict) -> None:
    """reaction_added on one of the bot's replies → feedback signal on its turn.
    Only thumbs count; other emoji are conversation, not feedback."""
    if not _raindrop_ready:
        return
    mapped = RD_REACTIONS.get(event.get("reaction", ""))
    if not mapped:
        return
    item = event.get("item") or {}
    with _rd_lock:
        event_id = _rd_replies.get(item.get("ts", ""))
    if not event_id:
        return
    name, sentiment = mapped
    try:
        raindrop.track_signal(event_id=event_id, name=name, sentiment=sentiment,
                              properties={"user": event.get("user", "")})
        logger.info(f"Raindrop: {name} signal on event {event_id}")
    except Exception as e:
        logger.warning(f"Raindrop: signal failed: {e}")


# ---------------------------------------------------------------------------
# Markdown → Slack mrkdwn
# ---------------------------------------------------------------------------


def md_to_slack(text: str) -> str:
    """Convert GitHub-flavored markdown to Slack mrkdwn."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"~~(.+?)~~", r"~\1~", text)
    text = re.sub(r"```\w*\n", "```\n", text)
    text = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=re.MULTILINE)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<\2|\1>", text)
    return text


def chunk_message(text: str) -> list:
    """Split a message into Slack-safe chunks."""
    if len(text) <= MAX_SLACK_MSG_LEN:
        return [text]

    chunks = []
    while text:
        if len(text) <= MAX_SLACK_MSG_LEN:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, MAX_SLACK_MSG_LEN)
        if split_at == -1:
            split_at = text.rfind(" ", 0, MAX_SLACK_MSG_LEN)
        if split_at == -1:
            split_at = MAX_SLACK_MSG_LEN
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


# A GFM table separator row, e.g. "|---|:---:|" — the signal that a chunk
# contains a markdown table and should go out as a native markdown block.
_MD_TABLE_SEP = re.compile(
    r"^ {0,3}\|?[ \t]*:?-{2,}:?[ \t]*(\|[ \t]*:?-{2,}:?[ \t]*)+\|?[ \t]*$",
    re.MULTILINE,
)


def post_response(channel: str, message: str, thread_ts: str | None = None) -> str | None:
    """Post a markdown response to Slack, chunked.

    Chunks containing a markdown table are sent as a native `markdown` block
    (Slack renders GFM tables, task lists, headers natively); everything else
    goes as plain mrkdwn text via md_to_slack. Returns the effective thread_ts
    (the first message's ts when not already in a thread).
    """
    parent_ts = thread_ts
    for chunk in chunk_message(message):
        fallback = md_to_slack(chunk)
        result = None
        if _MD_TABLE_SEP.search(chunk):
            try:
                result = slack_client.chat_postMessage(
                    channel=channel, thread_ts=parent_ts, text=fallback,
                    blocks=[{"type": "markdown", "text": chunk}],
                    unfurl_links=False, unfurl_media=False,
                )
            except Exception as e:
                logger.warning(f"markdown block post failed, using plain text: {e}")
        if result is None:
            result = slack_client.chat_postMessage(
                channel=channel, thread_ts=parent_ts, text=fallback,
                unfurl_links=False, unfurl_media=False,
            )
        _rd_remember_reply(result["ts"], thread_ts)
        if parent_ts is None:
            parent_ts = result["ts"]
    return parent_ts


# ---------------------------------------------------------------------------
# Voting (Block Kit interactive buttons)
# ---------------------------------------------------------------------------

_votes_lock = threading.Lock()


def _load_votes() -> dict:
    if VOTES_FILE.exists():
        try:
            return json.loads(VOTES_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_votes(votes: dict) -> None:
    VOTES_FILE.write_text(json.dumps(votes, indent=2))


def _vote_key(channel: str, ts: str) -> str:
    return f"{channel}:{ts}"


def _build_vote_blocks(text: str, vote_key: str, votes: dict | None = None) -> list[dict]:
    """Build Block Kit blocks: message text + voting buttons with current tallies."""
    entry = (votes or {}).get(vote_key, {})
    strong_users = entry.get("strong", [])
    pass_users = entry.get("pass", [])

    strong_names = [_get_user_name(u) for u in strong_users]
    pass_names = [_get_user_name(u) for u in pass_users]

    strong_label = f":+1: strong ({len(strong_users)})" if strong_users else ":+1: strong"
    pass_label = f":-1: pass ({len(pass_users)})" if pass_users else ":-1: pass"

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {
            "type": "actions",
            "block_id": f"votes_{vote_key}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": strong_label, "emoji": True},
                    "action_id": "vote_strong",
                    "value": vote_key,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": pass_label, "emoji": True},
                    "action_id": "vote_pass",
                    "value": vote_key,
                },
            ],
        },
    ]

    if strong_names or pass_names:
        parts = []
        if strong_names:
            parts.append(f":+1: {', '.join(strong_names)}")
        if pass_names:
            parts.append(f":-1: {', '.join(pass_names)}")
        blocks.append({
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "  ·  ".join(parts)}],
        })

    return blocks


def _handle_vote(action_id: str, vote_key: str, user_id: str) -> None:
    """Record a vote and update the Slack message."""
    vote_type = "strong" if action_id == "vote_strong" else "pass"
    other_type = "pass" if vote_type == "strong" else "strong"

    with _votes_lock:
        votes = _load_votes()
        entry = votes.setdefault(vote_key, {"strong": [], "pass": [], "text": "", "channel": ""})

        if user_id in entry.get(vote_type, []):
            entry[vote_type].remove(user_id)
        else:
            if user_id in entry.get(other_type, []):
                entry[other_type].remove(user_id)
            entry.setdefault(vote_type, []).append(user_id)

        _save_votes(votes)

    channel, ts = vote_key.split(":", 1)
    text = entry.get("text", "")
    blocks = _build_vote_blocks(text, vote_key, votes)

    try:
        slack_client.chat_update(
            channel=channel,
            ts=ts,
            blocks=blocks,
            text=text,
        )
    except Exception as e:
        logger.error(f"Failed to update vote message: {e}")


def post_with_votes(channel: str, text: str, thread_ts: str | None = None) -> str | None:
    """Post a message with voting buttons. Returns the message ts."""
    slack_text = md_to_slack(text)
    placeholder_key = "pending"
    blocks = _build_vote_blocks(slack_text, placeholder_key)

    result = slack_client.chat_postMessage(
        channel=channel,
        blocks=blocks,
        text=slack_text,
        thread_ts=thread_ts,
    )
    ts = result["ts"]

    vote_key = _vote_key(channel, ts)
    blocks = _build_vote_blocks(slack_text, vote_key)
    slack_client.chat_update(channel=channel, ts=ts, blocks=blocks, text=slack_text)

    with _votes_lock:
        votes = _load_votes()
        votes[vote_key] = {"strong": [], "pass": [], "text": slack_text, "channel": channel}
        _save_votes(votes)

    return ts


# ---------------------------------------------------------------------------
# File handling
# ---------------------------------------------------------------------------


def download_slack_files(event: dict) -> list[Path]:
    """Download Slack file attachments to temp files for Claude to read."""
    files = event.get("files", [])
    if not files:
        return []

    downloaded = []
    for f in files:
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            continue

        name = f.get("name", "attachment")
        suffix = Path(name).suffix or ".bin"

        try:
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}
            )
            with urllib.request.urlopen(req) as resp:
                tmp = tempfile.NamedTemporaryFile(
                    suffix=suffix, prefix="slack-", delete=False
                )
                tmp.write(resp.read())
                tmp.close()
                downloaded.append(Path(tmp.name))
                logger.info(f"Downloaded Slack file: {name} -> {tmp.name}")
        except Exception as e:
            logger.error(f"Failed to download Slack file {name}: {e}")

    return downloaded


# File upload trigger: only paths prefixed with "attach:" are uploaded.
# Matches "attach:/path/to/file" or "attach:~/path/to/file" (with optional
# whitespace after the colon). This prevents accidental uploads when file
# paths are mentioned in normal conversation.
_ATTACH_PATTERN = re.compile(
    r'attach:\s*(~/[^\s`\'"<>|*?,]+\.\w+|/(?:Users|tmp|var|home)/[^\s`\'"<>|*?,]+\.\w+)',
    re.MULTILINE,
)


def _auto_upload_files(text: str, channel: str, thread_ts: str | None = None) -> None:
    """Scan text for attach:/path markers and upload matching files to Slack."""
    seen: set[str] = set()
    for match in _ATTACH_PATTERN.findall(text):
        fp_str = match.rstrip('.,;:!?)]`"\'')
        # Expand tilde to home directory
        if fp_str.startswith('~'):
            fp_str = str(Path.home() / fp_str[2:])
        if fp_str in seen:
            continue
        seen.add(fp_str)
        fp = Path(fp_str)
        if fp.exists() and fp.is_file():
            upload_file_to_slack(str(fp), channel, thread_ts=thread_ts)
            logger.info(f"Auto-uploaded file from response: {fp}")


def upload_file_to_slack(
    file_path: str,
    channel: str,
    thread_ts: str | None = None,
    title: str | None = None,
    message: str | None = None,
) -> None:
    """
    Upload a file from the local machine to Slack.

    Uses Slack's v2 upload flow:
    1. Get a presigned upload URL
    2. POST the file to it
    3. Complete the upload (share to channel/thread)

    Claude can call this to share screenshots, CSVs, reports, etc.
    """
    path = Path(file_path)
    if not path.exists():
        logger.error(f"File not found: {file_path}")
        return

    filename = title or path.name
    file_size = path.stat().st_size

    try:
        # Step 1: Get upload URL
        url_response = slack_client.files_getUploadURLExternal(
            filename=filename,
            length=file_size,
        )
        upload_url = url_response["upload_url"]
        file_id = url_response["file_id"]

        # Step 2: Upload the file
        with open(path, "rb") as f:
            import urllib.request as urlreq
            req = urlreq.Request(
                upload_url,
                data=f.read(),
                method="POST",
                headers={"Content-Type": "application/octet-stream"},
            )
            urlreq.urlopen(req)

        # Step 3: Complete the upload (share to channel)
        slack_client.files_completeUploadExternal(
            files=[{"id": file_id, "title": filename}],
            channel_id=channel,
            thread_ts=thread_ts,
            initial_comment=message or "",
        )

        logger.info(f"Uploaded file to Slack: {filename} ({file_size} bytes) -> {channel}")
    except Exception as e:
        logger.error(f"Failed to upload file {file_path}: {e}")
        # Fall back: post the file path so the user knows what happened
        slack_client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=f"Tried to upload `{filename}` but failed: {e}",
        )


# ---------------------------------------------------------------------------
# Proactive messaging (CLI mode)
# ---------------------------------------------------------------------------


def send_dm(
    user_id: str,
    message: str,
    session_id: str | None = None,
    thread_ts: str | None = None,
    forward_to: str | None = None,
) -> str | None:
    """Send a proactive DM. Returns thread_ts.

    If `forward_to` is set, registers a cross-thread forward: any reply in
    this new DM thread will be routed into the live session for `forward_to`
    instead of starting a new conversation here. Requires the running bot
    server to have a live session for `forward_to`.
    """
    response = slack_client.conversations_open(users=[user_id])
    channel_id = response["channel"]["id"]

    effective_thread_ts = post_response(channel_id, message, thread_ts=thread_ts)

    # Auto-upload any file paths mentioned in the message
    _auto_upload_files(message, channel_id, thread_ts=effective_thread_ts)

    if session_id and effective_thread_ts:
        _save_session(effective_thread_ts, session_id)

    if forward_to and effective_thread_ts:
        _register_forward_via_server(effective_thread_ts, forward_to)

    audit_logger.info(
        f"PROACTIVE_DM | USER:{user_id} | CHANNEL:{channel_id} "
        f"| THREAD:{effective_thread_ts} | SESSION:{session_id or 'none'} "
        f"| FORWARD_TO:{forward_to or 'none'} | MSG_LEN:{len(message)}"
    )
    return effective_thread_ts


def _register_forward_via_server(from_thread: str, to_thread: str) -> None:
    """Call the running bot server to register a forward.

    The server has the in-memory live-session map and can resolve channel,
    session_id, and user_id for the target thread. This CLI invocation can't.
    """
    url = f"http://127.0.0.1:{PORT}/internal/forward"
    payload = json.dumps({"from_thread": from_thread, "to_thread": to_thread}).encode()
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status != 200:
                body = resp.read().decode(errors="replace")
                logger.error(f"Forward registration failed: {resp.status} {body}")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        logger.error(f"Forward registration failed: {e.code} {body}")
        raise
    except Exception as e:
        logger.error(f"Forward registration error: {e}")
        raise


def send_to_channel(
    channel: str,
    message: str,
    session_id: str | None = None,
    thread_ts: str | None = None,
) -> str | None:
    """Post a message to a channel (optionally in a thread). Returns thread_ts."""
    effective_thread_ts = post_response(channel, message, thread_ts=thread_ts)

    # Auto-upload any file paths mentioned in the message
    _auto_upload_files(message, channel, thread_ts=effective_thread_ts)

    if session_id and effective_thread_ts:
        _save_session(effective_thread_ts, session_id)

    audit_logger.info(
        f"PROACTIVE_CHANNEL | CHANNEL:{channel} "
        f"| THREAD:{effective_thread_ts} | SESSION:{session_id or 'none'} "
        f"| MSG_LEN:{len(message)}"
    )
    return effective_thread_ts


def send_blocks_to_channel(
    channel: str,
    blocks: list,
    text: str = "",
    session_id: str | None = None,
    thread_ts: str | None = None,
) -> str | None:
    """Post raw Block Kit blocks to a channel (optionally in a thread).

    Registers the thread against session_id (like send_to_channel), so replies
    to the posted message resume that session. Returns the posted message ts.
    """
    kwargs: dict = {"channel": channel, "blocks": blocks,
                    "text": text or "(rich message)",
                    "unfurl_links": False, "unfurl_media": False}
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    resp = slack_client.chat_postMessage(**kwargs)
    # Replies key off the thread ROOT: the existing thread if given, else the
    # new message itself.
    effective_thread_ts = thread_ts or resp.get("ts")

    if session_id and effective_thread_ts:
        _save_session(effective_thread_ts, session_id)

    audit_logger.info(
        f"PROACTIVE_BLOCKS | CHANNEL:{channel} "
        f"| THREAD:{effective_thread_ts} | SESSION:{session_id or 'none'} "
        f"| BLOCKS:{len(blocks)}"
    )
    return resp.get("ts")


# ---------------------------------------------------------------------------
# Read access (CLI mode) — read messages from any channel the bot has scope for
# ---------------------------------------------------------------------------


def fetch_channel_history(
    channel: str,
    limit: int = 50,
    thread_ts: str | None = None,
) -> str:
    """Return formatted message history for a channel, or a single thread.

    Works for any channel type the bot's token has scope for. Private channels
    require the bot to be a member. Public channels do not — `channels:history`
    scope is sufficient. If she gets `not_in_channel`, she can self-join via
    `slack_client.conversations_join(channel=...)` for public channels.
    """
    if thread_ts:
        result = slack_client.conversations_replies(
            channel=channel, ts=thread_ts, limit=limit,
        )
    else:
        result = slack_client.conversations_history(channel=channel, limit=limit)
    msgs = result.get("messages", [])
    if not msgs:
        return "(no messages)"
    if not thread_ts:
        msgs = list(reversed(msgs))  # history returns newest-first; flip to chronological
    lines = []
    for m in msgs:
        ts = m.get("ts", "")
        u = m.get("user", "") or m.get("bot_id", "")
        name = _get_user_name(m["user"]) if m.get("user") else (m.get("username") or m.get("bot_id") or "(system)")
        text = (m.get("text") or "").strip()
        lines.append(f"[{ts}] {name} ({u}): {text}")
    return "\n".join(lines)


def find_channel(query: str, limit: int = 25) -> str:
    """List public + private channels whose name contains `query` (case-insensitive)."""
    q = query.lower()
    out = []
    cursor = None
    while True:
        resp = slack_client.conversations_list(
            types="public_channel,private_channel",
            limit=200,
            cursor=cursor,
            exclude_archived=True,
        )
        for c in resp.get("channels", []):
            name = c.get("name", "")
            if q in name.lower():
                kind = "private" if c.get("is_private") else "public"
                member = " [member]" if c.get("is_member") else ""
                out.append(f"{c['id']}\t#{name}\t{kind}{member}")
                if len(out) >= limit:
                    return "\n".join(out)
        cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break
    return "\n".join(out) if out else f"(no channels matching '{query}')"


# ---------------------------------------------------------------------------
# Async message processing (handles Slack's 3-second deadline)
#
# Slack requires HTTP 200 within 3 seconds. Claude takes minutes.
# So we respond immediately and process in a background thread.
# ---------------------------------------------------------------------------


def process_message_async(event: dict) -> None:
    """Process a message in a background thread.

    Uses long-lived Claude processes with stream-json I/O. If a process is
    already running for this thread, the message is piped to its stdin and
    queued automatically by the CLI. Otherwise a new process is spawned
    (resuming any prior session for the thread).
    """
    # Deduplicate Slack redeliveries using client_msg_id or event ts
    dedup_key = event.get("client_msg_id") or event.get("ts", "")
    if dedup_key and not event.get("_account_retry") and _is_duplicate_event(dedup_key):
        logger.info(f"Dropping duplicate event: {dedup_key}")
        return

    user_id = event.get("user", "")
    text = event.get("text", "").strip()
    channel = event.get("channel", "")
    thread_ts = event.get("thread_ts") or event.get("ts")

    # Replace user mentions with readable names
    text = re.sub(
        r"<@([A-Z0-9]+)>",
        lambda m: f"@{_get_user_name(m.group(1))}",
        text,
    ).strip()

    # Download attachments
    attached_files = download_slack_files(event)

    if not text and not attached_files:
        return

    if attached_files:
        paths = ", ".join(str(fp) for fp in attached_files)
        label = "Files attached" if len(attached_files) > 1 else "File attached"
        text = f"{label}: {paths}" + (f"\n\n{text}" if text else "")

    # Prepend sender attribution so Claude knows who sent this message
    sender_name = _get_user_name(user_id)
    msg_ts = event.get("ts")

    # Cross-thread forwarding: if a reply landed in a thread that's been
    # registered as a forward (e.g., a DM Claude opened mid-task to ask
    # someone a question), rewrite the routing so the reply is delivered
    # into the original conversation with attribution. The eyes reaction
    # below still goes on the original message in its original channel.
    reaction_channel = channel
    reaction_msg_ts = msg_ts
    # A forward is single-shot, so a rerun on another account (below) carries
    # the one its first pass consumed.
    forward = event.get("_forward") or _get_forward(thread_ts)
    if forward:
        original_thread = thread_ts
        text = (
            f"[{sender_name} ({user_id}) replied in DM thread {original_thread}]:\n"
            f"{text}"
        )
        thread_ts = forward["thread"]
        channel = forward["channel"]
        if forward.get("user_id"):
            user_id = forward["user_id"]
        _remove_forward(original_thread)
        logger.info(
            f"Forwarded reply from {sender_name} in {original_thread} -> {thread_ts}"
        )

    # For channel messages (not DMs), let Claude decide if it should respond
    is_channel = event.get("channel_type") not in ("im", "mpim")
    # Backend-aware: a Codex-backed thread has its saved thread id / live
    # process in the codex registries, not the Claude ones. Consult both so
    # in-thread follow-ups on Codex rooms aren't treated as cold contact.
    has_existing_session = (
        _get_session(thread_ts) is not None
        or bot_codex._load_thread_id(thread_ts) is not None
        or bot_grok._load_session_id(thread_ts) is not None
        or bot_opencode._load_session_id(thread_ts) is not None
    )

    # Check if there's already a live process for this thread
    has_live_process = (
        (thread_ts in _live_sessions and _live_sessions[thread_ts].proc.poll() is None)
        or (thread_ts in _codex_sessions and _codex_sessions[thread_ts].proc.poll() is None)
        or (thread_ts in _grok_sessions and _grok_sessions[thread_ts].busy())
        or (thread_ts in _opencode_sessions and _opencode_sessions[thread_ts].busy())
    )

    # If this is a thread reply and we have no saved session AND no live process,
    # fetch the full thread history so Claude has context on what was said before.
    is_thread_reply = thread_ts != msg_ts
    thread_context = None
    if not has_existing_session and not has_live_process and is_thread_reply:
        thread_context = _fetch_thread_context(channel, thread_ts, msg_ts)

    channel_type = event.get("channel_type", "")
    if not _channel_allowed(channel, channel_type):
        logger.info(f"Ignoring message in non-allowed channel {channel} ({_get_channel_name(channel)})")
        return

    # Inject the SKIP relevance filter for every message except 1:1 DMs.
    # 1:1 DM = always respond; any multi-person space (group DM, private or
    # public channel) = only respond when directly addressed.
    is_dm = channel_type == "im"

    # In public channels, private channels, and group DMs, count inbound messages
    # per thread so we can re-inject a shorter relevance reminder every
    # REMINDER_EVERY messages — Claude forgets the "only respond when addressed"
    # rule once a thread is long.
    is_reminder_space = channel_type in ("channel", "group", "mpim")
    show_reminder = False
    if is_reminder_space:
        with _live_sessions_lock:
            _thread_msg_counts[thread_ts] = _thread_msg_counts.get(thread_ts, 0) + 1
            count = _thread_msg_counts[thread_ts]
        # Only inside an ongoing thread — cold contact already gets the full filter.
        if (has_existing_session or has_live_process) and count % REMINDER_EVERY == 0:
            show_reminder = True

    prefix = ""
    if not is_dm and not has_existing_session and not has_live_process:
        channel_name = _get_channel_name(channel)
        prefix = (
            f"A new message in #{channel_name}. "
            f"Only respond if you're directly addressed by your name '{BOT_NAME}' or tagged "
            "or if you're already part of the conversation thread. "
            "Respond with exactly \"SKIP\" in ALL other cases. "
            "Don't say 'Skipping this as it's not relevant' or 'Nothing for me to do here' "
            "or anything like it. Just be precise and say exactly \"SKIP\" — "
            "because that will result in the harness not showing your msg "
            "at all in Slack, which is the correct behaviour.\n\n"
        )
    elif show_reminder:
        channel_name = _get_channel_name(channel)
        prefix = (
            f"[Reminder: #{channel_name} is a shared, multi-person space.] "
            f"Only respond if you're directly addressed by name '{BOT_NAME}', tagged, or "
            "actively part of this exchange. In all other cases respond with exactly "
            "\"SKIP\" and nothing else — that suppresses the message in Slack.\n\n"
        )

    if thread_context:
        text = prefix + f"{thread_context}\n\n[{sender_name}]({user_id}):\n{text}"
    else:
        text = prefix + f"[{sender_name}]({user_id}):\n{text}"

    # Add eyes reaction as thinking indicator
    try:
        slack_client.reactions_add(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
    except Exception:
        pass

    # Get or create a live Claude process for this thread
    all_texts = []
    first_text_sent = False
    skip_detected = False
    limit_hit = False
    limit_text = ""

    def on_text(text_block: str):
        """Called for each text block Claude produces — post it to Slack immediately."""
        nonlocal first_text_sent, skip_detected, limit_hit, limit_text

        # Usage-limit notices are synthesized by the CLI, not the model.
        # Suppress them. What happens next is decided once the turn has ended:
        # a rerun on another account if one has room, else the pause.
        if LIMIT_RE.search(text_block):
            limit_hit = True
            limit_text = text_block
            logger.warning(f"Usage limit hit in thread {thread_ts}: {text_block!r}")
            return

        # Check for SKIP on the very first text block (channel relevance filter)
        if not first_text_sent and text_block.strip() == "SKIP":
            skip_detected = True
            return

        all_texts.append(text_block)

        # Auto-upload any file paths mentioned
        _auto_upload_files(text_block, channel, thread_ts=thread_ts)

        # Post to Slack
        post_response(channel, text_block, thread_ts=thread_ts)
        first_text_sent = True

    def pause_for_limit():
        """No other account has room: pass the CLI's own limit notice through
        verbatim. The bot never pauses or drops messages on our side; the CLI's
        wording is the source of truth for when usage comes back."""
        try:
            post_response(channel, limit_text, thread_ts=thread_ts)
        except Exception as e:
            logger.error(f"Failed to post limit notice in {thread_ts}: {e}")

    start = time.time()

    # Raindrop: one interaction per turn. Non-Claude engines begin here; the
    # Claude path begins inside its turn lock so a steering message (which
    # joins a running turn) never opens a turn of its own.
    engine = resolve_backend(channel, user_id)
    model_cfg, _, _ = resolve_model_settings(channel, user_id)
    rd_state: dict = {"it": None, "session": None}

    def _rd_done(status: str) -> None:
        s = rd_state.get("session")
        served = (getattr(s, "model_notified", "") if s else "") or model_cfg
        sid = None
        if s:
            sid = (getattr(s, "session_id", None) or getattr(s, "codex_thread_id", None)
                   or getattr(s, "grok_session_id", None) or getattr(s, "oc_session_id", None))
        _rd_finish(rd_state.get("it"), "\n\n".join(all_texts), status,
                   time.time() - start, model=served, session_id=sid)

    if engine != "claude":
        rd_state["it"] = _rd_begin(user_id, text, thread_ts, channel, engine, model_cfg)

    # Dispatch: Codex-backed rooms route through bot_codex; every other room
    # falls through to the unchanged Claude path below. send_to_codex blocks
    # until the turn completes (its own turn_lock serializes send→wait, and
    # handles mid-turn follow-ups via turn/steer internally).
    if resolve_backend(channel, user_id) == "codex":
        try:
            codex_session = _get_or_create_codex_session(
                thread_ts=thread_ts, channel=channel, user_id=user_id, on_text=on_text,
            )
            # Mid-turn steering, mirroring the Claude path: send_to_codex
            # steers the running turn (turn/steer) and returns at once; the
            # running turn's on_text keeps posting here. Its eyes reaction is
            # drained when that turn ends.
            if codex_session.turn_lock.locked():
                bot_codex.send_to_codex(codex_session, text)
                codex_session.pending_reactions.append((reaction_channel, reaction_msg_ts))
                audit_interaction(event, "(steered into running turn)", 0.0,
                                  codex_session.codex_thread_id or "")
                logger.info(f"Steering message injected mid-turn in Codex thread {thread_ts}")
                return
            codex_session._on_text = on_text
            rd_state["session"] = codex_session
            codex_session._on_item = lambda item, t=thread_ts: _rd_tool_codex(t, item)
            _announce_model(codex_session, f"{codex_session.served_model or codex_session.model} (codex)")
            bot_codex.send_to_codex(codex_session, text)
            while codex_session.pending_reactions:
                ch, ts = codex_session.pending_reactions.pop(0)
                try:
                    slack_client.reactions_remove(channel=ch, name="eyes", timestamp=ts)
                except Exception:
                    pass
        except Exception as e:
            logger.error(f"Codex backend error in thread {thread_ts}: {e}")
            try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
            except Exception: pass
            slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=f"Something went wrong (Codex backend): {e}",
            )
            _rd_done(f"error: {e}")
            return
        try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
        except Exception: pass
        if limit_hit:
            pause_for_limit()
        if skip_detected:
            logger.info(f"Skipped message from {user_id} in {channel} (not relevant)")
            _rd_done("skipped")
            return
        if not all_texts and codex_session.proc.poll() is not None:
            logger.error(f"Codex process died without responding in thread {thread_ts}")
            slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text="Sorry, I lost my train of thought. Could you try sending that again?",
            )
            return
        duration = time.time() - start
        audit_interaction(event, "\n\n".join(all_texts), duration, codex_session.codex_thread_id or "")
        logger.info(f"Codex turn done in {duration:.1f}s for thread {thread_ts}")
        _rd_done("ok")
        return

    # grok-backed rooms: one headless `grok -p` per turn, resumed by session
    # id. send_to_grok blocks until the turn's result; a message that arrives
    # mid-turn waits on the session's turn lock (no steering on this backend).
    if resolve_backend(channel, user_id) == "grok":
        model, effort, model_prompt = resolve_model_settings(channel, user_id)
        try:
            grok_session = _get_or_create_grok_session(
                thread_ts=thread_ts, channel=channel, user_id=user_id, on_text=on_text,
            )
            # grok's assistant events carry message.model like Claude's do, so
            # this is the served model, not the requested one.
            grok_session._on_model = lambda m, gs=grok_session: _announce_model(gs, m)
            rd_state["session"] = grok_session
            grok_session._on_tool_use = lambda blk, parent, t=thread_ts: _rd_tool_use(t, blk, parent)
            grok_session._on_tool_result = lambda blk, t=thread_ts: _rd_tool_result(t, blk)
            bot_grok.send_to_grok(
                grok_session, text, model=model, effort=effort, rules=model_prompt,
                permission_mode=_permission_mode_for(user_id),
            )
        except Exception as e:
            logger.error(f"grok backend error in thread {thread_ts}: {e}")
            try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
            except Exception: pass
            slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=f"Something went wrong (grok backend): {e}",
            )
            _rd_done(f"error: {e}")
            return
        try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
        except Exception: pass
        if skip_detected:
            logger.info(f"Skipped message from {user_id} in {channel} (not relevant)")
            _rd_done("skipped")
            return
        duration = time.time() - start
        audit_interaction(event, "\n\n".join(all_texts), duration, grok_session.grok_session_id or "")
        logger.info(f"grok turn done in {duration:.1f}s for thread {thread_ts}")
        _rd_done("ok")
        return

    # opencode-backed rooms (provider/model ids, open-weight models via
    # OpenRouter): one `opencode run` per turn, resumed by session id. No
    # steering; no effort control (opencode's --variant is provider-specific
    # and rejects unknown values, so it is not passed).
    if resolve_backend(channel, user_id) == "opencode":
        model, _effort, model_prompt = resolve_model_settings(channel, user_id)
        try:
            oc_session = _get_or_create_opencode_session(
                thread_ts=thread_ts, channel=channel, user_id=user_id, on_text=on_text,
            )
            # No event reports the served model; this is the requested one.
            _announce_model(oc_session, f"{model or bot_opencode.DEFAULT_OPENCODE_MODEL} (opencode)")
            rd_state["session"] = oc_session
            oc_session._on_tool = lambda part, t=thread_ts: _rd_tool_opencode(t, part)
            bot_opencode.send_to_opencode(
                oc_session, text, model=model, prompt=model_prompt,
                auto=(user_id in SUPERVISOR_USERS),
            )
        except Exception as e:
            logger.error(f"opencode backend error in thread {thread_ts}: {e}")
            try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
            except Exception: pass
            slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=f"Something went wrong (opencode backend): {e}",
            )
            _rd_done(f"error: {e}")
            return
        try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
        except Exception: pass
        if skip_detected:
            logger.info(f"Skipped message from {user_id} in {channel} (not relevant)")
            _rd_done("skipped")
            return
        duration = time.time() - start
        audit_interaction(event, "\n\n".join(all_texts), duration, oc_session.oc_session_id or "")
        logger.info(f"opencode turn done in {duration:.1f}s for thread {thread_ts}")
        _rd_done("ok")
        return

    try:
        session = _get_or_create_live_session(thread_ts, channel, user_id=user_id,
                                              fork_from=event.get("_fork_from"),
                                              force_switch=bool(event.get("_account_retry")))
        rd_state["session"] = session

        # Real-time steering: a turn is already running in this thread — don't
        # hold the message until it finishes. Write it to stdin now; the CLI
        # delivers it at the next tool-call boundary inside the running turn,
        # exactly like typing without Esc in interactive Claude Code. The
        # running turn's on_text posts to this same thread, so replies route
        # correctly. If the turn ends in the race window the message simply
        # starts the next turn, and its eyes reaction is still drained by the
        # reader on that turn's result. `stop`/`esc` remains the hard
        # interrupt for aborting a slow tool call outright.
        if session.turn_lock.locked():
            _send_to_claude(session, text)
            _rd_steer(thread_ts, text)
            session.pending_reactions.append((reaction_channel, reaction_msg_ts))
            audit_interaction(event, "(steered into running turn)", 0.0, session.session_id)
            logger.info(f"Steering message injected mid-turn in thread {thread_ts}")
            return

        # Acquire turn_lock — this serializes the send→wait cycle.
        # If another message is already being processed, we block here.
        with session.turn_lock:
            session._on_text = on_text
            session._turn_done.clear()
            session.stopped = False
            rd_state["it"] = _rd_begin(user_id, text, thread_ts, channel, engine, model_cfg)

            _send_to_claude(session, text)

            if not session._turn_done.wait(timeout=CLAUDE_TIMEOUT):
                try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
                except Exception: pass
                minutes = CLAUDE_TIMEOUT // 60
                slack_client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts,
                    text=f"Sorry, that timed out after {minutes} minutes. Try a simpler question?",
                )
                _rd_done("timeout")
                return

            # Check if the process died without producing a response
            if not all_texts and not skip_detected and not limit_hit and session.proc.poll() is not None:
                try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
                except Exception: pass
                logger.error(f"Claude process died without responding in thread {thread_ts}")
                slack_client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts,
                    text="Sorry, I lost my train of thought. Could you try sending that again?",
                )
                _rd_done("process died")
                return

    except Exception as e:
        try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
        except Exception: pass
        logger.error(f"Error processing message in thread {thread_ts}: {e}")
        slack_client.chat_postMessage(
            channel=channel, thread_ts=thread_ts,
            text=f"Something went wrong: {e}",
        )
        _rd_done(f"error: {e}")
        return

    duration = time.time() - start

    if limit_hit:
        # Another subscription may still have room: re-probe and, if the pick
        # changed, rerun this ask once there. The next _get_or_create_live_session
        # resumes the same session in a new process on that account.
        retry_on = None if event.get("_account_retry") else _pick_account(force=True)
        if (retry_on and retry_on["email"] != session.account
                and retry_on.get("usage", {}).get("status") != "rejected"):
            logger.info(f"Usage limit on {session.account or 'machine login'} in thread "
                        f"{thread_ts}; retrying on {retry_on['email']}")
            try:
                slack_client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts,
                    text=f"Switching to {retry_on['email']} and continuing.",
                )
            except Exception:
                pass
            process_message_async({**event, "_account_retry": True, "_forward": forward})
            return
        # No other account has room (or none are configured): pause.
        pause_for_limit()

    # If Claude decided not to respond (channel messages only), stay silent
    if skip_detected:
        try: slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
        except Exception: pass
        logger.info(f"Skipped message from {user_id} in {channel} (not relevant)")
        _rd_done("skipped")
        return

    # Remove eyes reaction
    try:
        slack_client.reactions_remove(channel=reaction_channel, name="eyes", timestamp=reaction_msg_ts)
    except Exception:
        pass

    full_response = "\n\n".join(all_texts)

    # The quiet drop: the turn ends clean, the process is still alive, and
    # nothing was said. No exception, no timeout — so every guard above stays
    # silent and the ask evaporates. A turn the human stopped, or one that hit
    # the usage limit, already got its own notice.
    if not full_response.strip() and not session.stopped and not limit_hit:
        logger.error(f"Empty response for {user_id} in {channel} after {duration:.1f}s")
        try:
            slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text="That turn ended without producing a reply — nothing was lost, "
                     "but nothing was answered either. Send it again and I'll pick it up.",
            )
        except Exception as e:
            logger.error(f"Could not post empty-response notice: {e}")

    audit_interaction(event, full_response, duration, session.session_id)
    _rd_done("ok")


# ---------------------------------------------------------------------------
# In-thread stop (the Esc key for Slack)
# ---------------------------------------------------------------------------


def _interrupt_session(session: LiveSession) -> bool:
    """Send the CLI an interrupt (the programmatic Esc). True if the turn ended cleanly."""
    session.stopped = True
    try:
        payload = json.dumps({"type": "control_request",
                              "request_id": f"interrupt-{int(time.time() * 1000)}",
                              "request": {"subtype": "interrupt"}})
        with session.stdin_lock:
            session.proc.stdin.write(payload + "\n")
            session.proc.stdin.flush()
    except Exception as e:
        logger.warning(f"Interrupt write failed for {session.thread_ts}: {e}")
    if session._turn_done.wait(timeout=5):
        return True
    # Interrupt didn't land — hard-kill; the thread resumes via --resume next message.
    # SIGTERM, then SIGKILL: a CLI wedged in a hung tool call ignores SIGTERM, and a
    # survivor stays in _live_sessions, so every later message in that thread is written
    # to a stdin nobody reads and the thread goes silent with no error anywhere.
    proc = session.proc
    for stop in (proc.terminate, proc.kill):
        try:
            stop()
            proc.wait(timeout=5)
            break
        except Exception:
            pass
    if proc.poll() is None:
        logger.error(f"Could not kill pid={proc.pid} for thread {session.thread_ts}")
    else:
        logger.info(f"Hard-killed pid={proc.pid} for thread {session.thread_ts}")
        with _live_sessions_lock:
            if _live_sessions.get(session.thread_ts) is session:
                _live_sessions.pop(session.thread_ts, None)
    session._turn_done.set()
    return False


def _maybe_stop_from_message(event: dict) -> bool:
    """In-thread Esc: Slack blocks slash commands in thread reply boxes, so a
    bare 'stop' (or 'esc') in a thread with a running turn interrupts it
    instead of queueing as a normal message. Returns True if handled.

    Exact-match only — sentences containing 'stop' pass through untouched,
    and with no running turn the word falls through as a normal message.
    Authorized users only: interrupting a run is a control action, even in
    channels where unauthorized users may otherwise talk to the bot.
    """
    if not is_authorized(event.get("user", "")):
        return False
    text = re.sub(r"<@[A-Z0-9]+>", "", event.get("text", "")).strip().lower()
    if text not in ("stop", "esc"):
        return False
    thread_ts = event.get("thread_ts") or event.get("ts")
    with _codex_sessions_lock:
        codex_session = _codex_sessions.get(thread_ts)
    if codex_session and codex_session.proc.poll() is None and codex_session.turn_lock.locked():
        def _do_codex_stop():
            clean = bot_codex.interrupt(codex_session)
            note = ("stopped mid-run — tell me where to go instead" if clean
                    else "interrupt didn't land — the turn is still running; it will time out on its own")
            try:
                slack_client.chat_postMessage(
                    channel=codex_session.channel, thread_ts=codex_session.thread_ts,
                    text=f"Stopped: {note}",
                    blocks=[{"type": "context", "elements": [
                        {"type": "mrkdwn", "text": f":octagonal_sign: _{note}_"}]}],
                )
            except Exception:
                pass
        threading.Thread(target=_do_codex_stop, daemon=True).start()
        return True

    with _live_sessions_lock:
        session = _live_sessions.get(thread_ts)
    if not session or session.proc.poll() is not None or not session.turn_lock.locked():
        return False  # nothing running here — treat as a normal message

    def _do_stop():
        clean = _interrupt_session(session)
        if clean:
            note = "stopped mid-run — tell me where to go instead"
        elif session.proc.poll() is not None:
            note = "had to hard-kill the process; the thread resumes with full context on your next message"
        else:
            note = "couldn't kill the process — it's wedged and this thread won't answer until it's cleared by hand"
        try:
            slack_client.chat_postMessage(
                channel=session.channel, thread_ts=session.thread_ts,
                text=f"Stopped: {note}",
                blocks=[{"type": "context", "elements": [
                    {"type": "mrkdwn", "text": f":octagonal_sign: _{note}_"}]}],
            )
        except Exception:
            pass

    threading.Thread(target=_do_stop, daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# Slack event handlers
# ---------------------------------------------------------------------------


@app.event("message")
def handle_message(event, say):
    """Handle DMs and channel messages."""
    subtype = event.get("subtype")
    if subtype and subtype != "file_share":
        return

    # Other apps' posts arrive with bot_id set and NO subtype — never treat
    # them as user messages (loop/noise risk)
    if event.get("bot_id"):
        return

    # Skip @mentions in channels — those are handled by handle_mention() via
    # the app_mention event.  Without this guard, Slack fires BOTH a "message"
    # event and an "app_mention" event for the same message, causing duplicate
    # responses.
    if BOT_USER_ID:
        text = event.get("text", "")
        if event.get("channel_type") != "im" and f"<@{BOT_USER_ID}>" in text:
            return

    user_id = event.get("user", "")
    # Forwarded replies bypass the AUTHORIZED_USERS check: the bot itself
    # opened the DM, and the supervisor who authorized that DM is implicitly
    # authorizing the reply. Without this, replies from teammates who aren't
    # in AUTHORIZED_USERS would be rejected with a generic refusal.
    event_thread_ts = event.get("thread_ts") or event.get("ts")
    is_forwarded = _get_forward(event_thread_ts) is not None
    if not is_authorized(user_id) and not is_forwarded:
        # In DMs, block unauthorized users. In channels, let them through —
        # Claude will talk to anyone in public but respects info boundaries.
        if event.get("channel_type") in ("im", "mpim"):
            log_unauthorized(event)
            say(text="I only respond to authorized users.", thread_ts=event.get("ts"))
            return
        log_unauthorized(event)

    # In-thread Esc: bare "stop" while a turn is running interrupts it
    if _maybe_stop_from_message(event):
        return

    # Process async — return immediately so Slack gets its 200
    threading.Thread(target=process_message_async, args=(event,), daemon=True).start()


@app.event("app_mention")
def handle_mention(event, say):
    """Handle @bot mentions in channels."""
    user_id = event.get("user", "")
    channel = event.get("channel", "")

    if not _channel_allowed(channel, event.get("channel_type", "")):
        logger.info(f"Ignoring mention in non-allowed channel {channel} ({_get_channel_name(channel)})")
        return

    event_thread_ts = event.get("thread_ts") or event.get("ts")
    is_forwarded = _get_forward(event_thread_ts) is not None
    if not is_authorized(user_id) and not is_forwarded:
        # In DMs, block. In channels, let through (Claude respects info boundaries).
        if event.get("channel_type") in ("im", "mpim"):
            log_unauthorized(event)
            say(text="I only respond to authorized users.", thread_ts=event.get("ts"))
            return
        log_unauthorized(event)

    # "@bot stop" in a thread = in-thread Esc
    if _maybe_stop_from_message(event):
        return

    threading.Thread(target=process_message_async, args=(event,), daemon=True).start()


# Catch-all for events we subscribe to but don't handle
@app.event("member_joined_channel")
def handle_member_joined(event):
    pass


@app.event("reaction_added")
def handle_reaction(event):
    _rd_reaction(event)


@app.event("file_shared")
def handle_file_shared(event):
    pass


# ---------------------------------------------------------------------------
# Interactive actions (Block Kit buttons)
# ---------------------------------------------------------------------------


@app.action("vote_strong")
def handle_vote_strong(ack, body):
    ack()
    user_id = body["user"]["id"]
    vote_key = body["actions"][0]["value"]
    threading.Thread(target=_handle_vote, args=("vote_strong", vote_key, user_id), daemon=True).start()


@app.action("vote_pass")
def handle_vote_pass(ack, body):
    ack()
    user_id = body["user"]["id"]
    vote_key = body["actions"][0]["value"]
    threading.Thread(target=_handle_vote, args=("vote_pass", vote_key, user_id), daemon=True).start()


# ---------------------------------------------------------------------------
# App Home tab (home_tab.py). Needs the Home Tab turned on under App Home in
# the Slack app config, and the app_home_opened bot event subscribed.
# ---------------------------------------------------------------------------


@app.event("app_home_opened")
def handle_app_home_opened(event, client):
    """Republish the tab every time it is opened — the only refresh it gets."""
    if event.get("tab") != "home":
        return
    try:
        home_tab.publish(client, event["user"])
        logger.info(f"Published home tab for {event['user']} on app_home_opened")
    except Exception as e:
        logger.error(f"Failed to publish home tab: {e}")


HEALTHCHECK_PROMPT = (
    "{name}: Do a health check and help me improve system resource utilization by "
    "cleaning any obviously unnecessary expensive processes. If there are no obviously "
    "wasteful expensive processes, it's okay to do nothing. DM me with the final results"
)


@app.action("home_healthcheck")
def handle_home_healthcheck(ack, body, client):
    """Home tab button: start a fresh health-check session in the clicker's DM.

    A Home tab click has no channel and no message, so there is no thread to
    route into. We open the DM, post an anchor message, and run the session in
    that thread — which is also where the results land.
    """
    ack()
    try:
        user_id = body["user"]["id"]
        if not is_authorized(user_id):
            log_unauthorized({"user": user_id, "channel": "home", "text": "home_healthcheck"})
            return
        action = body["actions"][0]
        dm = client.conversations_open(users=user_id)["channel"]["id"]
        anchor_msg = client.chat_postMessage(
            channel=dm,
            text="Health check started from the Home tab.",
            blocks=[{"type": "context", "elements": [
                {"type": "mrkdwn", "text": ":stethoscope: _Health check started from the Home tab._"}]}],
        )
        ts = anchor_msg["ts"]
        event = {
            "user": user_id,
            "channel": dm,
            "ts": ts,
            "thread_ts": ts,
            "text": HEALTHCHECK_PROMPT.format(name=_get_user_name(user_id)),
            "client_msg_id": f"home_healthcheck:{action.get('action_ts', ts)}",
            "channel_type": "im",
        }
        threading.Thread(target=process_message_async, args=(event,), daemon=True).start()
    except Exception as e:
        logger.error(f"Failed to start home tab health check: {e}")


@app.action(re.compile(r"^home_model::"))
def handle_home_model_change(ack, body, client):
    """A model dropdown on the Home tab. Persist the pick, then republish."""
    ack()
    try:
        action = body["actions"][0]
        home_tab.handle_model_change(client, body["user"]["id"],
                                     action["action_id"],
                                     action["selected_option"]["value"])
    except Exception as e:
        logger.error(f"Failed to apply home tab model change: {e}")


# Registered after the vote and Home tab handlers — Bolt dispatches to the
# first matching listener, so those clicks never reach this catch-all.
@app.action(re.compile(r"^(?!vote_).*"))
def handle_block_action(ack, body):
    """Route button clicks / menu selections into the thread's Claude session.

    Any interactive element the bot (or Claude via the SDK) posts lands here.
    The click becomes a structured message in the same thread, so Claude sees
    '[Name clicked "Send it"]' and responds there. URL buttons are
    navigational — ack only.
    """
    ack()
    try:
        action = body["actions"][0]
        if action.get("url"):
            return

        user_id = body["user"]["id"]
        if not is_authorized(user_id):
            log_unauthorized(body)
            return

        atype = action.get("type", "")
        label = action.get("text", {}).get("text", "")
        value = action.get("value", "")
        if atype in ("static_select", "radio_buttons"):
            opt = action.get("selected_option") or {}
            label = opt.get("text", {}).get("text", label)
            value = opt.get("value", value)
        elif atype in ("checkboxes", "multi_static_select"):
            opts = action.get("selected_options") or []
            value = ", ".join(o.get("text", {}).get("text") or o.get("value", "") for o in opts)
            label = label or "selection"
        elif atype == "datepicker":
            value = action.get("selected_date") or ""
            label = label or "date"
        elif atype == "timepicker":
            value = action.get("selected_time") or ""
            label = label or "time"
        elif atype == "plain_text_input":
            label = label or "text input"
        desc = f'"{label}"' if label else f"action {action.get('action_id', '?')}"
        if value and value != label:
            desc += f" (value: {value})"

        message = body["message"]
        event = {
            "user": user_id,
            "channel": body["channel"]["id"],
            "ts": message["ts"],  # :eyes: lands on the clicked message
            "thread_ts": message.get("thread_ts") or message["ts"],
            # BOT_NAME in the text keeps this from being SKIPped by the
            # channel-relevance filter when the click starts a fresh session
            "text": f"[Button click for {BOT_NAME}: {_get_user_name(user_id)} clicked {desc} "
                    f"(action_id: {action.get('action_id', '')})]",
            # unique per click so repeat clicks on one message aren't deduped
            "client_msg_id": f"{action.get('action_id', '')}:{action.get('action_ts', '')}",
            "channel_type": body["channel"].get("name") == "directmessage" and "im" or "channel",
        }
        threading.Thread(target=process_message_async, args=(event,), daemon=True).start()
    except Exception as e:
        logger.error(f"Failed to route block action: {e}")


# ---------------------------------------------------------------------------
# Flask app (HTTP Events API)
# ---------------------------------------------------------------------------

flask_app = Flask(__name__)
handler = SlackRequestHandler(app)


@flask_app.route("/slack/events", methods=["POST"])
def slack_events():
    return handler.handle(request)


@flask_app.route("/slack/actions", methods=["POST"])
def slack_actions():
    return handler.handle(request)


@flask_app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "bot": "ai-employee"})


# ---------------------------------------------------------------------------
# Command center: a tap on the notepad page (notepad/page) starts or resumes a
# session in a thread. See notepad/page/README.md for the request contract.
# Answers 404 until the notepad is installed.
# ---------------------------------------------------------------------------

_ACT_SESSION_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{35}\Z")
_ACT_TS_RE = re.compile(r"^\d{9,}\.\d{1,9}\Z")
_ACT_CHANNEL_RE = re.compile(r"^[CDG][A-Z0-9]{6,}\Z")
ACT_NOTEPAD_SENTENCE = (
    "When you finish or get blocked, run `notepad update {item_id} --standing "
    "\"<one line on where this stands>\"`. If the work fully resolves the item, run "
    "`notepad done {item_id} --how handled --why \"<one line>\"`."
)


def _slack_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _act_validate(data) -> str | None:
    """Return the reason the request is bad, or None."""
    if not isinstance(data, dict):
        return "body must be a JSON object"
    user_id = data.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return "user_id is required"
    item_id = data.get("item_id")
    if not isinstance(item_id, int) or isinstance(item_id, bool) or item_id <= 0:
        return "item_id must be a positive integer"
    instruction = data.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        return "instruction is required"
    if len(instruction) > 20000:
        return "instruction is longer than 20000 characters"
    for key in ("fork", "dry_run", "verbatim"):
        if data.get(key) is not None and not isinstance(data.get(key), bool):
            return f"{key} must be true or false"
    thread_ts, channel = data.get("thread_ts"), data.get("channel")
    session_id = data.get("session_id")
    if thread_ts and not channel:
        return "thread_ts needs channel"
    if thread_ts and not (isinstance(thread_ts, str) and _ACT_TS_RE.match(thread_ts)):
        return "thread_ts is not a Slack timestamp"
    if channel and not (isinstance(channel, str) and _ACT_CHANNEL_RE.match(channel)):
        return "channel is not a Slack channel ID"
    if session_id and not (isinstance(session_id, str) and _ACT_SESSION_RE.match(session_id)):
        return "session_id is not a Claude session ID"
    if data.get("fork") and not session_id:
        return "fork=true needs session_id"
    if not thread_ts:
        anchor_text = data.get("anchor_text")
        if not isinstance(anchor_text, str) or not anchor_text.strip():
            return "anchor_text is required for a new thread"
    return None


@flask_app.route("/command-center/act", methods=["POST"])
def command_center_act():
    """Start or resume a Claude session in a Slack thread for one notepad item. Localhost-only."""
    if not _is_direct_local_request():
        return jsonify({"ok": False, "error": "localhost only"}), 403
    # Nothing but the notepad page calls this, and the session it starts is
    # told to run the notepad command. Without the notepad there is no route.
    if not home_tab.notepad_bin():
        return jsonify({"ok": False, "error": "notepad is not installed"}), 404

    data = request.get_json(force=True, silent=True)
    reason = _act_validate(data)
    if reason:
        return jsonify({"ok": False, "error": reason}), 400
    user_id = data["user_id"]
    if not is_authorized(user_id):
        return jsonify({"ok": False, "error": "user not authorized"}), 403

    item_id = data["item_id"]
    instruction = data["instruction"].strip()
    thread_ts = data.get("thread_ts") or None
    channel = (data.get("channel") or None) if thread_ts else None  # new thread: always their DM
    session_id = data.get("session_id") or None
    fork = bool(data.get("fork"))
    mode = "resumed" if thread_ts else "new"

    if data.get("dry_run"):
        return jsonify({"ok": True, "dry_run": True, "mode": mode,
                        "channel": channel, "thread_ts": thread_ts})

    name = _get_user_name(user_id)
    # verbatim: the page sent the whole first message, built from its own
    # template, so nothing is wrapped around it. display: the short text to
    # show in Slack in place of that long instruction.
    verbatim = bool(data.get("verbatim"))
    display = (data.get("display") or "").strip() if isinstance(data.get("display"), str) else ""
    session_text = instruction if verbatim else (
        f"[Command center tap for {BOT_DISPLAY_NAME}: {name} tapped item {item_id} on the "
        f"notepad page]\n"
        f"Item: {item_id}\n"
        f"Instruction: {instruction}\n\n"
        + ACT_NOTEPAD_SENTENCE.format(item_id=item_id)
    )
    fork_from = None
    try:
        if not thread_ts:
            anchor_text = data["anchor_text"].strip()
            channel = slack_client.conversations_open(users=user_id)["channel"]["id"]
            # the page prefixes one context line; the anchor already shows the item
            short = display or instruction.split("\n\n", 1)[-1]
            short = short if len(short) <= 280 else short[:277] + "..."
            anchor = slack_client.chat_postMessage(
                channel=channel,
                text=f"Command center, item {item_id}: {anchor_text}",
                blocks=[{"type": "context", "elements": [
                    {"type": "mrkdwn", "text": f":dart: *Command center* · item {item_id} · "
                                               f"{_slack_escape(anchor_text)}"},
                    {"type": "mrkdwn", "text": f"_{_slack_escape(short)}_"},
                ]}],
                unfurl_links=False, unfurl_media=False,
            )
            thread_ts = msg_ts = anchor["ts"]
            if session_id and fork:
                fork_from = session_id
            elif session_id:
                _save_session(thread_ts, session_id)
        else:
            with _live_sessions_lock:
                live = _live_sessions.get(thread_ts)
                has_live = bool(live and live.proc.poll() is None)
            if session_id and not has_live and not _get_session(thread_ts):
                if fork:
                    fork_from = session_id
                else:
                    _save_session(thread_ts, session_id)
                    logger.info(f"/command-center/act: restored session {session_id} for thread {thread_ts}")
            posted = slack_client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=f"From the command center: {_slack_escape(display or instruction)}",
                unfurl_links=False, unfurl_media=False,
            )
            msg_ts = posted["ts"]
    except Exception as e:
        logger.error(f"/command-center/act: Slack call failed for item {item_id}: {e}")
        return jsonify({"ok": False, "error": f"slack: {e}"}), 502

    event = {
        "user": user_id,
        "channel": channel,
        "ts": msg_ts,
        "thread_ts": thread_ts,
        "text": session_text,
        # unique per call so a second tap is never dropped as a duplicate
        "client_msg_id": f"command-center:{item_id}:{uuid.uuid4().hex}",
        "channel_type": "im" if channel.startswith("D") else "channel",
    }
    if fork_from:
        event["_fork_from"] = fork_from
    threading.Thread(target=process_message_async, args=(event,), daemon=True).start()
    logger.info(f"/command-center/act: {mode} item={item_id} thread={thread_ts} "
                f"channel={channel} session_id={session_id or '-'} fork={fork} "
                f"fork_from={fork_from or '-'}")
    return jsonify({"ok": True, "mode": mode, "channel": channel, "thread_ts": thread_ts})


def _is_direct_local_request() -> bool:
    """Localhost, and not relayed by the Cloudflare tunnel.

    cloudflared forwards public traffic to this port from localhost, so
    remote_addr alone lets the internet through. cloudflared always stamps
    these headers; a direct local caller never sends them.
    """
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    return not any(h in request.headers for h in ("Cf-Connecting-Ip", "Cf-Ray", "X-Forwarded-For"))


@flask_app.route("/internal/forward", methods=["POST"])
def register_forward_endpoint():
    """Register a cross-thread forward. Called by `bot.py --send --forward-to`.

    Localhost-only — same-machine CLI talking to the running server. Looks up
    the target thread's live session for channel + session_id + user_id and
    persists the forward to .forwards.json.
    """
    if not _is_direct_local_request():
        return jsonify({"error": "forbidden"}), 403
    data = request.get_json(silent=True) or {}
    from_thread = data.get("from_thread")
    to_thread = data.get("to_thread")
    if not from_thread or not to_thread:
        return jsonify({"error": "from_thread and to_thread required"}), 400
    with _live_sessions_lock:
        target = _live_sessions.get(to_thread)
        target_channel = target.channel if target else ""
        target_session_id = target.session_id if target else _get_session(to_thread)
        target_user_id = target.user_id if target else ""
    if not target_channel:
        return jsonify({
            "error": "no_live_session",
            "detail": f"no live session for thread {to_thread} — forward requires the target to be alive at registration",
        }), 404
    _add_forward(
        from_thread=from_thread,
        to_thread=to_thread,
        to_channel=target_channel,
        session_id=target_session_id,
        user_id=target_user_id,
    )
    logger.info(f"Registered forward: {from_thread} -> {to_thread}")
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(description="AI Employee — Slack Bot powered by Claude Code")
    parser.add_argument(
        "--send", nargs=2, metavar=("USER_ID", "MESSAGE"),
        help="Send a proactive DM and exit",
    )
    parser.add_argument(
        "--send-result", metavar="USER_ID",
        help="Read Claude JSON from stdin, send as DM with session linking",
    )
    parser.add_argument(
        "--thread", metavar="THREAD_TS",
        help="Reply in an existing thread (use with --send or --send-result)",
    )
    parser.add_argument(
        "--channel", nargs=2, metavar=("CHANNEL", "MESSAGE"),
        help="Post a message to a channel and exit",
    )
    parser.add_argument(
        "--channel-blocks", metavar="CHANNEL",
        help="Read Block Kit JSON from stdin ({\"text\": ..., \"blocks\": [...]} "
             "or a bare blocks list), post it to a channel, and register the "
             "thread for session resume (--session-id or $CLAUDE_SESSION_ID)",
    )
    parser.add_argument(
        "--history", metavar="CHANNEL_ID",
        help="Print recent messages from a channel (or a thread if --thread is set)",
    )
    parser.add_argument(
        "--limit", type=int, default=50,
        help="Max messages to return for --history (default 50)",
    )
    parser.add_argument(
        "--find-channel", metavar="QUERY",
        help="List channels whose name contains QUERY (case-insensitive)",
    )
    parser.add_argument(
        "--with-votes", action="store_true",
        help="Post the message with Block Kit voting buttons (use with --channel or --send)",
    )
    parser.add_argument(
        "--forward-to", metavar="THREAD_TS", dest="forward_to",
        help="When a reply lands in this new DM thread, route it into the live session for THREAD_TS instead of starting a new conversation. Requires the running bot server to have a live session for THREAD_TS.",
    )
    parser.add_argument(
        "--session-id", metavar="SESSION_ID", dest="session_id",
        help="Register this Claude session_id as the resume target for replies in the posted thread. Use for cron jobs that post, exit, and want to continue where they left off when someone replies. Defaults to $CLAUDE_SESSION_ID, then $CLAUDE_CODE_SESSION_ID.",
    )
    args = parser.parse_args()

    # Session id for thread registration: explicit flag, then CLAUDE_SESSION_ID
    # (set by the bot for sessions it spawns, and by job wrappers), then
    # CLAUDE_CODE_SESSION_ID — which the Claude CLI itself exports to every Bash
    # subprocess, so posts from ANY session register their thread for
    # reply-resume without wrapper env setup.
    env_session_id = (
        os.environ.get("CLAUDE_SESSION_ID")
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or None
    )

    # CLI modes — send and exit
    if args.send:
        if args.with_votes:
            response = slack_client.conversations_open(users=[args.send[0]])
            channel_id = response["channel"]["id"]
            ts = post_with_votes(channel_id, args.send[1], thread_ts=args.thread)
            if ts:
                print(ts)
        else:
            thread_ts = send_dm(
                args.send[0], args.send[1],
                session_id=args.session_id or env_session_id,
                thread_ts=args.thread,
                forward_to=args.forward_to,
            )
            if thread_ts:
                print(thread_ts)
        return

    if args.send_result:
        raw = sys.stdin.read().strip()
        try:
            data = json.loads(raw)
            message = data.get("result", "")
            session_id = data.get("session_id")
        except json.JSONDecodeError:
            message = raw
            session_id = None
        if not message:
            message = "Job completed but produced no output."
        send_dm(args.send_result, message, session_id=session_id, thread_ts=args.thread)
        return

    if args.channel:
        if args.with_votes:
            ts = post_with_votes(args.channel[0], args.channel[1], thread_ts=args.thread)
            if ts:
                print(ts)
        else:
            thread_ts = send_to_channel(
                args.channel[0], args.channel[1],
                session_id=args.session_id or env_session_id,
                thread_ts=args.thread,
            )
            if thread_ts:
                print(thread_ts)
        return

    if args.channel_blocks:
        raw = sys.stdin.read().strip()
        data = json.loads(raw)  # let a malformed payload fail loudly
        blocks = data if isinstance(data, list) else data.get("blocks", [])
        text = "" if isinstance(data, list) else data.get("text", "")
        ts = send_blocks_to_channel(
            args.channel_blocks, blocks, text=text,
            session_id=args.session_id or env_session_id,
            thread_ts=args.thread,
        )
        if ts:
            print(ts)
        return

    if args.history:
        print(fetch_channel_history(args.history, limit=args.limit, thread_ts=args.thread))
        return

    if args.find_channel:
        print(find_channel(args.find_channel))
        return

    # Server mode
    if not SLACK_BOT_TOKEN or not SLACK_SIGNING_SECRET:
        logger.error("Missing SLACK_BOT_TOKEN or SLACK_SIGNING_SECRET in .env")
        raise SystemExit(1)

    signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))
    signal.signal(signal.SIGINT, lambda s, f: sys.exit(0))

    logger.info(f"{BOT_DISPLAY_NAME} starting on port {PORT}")
    if not AUTHORIZED_USERS:
        logger.warning("AUTHORIZED_USERS is empty: anyone in the Slack workspace can use this bot. "
                       "Set it in .env to the Slack user IDs you trust.")
    logger.info(f"Authorized users: {AUTHORIZED_USERS or 'all'}")
    logger.info(f"Allowed channel substrings: {ALLOWED_CHANNEL_SUBSTRINGS or '(all channels)'}")
    logger.info(f"Project dir: {PROJECT_DIR}")

    # Garbage-collect stale forward entries (>14 days old) from prior runs
    _gc_forwards()

    # Start idle session cleanup thread
    threading.Thread(target=_cleanup_idle_sessions, daemon=True).start()

    _raindrop_init()
    flask_app.run(host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
