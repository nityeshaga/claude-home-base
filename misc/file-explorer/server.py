#!/usr/bin/env python3
"""
AI Employee File Explorer — browse your AI employee's machine from any browser on your tailnet.

Configuration via environment variables (the README has the full table):
  FILE_EXPLORER_BASE_DIR   — root directory to browse (default: user's home directory)
  FILE_EXPLORER_PORT       — port to listen on (default: 8888)
  FILE_EXPLORER_NAME       — display name for your AI employee (default: "Your AI Employee")
  FILE_EXPLORER_TASK_PREFIXES — comma-separated launchd label prefixes to monitor
                             (default: "com.claude.,com.oneshot.")
  FILE_EXPLORER_TASKS_DIR  — the tasks folder, one sub-folder per label (default: <base>/tasks)
  FILE_EXPLORER_COMMENT_AUTHORS — names for the inline-comment author picker, "Alice,Bob"
  FILE_EXPLORER_ASSISTANT_NAME — name for the assistant in transcripts (default: FILE_EXPLORER_NAME)
  FILE_EXPLORER_SLACK_USERS   — Slack IDs mapped to names, "U0AAAAAAA:Alice,U0BBBBBBB:Bob"
  FILE_EXPLORER_SLACK_TEAM    — Slack workspace subdomain, for deep links back to a thread
  FILE_EXPLORER_SCHEDULED_PHRASES — prompt phrases that mark a session as a scheduled run

Flask + Waitress edition: threaded, production-grade, handles broken pipes gracefully.
"""

import os
import sys
import json
import html as html_mod
import mimetypes
import urllib.parse
import plistlib
import subprocess
import re
import difflib
import uuid
import time
import threading
import tempfile
import hashlib
import shutil
import zlib
import gzip
from html.parser import HTMLParser
from collections import OrderedDict
from flask import Flask, Response, redirect, request, jsonify, send_file
from pathlib import Path
from datetime import datetime, timedelta

app = Flask(__name__)

# Waitress listens on every interface, so without this anyone on the same Wi-Fi
# reaches /raw and /save with no auth. Only this machine and the tailnet get in;
# FILE_EXPLORER_ALLOWED_NETS adds more ranges (comma-separated CIDRs).
import ipaddress
_ALLOWED_NETS = [ipaddress.ip_network(n.strip()) for n in
                 ['127.0.0.0/8', '::1/128', '100.64.0.0/10', 'fd7a:115c:a1e0::/48']
                 + os.environ.get("FILE_EXPLORER_ALLOWED_NETS", "").split(",") if n.strip()]


@app.before_request
def _tailnet_only():
    try:
        addr = ipaddress.ip_address((request.remote_addr or '').split('%')[0])
        addr = getattr(addr, 'ipv4_mapped', None) or addr
        if any(addr in net for net in _ALLOWED_NETS):
            return None
    except ValueError:
        pass
    return Response('Tailscale only.\n', status=403, mimetype='text/plain')


BASE_DIR = Path(os.environ.get("FILE_EXPLORER_BASE_DIR", str(Path.home())))
PORT = int(os.environ.get("FILE_EXPLORER_PORT", "8888"))
DISPLAY_NAME = os.environ.get("FILE_EXPLORER_NAME", "Your AI Employee")

# Names offered in the inline-comment author picker.
COMMENT_AUTHORS = [n.strip() for n in
                   os.environ.get("FILE_EXPLORER_COMMENT_AUTHORS", "").split(",") if n.strip()]
# What to call the assistant in a rendered transcript.
ASSISTANT_NAME = os.environ.get("FILE_EXPLORER_ASSISTANT_NAME", DISPLAY_NAME)
# Slack user IDs -> display names, so transcripts read as names, not raw IDs.
# Format: "U0AAAAAAA:Alice,U0BBBBBBB:Bob"
SLACK_ID_NAMES = dict(
    pair.split(":", 1) for pair in
    os.environ.get("FILE_EXPLORER_SLACK_USERS", "").split(",") if ":" in pair
)
# Slack workspace subdomain, for deep-linking a transcript back to its thread.
SLACK_TEAM_DOMAIN = os.environ.get("FILE_EXPLORER_SLACK_TEAM", "")

# Every text file under BASE_DIR is editable from the browser

# ============================================================
# TAILSCALE IDENTITY — maps Tailscale IPs to team members
# ============================================================
# Each team member's Tailscale IP is mapped to their name and access ring.
# Rings follow teammates-access.md: 1 = supervisor, 2 = core team, 3 = wider team.
#
# HOW TO UPDATE: If a new device joins the tailnet or someone complains they're
# seeing the "unknown visitor" view, ask them to run `tailscale ip -4` on their
# machine and add the IP here. On macOS App Store Tailscale, the IP is visible
# in the Tailscale menu bar icon under "This machine."
# Replace every entry below with your own tailnet's IPs — the defaults are
# placeholders and match nobody.
TAILSCALE_USERS = {
    # "100.x.x.x": {"name": "This machine", "ring": 0},
    # "100.x.x.x": {"name": "Supervisor",   "ring": 1},
    # "100.x.x.x": {"name": "Teammate",     "ring": 2},
}

# Prefer users.json next to this file (same shape as the dict above). It is
# git-ignored, so pulling a new version of the server never touches your list.
try:
    with open(Path(__file__).resolve().parent / "users.json") as _f:
        TAILSCALE_USERS.update({ip: u for ip, u in json.load(_f).items() if isinstance(u, dict)})
except FileNotFoundError:
    pass
except (OSError, ValueError) as _e:
    print(f"file-explorer: users.json ignored: {_e}", file=sys.stderr)

# Paths restricted by ring. Ring N can see everything rings > N cannot.
# Ring 1 (supervisors): full access
# Ring 2 (core team): no memory, no session logs, no config
# Ring 3+ / unknown: no memory, no logs, no config, no client data, no consulting ops
_MEMORY_DIR = str(BASE_DIR / ".claude" / "projects" / f"-{str(BASE_DIR).replace('/', '-').lstrip('-')}" / "memory")

# Slack bot directory — where the bot's model-config.json, .env, audit.log and
# .sessions.json live. The /models page edits that config (which model answers
# in which Slack room); the transcript Fork button posts through its bot.py.
BOT_DIR = Path(os.environ.get("FILE_EXPLORER_BOT_DIR", str(BASE_DIR / "Projects" / "slack-bot")))

# Directories hidden from ring 2+
RING2_HIDDEN_PATHS = {
    _MEMORY_DIR,
    str(BASE_DIR / ".claude"),
}

# Directories hidden from ring 3+ / unknown (in addition to ring 2 restrictions)
RING3_HIDDEN_PATHS = RING2_HIDDEN_PATHS | {
    str(BASE_DIR / "Projects" / "slack-bot"),
    str(BOT_DIR),
    str(BASE_DIR / "teammates"),
}


def get_visitor():
    """Identify the connecting visitor by their Tailscale IP.
    Returns dict with 'name' and 'ring', or a default for unknown visitors."""
    ip = request.remote_addr
    user = TAILSCALE_USERS.get(ip)
    if user:
        return user
    # Unknown Tailscale IP — treat as ring 99 (most restricted)
    return {"name": "Visitor", "ring": 99}


def is_path_allowed(path_str, ring):
    """Check if a resolved path is accessible for the given ring."""
    if ring <= 1:
        return True  # supervisors see everything
    resolved = str(Path(path_str).resolve())
    hidden = RING2_HIDDEN_PATHS if ring <= 2 else RING3_HIDDEN_PATHS
    for restricted in hidden:
        # Compared resolved-to-resolved as well, for a base directory behind a symlink.
        for r in {restricted, os.path.realpath(restricted)}:
            if resolved == r or resolved.startswith(r + "/"):
                return False
    return True


def _visitor_ring():
    """The caller's ring; 1 outside a request (startup threads build with full visibility)."""
    try:
        return get_visitor()["ring"]
    except RuntimeError:
        return 1


# Pages and endpoints that show or change how the machine runs: scheduled tasks
# and their prompts, the Slack bot's model config, running processes, git
# actions that spawn a Claude session, and forking a session into Slack.
# Supervisors (ring 0-1) only, like the sidebar links that lead to them.
# Transcripts include whatever a session read (email, private files), so the
# conversations pages are supervisors-only too.
_SUPERVISOR_PREFIXES = ('/tasks', '/models', '/health', '/api/git/', '/conversations', '/api/conversations')
_SUPERVISOR_FORK_RE = re.compile(r'^/api/conversations/[^/]+/fork/')


@app.before_request
def _supervisors_only():
    path = request.path
    if (any(path == p.rstrip('/') or path.startswith(p if p.endswith('/') else p + '/')
            for p in _SUPERVISOR_PREFIXES) or _SUPERVISOR_FORK_RE.match(path)):
        if get_visitor()["ring"] > 1:
            return Response('Access denied — supervisors only', status=403)
    return None


def get_bookmarks_for_ring(ring):
    """Return the sidebar's file links filtered for the visitor's access ring."""
    all_bookmarks = [
        ("Home", str(BASE_DIR)),
        ("Projects", str(BASE_DIR / "projects")),
        ("Work", str(BASE_DIR / "work")),
        ("Notes", str(BASE_DIR / "notes")),
        ("Diary", str(BASE_DIR / "diary")),
        ("Bookmarks", str(BASE_DIR / "bookmarks")),
        ("Discoveries", str(BASE_DIR / "discoveries")),
        ("Memory", _MEMORY_DIR),
        ("CLAUDE.md", str(BASE_DIR / "CLAUDE.md")),
    ]
    return [(name, path) for name, path in all_bookmarks if is_path_allowed(path, ring)]


# DM rows on the /models page: "U0AAAAAAA:Alice,U0BBBBBBB:Bob".
# Users already named in the config file show up too.
MODELS_DM_USERS = [
    {"id": pair.split(":", 1)[0].strip(), "name": pair.split(":", 1)[1].strip()}
    for pair in os.environ.get("FILE_EXPLORER_DM_USERS", "").split(",")
    if ":" in pair
]

# File extensions to render as text
TEXT_EXTENSIONS = {
    '.md', '.txt', '.py', '.rb', '.js', '.ts', '.jsx', '.tsx', '.json',
    '.yml', '.yaml', '.toml', '.sh', '.bash', '.zsh', '.css', '.html',
    '.erb', '.slim', '.haml', '.sql', '.rake', '.gemspec', '.lock',
    '.cfg', '.ini', '.conf', '.env', '.gitignore', '.dockerignore',
    '.csv', '.xml', '.svg', '.rs', '.go', '.java', '.c', '.h', '.cpp',
    '.hpp', '.swift', '.kt', '.lua', '.r', '.jl', '.ex', '.exs',
    '.log', '.diff', '.patch', '',
}

# Directories to skip
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.bundle', 'vendor', 'tmp', 'log'}

# Launchd jobs to show in scheduled tasks (label prefix filters), comma-separated.
# `com.claude.` is the prefix this repo's jobs use; `com.oneshot.` marks fire-once
# jobs (`com.oneshot.<YYYY-MM-DD>-<task>`).
TASK_PREFIXES = tuple(p.strip() for p in os.environ.get(
    "FILE_EXPLORER_TASK_PREFIXES", "com.claude.,com.oneshot.").split(",") if p.strip())

# The tasks folder is the source of truth: one folder per label holding
# task.plist, run.sh, prompt.md and logs/. Status is read off the filesystem —
# symlink in LaunchAgents = loaded, folder with no symlink = disabled, folder
# under _archive/ = retired. Always-on servers are NOT tasks: their plist is a
# real file in LaunchAgents and they still appear on the dial as fixed stars.
TASKS_DIR = Path(os.environ.get("FILE_EXPLORER_TASKS_DIR", str(BASE_DIR / "tasks")))
TASKS_ARCHIVE_DIR = TASKS_DIR / '_archive'
LAUNCH_AGENTS_DIR = Path(os.environ.get("FILE_EXPLORER_LAUNCH_AGENTS_DIR",
                                        str(Path.home() / 'Library' / 'LaunchAgents')))
# This server's own launchd label, if it runs under launchd. The tasks page
# refuses to pause or restart it ("this is the page you're reading").
SELF_LABEL = os.environ.get("FILE_EXPLORER_SELF_LABEL", "com.claude.file-explorer")
HEARTBEAT_DIR = os.environ.get("FILE_EXPLORER_HEARTBEAT_DIR", "")


def _task_dir_for(label):
    """The task's folder under the tasks dir (live or retired), or None."""
    for base in (TASKS_DIR, TASKS_ARCHIVE_DIR):
        d = base / label
        if (d / 'task.plist').is_file():
            return d
    return None

# Human-readable descriptions for your scheduled tasks (optional; a task with
# no entry falls back to its wrapper script's header comment, then its prompt).
TASK_DESCRIPTIONS = {
    # 'com.claude.morning-brief': 'Sends a morning briefing to the team',
    # 'com.claude.daily-diary': 'Writes an introspective diary entry',
}


def _script_description(script_path):
    """Fallback description: the first comment block near the top of a
    wrapper script. Convention wrappers open with `{`, DIR=, LOG= and
    mkdir lines before their header comment, so those are skipped."""
    if not script_path:
        return ''
    p = Path(script_path)
    if not p.exists():
        return ''
    try:
        lines = p.read_text(errors='replace').splitlines()[:25]
    except Exception:
        return ''
    if lines and lines[0].startswith('#!'):
        lines = lines[1:]
    boilerplate = re.compile(r'^(\{|\}|set |DIR=|LOG=|LOG_FILE=|LOCK=|mkdir |export |cd )')
    # Skip leading blanks/boilerplate, then take up to 2 consecutive comment lines
    comments = []
    started = False
    for line in lines:
        s = line.strip()
        if not s:
            if started:
                break
            continue
        if not started and boilerplate.match(s):
            continue
        if s.startswith('#'):
            started = True
            text = s.lstrip('#').strip()
            if text and not set(text) <= {'-', '='}:
                comments.append(text)
            if len(comments) >= 2:
                break
        else:
            break
    # A header that is just the label restates the eyebrow — not a description.
    comments = [c for c in comments if not re.match(r'^com\.[\w.-]+$', c)]
    desc = ' — '.join(comments)
    if len(desc) > 140:
        desc = desc[:137].rstrip() + '...'
    return desc


def _prompt_description(prompt):
    """Last-resort description: the first sentence of the prompt."""
    if not prompt:
        return ''
    lead = re.split(r'\{\{\w+\}\}|\$\{?\w+\}?', prompt)[0]
    lead = re.sub(r'\s+', ' ', lead).strip()
    # "You are <name>, Chief of Staff." is who, not what — skip the persona
    # sentence when something follows it.
    lead = re.sub(r'^(?:#\s*)?You are [^.!?]{1,80}[.!?]\s+(?=\S)', '', lead)
    if not lead:
        return ''
    m = re.match(r'(.{20,140}?[.!?])(\s|$)', lead)
    desc = m.group(1) if m else lead
    if len(desc) > 140:
        desc = desc[:137].rstrip() + '...'
    return desc

# ============================================================
# SVG ASSETS — Hand-drawn style icons for the study aesthetic
# ============================================================

SIDEBAR_ICONS = {
    # Notes = a small pad with a folded corner and two quick lines: jotted, not written
    "Notes": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 3.5h8.5l3 3v10a.5.5 0 0 1-.5.5h-11a.5.5 0 0 1-.5-.5v-12.5a.5.5 0 0 1 .5-.5z"/><path d="M13 3.5v3h3"/><path d="M7 9.5h6.2"/><path d="M7 12.5h4.3"/></svg>',
    "Home": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 18V8.5L10 3l6.5 5.5V18"/><path d="M7.5 18v-5.5c0-.3.2-.5.5-.5h4c.3 0 .5.2.5.5V18"/></svg>',
    "Diary": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 2.5h9.5c.6 0 1 .4 1 1v13c0 .6-.4 1-1 1H5"/><path d="M5 2.5v15"/><path d="M7 2.5v15"/><path d="M11 2.5v7l-1.2-1.5L8.5 10"/></svg>',
    "Bookmarks": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2.5h8v14.5l-4-2.8-4 2.8z"/><path d="M6 6.5h8"/></svg>',
    "Projects": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M10 2.5v4"/><circle cx="10" cy="3.5" r="1" fill="currentColor"/><path d="M10 6.5L5.5 17.5"/><path d="M10 6.5l4.5 11"/><path d="M7 13h6"/></svg>',
    "Work": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 6V4.5c0-.6.4-1 1-1h4l2 2h7c.6 0 1 .4 1 1V15c0 .6-.4 1-1 1h-14c-.6 0-1-.4-1-1V6z"/><path d="M2.5 8h15"/></svg>',
    "CLAUDE.md": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M5 2.5h7l3.5 3.5V17c0 .3-.2.5-.5.5H5c-.3 0-.5-.2-.5-.5V3c0-.3.2-.5.5-.5z"/><path d="M12 2.5v3.5h3.5"/><path d="M7.5 9h5"/><path d="M7.5 11.5h5"/><path d="M7.5 14h3"/></svg>',
    "Scheduled Tasks": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><circle cx="10" cy="10" r="7.5"/><path d="M10 5v5l3.5 2"/><circle cx="10" cy="10" r=".7" fill="currentColor"/><path d="M10 3v.8"/><path d="M17 10h-.8"/><path d="M10 17v-.8"/><path d="M3 10h.8"/></svg>',
    "Conversations": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4.5c-1 0-1.5.5-1.5 1.5v7c0 1 .5 1.5 1.5 1.5h1v2.5l3-2.5h5c1 0 1.5-.5 1.5-1.5V6c0-1-.5-1.5-1.5-1.5z"/><path d="M7 3h9c1 0 1.5.5 1.5 1.5v6c0 1-.5 1.5-1.5 1.5h-.5"/><path d="M6 8h5.5"/><path d="M6 10.5h3.5"/></svg>',
    # Health = a wall barometer: dial, needle, and the pressure reading it takes
    "Health": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><circle cx="10" cy="10" r="7.5"/><path d="M5.5 12.5a5.2 5.2 0 0 1 9 0"/><path d="M10 10.5l3-3.2"/><circle cx="10" cy="10.5" r=".8" fill="currentColor"/></svg>',
    # Models = a small stack of cards; the top one lifted — whichever mind is in play
    "Call": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M5.2 3.5h2.6l1.3 3.4-1.7 1.2a8.3 8.3 0 0 0 4.5 4.5l1.2-1.7 3.4 1.3v2.6a1.3 1.3 0 0 1-1.4 1.3A12.6 12.6 0 0 1 3.9 4.9a1.3 1.3 0 0 1 1.3-1.4z"/></svg>',
    "Models": '<svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"><path d="M4 8.5v7c0 .6.4 1 1 1h9.5c.6 0 1-.4 1-1v-7"/><path d="M6 6.2l4-2.7 4 2.7"/><path d="M6 11.5l4 2.7 4-2.7"/><path d="M6 8.8l4 2.7 4-2.7"/></svg>',
}

FILE_TYPE_SVGS = {
    'md': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 13.5l2-2"/><path d="M4.5 11.5C6 10 9 7 11 4.5c1.5-2 2.5-3 3-3.2-.5.8-1 2-2.5 4.5-1.5 2.5-4 5.5-5.5 6.5l-1.5.7z"/><path d="M9.5 6c.5.3 1 .7 1.2 1"/></svg>',
    'py': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="2.5"/><path d="M8 1.5v2M8 12.5v2M1.5 8h2M12.5 8h2M3.4 3.4l1.4 1.4M11.2 11.2l1.4 1.4M3.4 12.6l1.4-1.4M11.2 4.8l1.4-1.4"/></svg>',
    'rb': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6l5 8 5-8-2.5-4h-5z"/><path d="M3 6h10"/><path d="M5.5 2L8 6l2.5-4"/><path d="M5.5 6l2.5 8 2.5-8"/></svg>',
    'js': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5H5.5c-1.1 0-2 .9-2 2v0"/><path d="M3.5 4.5v7c0 1.1.9 2 2 2h7"/><path d="M12.5 13.5c1.1 0 2-.9 2-2v-7c0-1.1-.9-2-2-2h0"/><path d="M12.5 4.5v7c0 1.1.4 2 1.5 2"/><path d="M6 6.5h4"/><path d="M6 9h3"/></svg>',
    'ts': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5H5.5c-1.1 0-2 .9-2 2v0"/><path d="M3.5 4.5v7c0 1.1.9 2 2 2h7"/><path d="M12.5 13.5c1.1 0 2-.9 2-2v-7c0-1.1-.9-2-2-2h0"/><path d="M12.5 4.5v7c0 1.1.4 2 1.5 2"/><path d="M6 6.5h4"/><path d="M6 9h3"/></svg>',
    'jsx': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5H5.5c-1.1 0-2 .9-2 2v0"/><path d="M3.5 4.5v7c0 1.1.9 2 2 2h7"/><path d="M12.5 13.5c1.1 0 2-.9 2-2v-7c0-1.1-.9-2-2-2h0"/><path d="M12.5 4.5v7c0 1.1.4 2 1.5 2"/><path d="M6 6.5h4"/><path d="M6 9h3"/></svg>',
    'tsx': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5H5.5c-1.1 0-2 .9-2 2v0"/><path d="M3.5 4.5v7c0 1.1.9 2 2 2h7"/><path d="M12.5 13.5c1.1 0 2-.9 2-2v-7c0-1.1-.9-2-2-2h0"/><path d="M12.5 4.5v7c0 1.1.4 2 1.5 2"/><path d="M6 6.5h4"/><path d="M6 9h3"/></svg>',
    'sh': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5"/><path d="M4.5 6l2.5 2-2.5 2"/><path d="M8.5 10.5h3"/></svg>',
    'bash': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5"/><path d="M4.5 6l2.5 2-2.5 2"/><path d="M8.5 10.5h3"/></svg>',
    'zsh': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5"/><path d="M4.5 6l2.5 2-2.5 2"/><path d="M8.5 10.5h3"/></svg>',
    'log': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 2c-1.1 0-2 .6-2 1.5S3 5 4 5h8.5"/><path d="M4 5v8.5c0 .8.7 1.5 1.5 1.5H13c.6 0 1-.4 1-1V3.5c0-.6-.4-1-1-1h-1"/><path d="M6.5 8h5"/><path d="M6.5 10.5h3.5"/></svg>',
    'json': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5.5" cy="6.5" r="3"/><path d="M8 8.5l5.5 5.5"/><path d="M11 11.5l1.5-1.5"/><path d="M9.5 10l1.5-1.5"/></svg>',
    'toml': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5.5" cy="6.5" r="3"/><path d="M8 8.5l5.5 5.5"/><path d="M11 11.5l1.5-1.5"/><path d="M9.5 10l1.5-1.5"/></svg>',
    'yml': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4h4m3 0h5"/><circle cx="8" cy="4" r="1.3"/><path d="M2 8h7m3 0h2"/><circle cx="11" cy="8" r="1.3"/><path d="M2 12h2m3 0h7"/><circle cx="5.5" cy="12" r="1.3"/></svg>',
    'yaml': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 4h4m3 0h5"/><circle cx="8" cy="4" r="1.3"/><path d="M2 8h7m3 0h2"/><circle cx="11" cy="8" r="1.3"/><path d="M2 12h2m3 0h7"/><circle cx="5.5" cy="12" r="1.3"/></svg>',
    'html': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3.5L1.5 8 5 12.5"/><path d="M11 3.5l3.5 4.5-3.5 4.5"/><path d="M9.5 2.5l-3 11"/></svg>',
    'erb': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 3.5L1.5 8 5 12.5"/><path d="M11 3.5l3.5 4.5-3.5 4.5"/><path d="M9.5 2.5l-3 11"/></svg>',
    'css': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12.5 1.5l-5 6.5"/><path d="M7.5 8c-1 0-2.5.5-3 2-.5 1.5 0 2.5.5 3.5.8-.5 2-1.5 2-3 2.5.5 4-.5 4-2 0-1-.5-1.5-1.5-1.5"/></svg>',
    'sql': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="8" cy="4" rx="5.5" ry="2.5"/><path d="M2.5 4v8c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5V4"/><path d="M2.5 8c0 1.4 2.5 2.5 5.5 2.5s5.5-1.1 5.5-2.5"/></svg>',
    '_folder': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 2v12"/><path d="M4 2h7.5c.6 0 1 .4 1 1v10c0 .6-.4 1-1 1H4"/><path d="M6 2v12"/><path d="M8 5.5h3"/></svg>',
    '_default': '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 1.5h5.5l3 3V14c0 .3-.2.5-.5.5H4c-.3 0-.5-.2-.5-.5V2c0-.3.2-.5.5-.5z"/><path d="M9.5 1.5v3h3"/><path d="M6 7.5h4"/><path d="M6 10h2.5"/></svg>',
}


# ============================================================
# HELPER FUNCTIONS (unchanged from original)
# ============================================================

def _launchctl_state():
    """One `launchctl list` call → {label: (pid_or_None, last_exit_or_None)}."""
    state = {}
    try:
        result = subprocess.run(['launchctl', 'list'], capture_output=True, text=True)
        for line in result.stdout.splitlines():
            parts = line.split('\t')
            if len(parts) < 3:
                continue
            pid_s, status_s, label = parts[0], parts[1], parts[2]
            pid = int(pid_s) if pid_s.isdigit() and int(pid_s) > 0 else None
            try:
                last_exit = int(status_s)
            except ValueError:
                last_exit = None
            state[label] = (pid, last_exit)
    except Exception:
        pass
    return state


def _calendar_entries(plist):
    """StartCalendarInterval as a list of dicts (a bare dict is one entry;
    an empty dict is one entry with no keys = every minute)."""
    cal = plist.get('StartCalendarInterval')
    if cal is None:
        return []
    if isinstance(cal, dict):
        return [cal]
    return list(cal)


def _is_oneshot_entry(entry):
    return any(k in entry for k in ('Year', 'Month', 'Day'))


def _calendar_cadence(cal):
    """Seconds between fires for a calendar schedule, roughly."""
    if not cal:
        return 86400
    if all(not e for e in cal):
        return 60
    if all('Hour' not in e and 'Weekday' not in e for e in cal):
        return max(60, 3600 // len(cal))
    if any('Weekday' in e for e in cal):
        return 7 * 86400
    return max(60, 86400 // len(cal))


def _plist_to_job(plist_file, plist, launchctl_map, home='launchagents', task_dir=None):
    """Build one job dict from a parsed plist.

    home: 'task' (folder under ~/tasks), 'retired' (under ~/tasks/_archive),
    or 'launchagents' (a real plist in LaunchAgents — always-on servers and
    anything not yet migrated)."""
    label = plist.get('Label') or (task_dir.name if task_dir else plist_file.stem)
    schedule = _parse_schedule(plist)
    stdout_log = plist.get('StandardOutPath', '')
    stderr_log = plist.get('StandardErrorPath', '')
    script = ''
    args = plist.get('ProgramArguments', [])
    if len(args) >= 2:
        script = args[-1]  # last arg is usually the script
    elif args:
        script = args[0]

    link = LAUNCH_AGENTS_DIR / f'{label}.plist'
    linked = home == 'launchagents' or link.is_symlink() or link.exists()
    retired = home == 'retired'
    disabled = home == 'task' and not linked
    held = retired or disabled

    pid, last_exit = (None, None) if held else launchctl_map.get(label, (None, None))
    is_loaded = (not held) and label in launchctl_map
    is_running = pid is not None

    # Kind + cadence
    keep_alive = plist.get('KeepAlive', False)
    cal = _calendar_entries(plist)
    fire_at = None
    if keep_alive:
        kind = 'service'
        cadence_secs = None
    elif 'StartInterval' in plist:
        kind = 'interval'
        cadence_secs = plist['StartInterval']
    elif label.startswith('com.oneshot.') or (cal and all(_is_oneshot_entry(e) for e in cal)):
        kind = 'oneshot'
        cadence_secs = None
        fire_at = _oneshot_fire_time(cal)
    else:
        kind = 'calendar'
        cadence_secs = _calendar_cadence(cal)

    # Last activity from log mtimes. Convention tasks write logs/run.log
    # (the wrapper's own log) plus launchd.out/err; legacy wrappers declare
    # a LOG= path of their own.
    run_log = str(task_dir / 'logs' / 'run.log') if task_dir else ''
    prompt_path = str(task_dir / 'prompt.md') if task_dir and (task_dir / 'prompt.md').exists() else ''
    wrapper_log = ''
    if script and not task_dir:
        try:
            m = re.search(r'^LOG="?([^"\n]+)"?', Path(script).read_text(errors='replace'), re.MULTILINE)
            if m and '$' not in m.group(1):
                wrapper_log = m.group(1).strip()
        except Exception:
            pass
    # Heartbeat convention (optional, FILE_EXPLORER_HEARTBEAT_DIR):
    # <dir>/<shortname>.touch or .jsonl — a bare mtime trace for jobs that
    # exit quietly without writing to their logs.
    shortname = _shortname(label)
    heartbeat_paths = ()
    if HEARTBEAT_DIR:
        heartbeat_paths = (str(Path(HEARTBEAT_DIR) / f'{shortname}.touch'),
                           str(Path(HEARTBEAT_DIR) / f'{shortname}.jsonl'))
    last_run = None
    for log_path in (stdout_log, stderr_log, run_log, wrapper_log) + heartbeat_paths:
        if log_path and Path(log_path).exists():
            try:
                mt = datetime.fromtimestamp(Path(log_path).stat().st_mtime)
                if last_run is None or mt > last_run:
                    last_run = mt
            except Exception:
                pass

    job = {
        'label': label,
        'schedule': schedule,
        'script': script,
        'stdout_log': stdout_log,
        'stderr_log': stderr_log,
        'run_log': run_log,
        'prompt_path': prompt_path,
        'task_dir': str(task_dir) if task_dir else '',
        'home': home,
        'is_running': is_running,
        'is_loaded': is_loaded,
        'linked': linked,
        'keep_alive': keep_alive,
        'last_run': last_run,
        'plist_path': str(plist_file),
        'pid': pid,
        'last_exit': last_exit,
        'kind': kind,
        'cadence_secs': cadence_secs,
        'calendar': cal,
        'fire_at': fire_at,
        'disabled': disabled,
        'retired': retired,
    }
    # Hand-written first; then the prompt's own opening line (what the job is
    # told to do beats whatever comment happens to sit at the top of run.sh).
    job['description'] = (TASK_DESCRIPTIONS.get(label)
                          or _prompt_description(task_prompt(job))
                          or _script_description(script))
    return job


def get_launchd_jobs():
    """Every task folder under ~/tasks (live, then retired), plus real plists
    in LaunchAgents with a task prefix — the always-on servers and any
    straggler that never moved. One job dict per label."""
    jobs = []
    launchctl_map = _launchctl_state()
    seen = set()

    def add(plist_file, home, task_dir=None):
        try:
            with open(plist_file, 'rb') as f:
                plist = plistlib.load(f)
        except Exception:
            return
        job = _plist_to_job(plist_file, plist, launchctl_map, home=home, task_dir=task_dir)
        if job['label'] in seen:
            return
        seen.add(job['label'])
        jobs.append(job)

    for base, home in ((TASKS_DIR, 'task'), (TASKS_ARCHIVE_DIR, 'retired')):
        if not base.exists():
            continue
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.name.startswith('_') or d.name.startswith('.'):
                continue
            plist_file = d / 'task.plist'
            if plist_file.is_file():
                add(plist_file, home, task_dir=d)

    if LAUNCH_AGENTS_DIR.exists():
        for plist_file in sorted(LAUNCH_AGENTS_DIR.iterdir()):
            if plist_file.suffix != '.plist' or plist_file.is_symlink():
                continue
            if not any(plist_file.name.startswith(p) for p in TASK_PREFIXES):
                continue
            add(plist_file, 'launchagents')

    return jobs


def _parse_schedule(plist):
    """Parse StartCalendarInterval or StartInterval into a human-readable string."""
    if 'StartInterval' in plist:
        secs = plist['StartInterval']
        if secs < 60:
            return f'Every {secs}s'
        elif secs < 3600:
            return f'Every {secs // 60}m'
        else:
            return f'Every {secs // 3600}h'

    if 'StartCalendarInterval' in plist:
        return _describe_calendar_intervals(_calendar_entries(plist))

    if plist.get('KeepAlive') or plist.get('RunAtLoad'):
        return 'Always running'

    return 'Manual'


def _oneshot_fire_time(cal):
    """The one minute a oneshot plist matches, or None if underspecified."""
    if not cal:
        return None
    e = cal[0]
    try:
        return datetime(int(e['Year']), int(e['Month']), int(e['Day']),
                        int(e.get('Hour', 0)), int(e.get('Minute', 0)))
    except (KeyError, ValueError, TypeError):
        return None


def _describe_calendar_intervals(intervals):
    """Turn calendar intervals into human-readable schedule."""
    days_map = {0: 'Sun', 1: 'Mon', 2: 'Tue', 3: 'Wed', 4: 'Thu', 5: 'Fri', 6: 'Sat', 7: 'Sun'}

    if not intervals or all(not i for i in intervals):
        return 'Every minute'

    # Minute-only entries: launchd fires at those minutes of every hour.
    if all('Hour' not in i and 'Weekday' not in i and not _is_oneshot_entry(i) for i in intervals):
        mins = sorted({int(i.get('Minute', 0)) for i in intervals})
        if len(mins) > 1:
            gap = mins[1] - mins[0]
            even = all(b - a == gap for a, b in zip(mins, mins[1:]))
            if even and mins[0] == 0 and 60 % gap == 0 and len(mins) == 60 // gap:
                return f'Every {gap}m'
        return 'Every hour at ' + ', '.join(f':{m:02d}' for m in mins)

    if len(intervals) == 1 and _is_oneshot_entry(intervals[0]):
        t = _oneshot_fire_time(intervals)
        if t:
            return 'Once on ' + t.strftime('%-d %b %Y %H:%M')
        return 'Once'

    # Mixed shapes (some entries hourly, some at a clock time): describe
    # each on its own rather than pretending they share a form.
    if len(intervals) > 1 and any('Hour' not in i for i in intervals):
        return '; '.join(_describe_calendar_intervals([i]) for i in intervals)

    if len(intervals) == 1:
        i = intervals[0]
        day = days_map.get(i.get('Weekday'), '')
        has_hour = 'Hour' in i
        has_minute = 'Minute' in i
        if has_minute and not has_hour and not day:
            return f'Every hour at :{i["Minute"]:02d}'
        hour = i.get('Hour', 0)
        minute = i.get('Minute', 0)
        time_str = f'{hour:02d}:{minute:02d}'
        if day:
            if has_minute and not has_hour:
                return f'Every {day} hour at :{minute:02d}'
            return f'{day} at {time_str}'
        return f'Daily at {time_str}'

    # Check if all same time, different days
    times = set()
    days = []
    for i in intervals:
        h = i.get('Hour', 0)
        m = i.get('Minute', 0)
        times.add((h, m))
        if 'Weekday' in i:
            days.append(i['Weekday'])

    if len(times) == 1:
        h, m = times.pop()
        day_names = [days_map[d] for d in sorted(set(days))]
        return f'{", ".join(day_names)} at {h:02d}:{m:02d}'

    # Multiple times per day
    if days:
        unique_days = sorted(set(days))
        day_names = [days_map[d] for d in unique_days]
        time_strs = sorted(set(f'{h:02d}:{m:02d}' for h, m in times))
        return f'{", ".join(day_names)} at {", ".join(time_strs)}'

    time_strs = sorted(set(f'{h:02d}:{m:02d}' for h, m in times))
    return f'Daily at {", ".join(time_strs)}'


def get_log_runs(log_path, max_entries=50):
    """Parse a log file and extract individual run entries with timestamps."""
    p = Path(log_path)
    if not p.exists():
        return []

    try:
        text = p.read_text(errors='replace')
    except Exception:
        return []

    if not text.strip():
        return [{'time': datetime.fromtimestamp(p.stat().st_mtime).strftime('%b %d, %Y %H:%M'),
                 'content': '(log file exists but is empty)'}]

    lines = text.strip().splitlines()[-max_entries:]
    return [{'content': line} for line in lines]


# Shared claude-invocation prompt regexes: `-p [flags] "prompt"`. Flags may
# carry values (--model claude-fable-5, --session-id "$SESSION_ID") and the
# invocation may be split across backslash-continued lines. Flag values may
# be bare tokens or "$VAR"-quoted; a value pattern must NOT be able to
# swallow the prompt string itself, so quoted values are restricted to "$...".
_CLAUDE_SEP = r'(?:\s|\\)+'
_CLAUDE_FLAGVAL = r'(?:"[^"\s]*"|\'[^\'\s]*\'|[A-Za-z0-9][\w./:@-]*)'
_CLAUDE_FLAGS = rf'(?:--[\w-]+(?:{_CLAUDE_SEP}{_CLAUDE_FLAGVAL})?{_CLAUDE_SEP})*'
# The `-p` must belong to a *claude* invocation. Without this anchor the first
# `-p` in the file wins, and every wrapper that runs `mkdir -p "$HOME/logs"`
# before calling claude reported that path as its prompt — and the dossier's
# prompt editor would have spliced a new prompt over the mkdir argument.
_CLAUDE_BIN = r'(?:^|[\s;&|(`])(?:[\w.${}/-]*/)?claude(?=\s|\\)'
_CLAUDE_PROMPT_DQ = rf'{_CLAUDE_BIN}{_CLAUDE_SEP}{_CLAUDE_FLAGS}-p{_CLAUDE_SEP}{_CLAUDE_FLAGS}"((?:[^"\\]|\\.)*)"'
_CLAUDE_PROMPT_SQ = rf"{_CLAUDE_BIN}{_CLAUDE_SEP}{_CLAUDE_FLAGS}-p{_CLAUDE_SEP}{_CLAUDE_FLAGS}'([^']*)'"

# A wrapper may pass its prompt as "$PROMPT" and build that variable earlier.
_BARE_VAR = re.compile(r'^\$\{?(\w+)\}?$')


def _resolve_prompt_var(text, name):
    """Body of a shell variable holding a prompt, plus its span in `text`.
    Handles the three forms in ~/scripts: a quoted heredoc, a double-quoted
    literal, and $(cat <file>). Returns (body, start, end, kind) or None;
    `start`/`end` are None when the text lives outside this script."""
    m = re.search(rf"^read\s+[^\n<]*?\b{name}\s*<<-?'(\w+)'\n"
                  rf"|^{name}=\$\(\s*cat\s*<<-?'(\w+)'\n", text, re.MULTILINE)
    if m:
        delim = m.group(1) or m.group(2)
        start = m.end()
        end = text.find(f'\n{delim}\n', start - 1)
        if end != -1:
            return (text[start:end + 1], start, end + 1, 'heredoc')

    m = re.search(rf'^{name}="((?:[^"\\]|\\.)*)"$', text, re.MULTILINE | re.DOTALL)
    if m:
        return (m.group(1), m.start(1), m.end(1), '"')

    m = re.search(rf'^{name}="?\$\(\s*cat\s+"?([^"\')\n]+)"?\s*\)', text, re.MULTILINE)
    if m:
        try:
            return (Path(m.group(1).strip()).expanduser().read_text(), None, None, 'file')
        except Exception:
            return None
    return None


_FILL_RE = r'^\s*fill\s+{name}\s+"?\$\(\s*cat\s+"?([^"\')\n]+?)"?\s*\)"?'


def _resolve_prompt_tokens(prompt, script):
    """A prompt.md may open with a {{TOKEN}} that run.sh fills from a file
    (`fill JUDGE_PROMPT "$(cat judge.md)"`). Resolve those
    so run matching sees the text a session actually started with. Runtime
    values like {{DATE}} are left as-is."""
    if not prompt or not script or '{{' not in prompt:
        return prompt
    try:
        text = Path(script).read_text(errors='replace')
    except Exception:
        return prompt
    for name in set(re.findall(r'\{\{(\w+)\}\}', prompt)):
        m = re.search(_FILL_RE.format(name=re.escape(name)), text, re.MULTILINE)
        if not m:
            continue
        src = m.group(1).strip().replace('$HOME', str(Path.home()))
        # `$BATTERY_DIR/judge.md`: expand simple VAR="literal" assignments.
        for var in set(re.findall(r'\$\{?(\w+)\}?', src)):
            if var == 'HOME':
                continue
            vm = re.search(rf'^{var}="?([^"\n]+?)"?\s*$', text, re.MULTILINE)
            if vm:
                val = vm.group(1).strip().replace('$HOME', str(Path.home()))
                src = re.sub(rf'\$\{{?{var}\}}?', val, src)
        src = src.replace('$HOME', str(Path.home()))
        if '$' in src:
            continue
        try:
            prompt = prompt.replace('{{' + name + '}}', Path(src).expanduser().read_text())
        except Exception:
            continue
    return prompt


def task_prompt(job):
    """The prompt a job hands to claude: prompt.md for convention tasks,
    else whatever the wrapper script inlines. None for mindless jobs."""
    path = job.get('prompt_path')
    if path:
        try:
            return _resolve_prompt_tokens(Path(path).read_text(), job.get('script'))
        except Exception:
            return None
    return extract_claude_prompt(job['script']) if job.get('script') else None


def extract_claude_prompt(script_path):
    """Extract the -p prompt from a claude invocation in a shell script."""
    p = Path(script_path)
    if not p.exists():
        return None
    try:
        text = p.read_text()
    except Exception:
        return None
    # Join backslash-continued lines
    text = text.replace('\\\n', ' ')
    # Match -p [optional flags] "..." (double quotes)
    match = re.search(_CLAUDE_PROMPT_DQ, text, re.DOTALL)
    if not match:
        # Match -p [optional flags] '...' (single quotes)
        match = re.search(_CLAUDE_PROMPT_SQ, text, re.DOTALL)
    if not match:
        return None
    prompt = match.group(1)
    var = _BARE_VAR.match(prompt.strip())
    if var:
        resolved = _resolve_prompt_var(text, var.group(1))
        if resolved:
            return resolved[0]
    return prompt


def _get_session_dirs():
    """Return all Claude Code session directories to search."""
    base = Path.home() / '.claude' / 'projects'
    dirs = []
    home_slug = re.sub(r'[^A-Za-z0-9]', '-', str(Path.home()))
    for d in [base / '-', base / home_slug]:
        if d.exists():
            dirs.append(d)
    return dirs


# Anything substituted at runtime: `$VAR`/`${VAR}` in legacy inline prompts,
# `{{TOKEN}}` in convention prompt.md files.
_PROMPT_VAR_RE = r'\$\{?\w+\}?|\{\{\w+\}\}'


def get_run_history(prompt, days=14, with_output=False):
    """Find recent Claude Code sessions matching a task's prompt.
    If with_output=True, also extract the last substantial assistant text from each session."""
    if not prompt:
        return []
    # Build a search key from the first stable text before any bash variable
    # or {{TOKEN}} placeholder.
    # Important: JSONL stores newlines as \n so our key must be a single line.
    first_chunk = re.split(_PROMPT_VAR_RE, prompt)[0].strip()
    # Take first line only (newlines won't match JSONL-escaped content)
    first_line = first_chunk.split('\n')[0].strip()
    if len(first_line) >= 15:
        search_keys = [first_line[:50]]
    else:
        # Fallback: strip variables and take first line
        fingerprint = re.sub(_PROMPT_VAR_RE, '', prompt).strip()
        first_line = fingerprint.split('\n')[0].strip()
        if len(first_line) < 15:
            return []
        search_keys = [first_line[:50]]

    cutoff = datetime.now().timestamp() - (days * 86400)
    runs = []

    for sessions_dir in _get_session_dirs():
        for jsonl_file in sorted(sessions_dir.glob('*.jsonl'), key=lambda f: f.stat().st_mtime, reverse=True):
            try:
                mtime = jsonl_file.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                break
            try:
                with open(jsonl_file) as f:
                    head = ''
                    for i, line in enumerate(f):
                        if i > 10:
                            break
                        head += line
                    if not all(key in head for key in search_keys):
                        continue

                    output_text = None
                    if with_output:
                        output_text = _extract_session_output(jsonl_file)

                    runs.append({
                        'time': datetime.fromtimestamp(mtime),
                        'session_id': jsonl_file.stem,
                        'output': output_text,
                    })
            except Exception:
                continue

    # Sort all runs by time descending (merged from multiple dirs)
    runs.sort(key=lambda r: r['time'], reverse=True)
    return runs[:20]


def _extract_session_output(jsonl_path):
    """Extract the last substantial assistant text from a session JSONL file."""
    last_text = None
    try:
        with open(jsonl_path) as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    if obj.get('type') != 'assistant':
                        continue
                    msg = obj.get('message', {})
                    if not isinstance(msg, dict):
                        continue
                    content = msg.get('content', '')
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get('type') == 'text':
                                text = c.get('text', '').strip()
                                if len(text) > 40:
                                    last_text = text
                    elif isinstance(content, str) and len(content.strip()) > 40:
                        last_text = content.strip()
                except (json.JSONDecodeError, KeyError):
                    continue
    except Exception:
        pass
    return last_text


def _human_until(dt, now=None):
    now = now or datetime.now()
    diff = dt - now
    total_mins = int(diff.total_seconds() / 60)
    if total_mins < 60:
        return f'{max(total_mins, 0)}m'
    elif total_mins < 1440:
        h = total_mins // 60
        m = total_mins % 60
        return f'{h}h {m}m' if m else f'{h}h'
    d = total_mins // 1440
    h = (total_mins % 1440) // 60
    return f'{d}d {h}h' if h else f'{d}d'


def _next_calendar_fire(cal, now=None, horizon_days=400):
    """Next datetime strictly after `now` matching any StartCalendarInterval
    entry. Omitted keys are wildcards, exactly as launchd treats them."""
    now = now or datetime.now()
    best = None
    for e in cal:
        hours = [int(e['Hour'])] if 'Hour' in e else range(24)
        minutes = [int(e['Minute'])] if 'Minute' in e else range(60)
        for day_offset in range(horizon_days):
            day = (now + timedelta(days=day_offset)).date()
            if 'Year' in e and day.year != int(e['Year']):
                continue
            if 'Month' in e and day.month != int(e['Month']):
                continue
            if 'Day' in e and day.day != int(e['Day']):
                continue
            if 'Weekday' in e and (day.weekday() + 1) % 7 != int(e['Weekday']) % 7:
                continue
            found = None
            for h in hours:
                for m in minutes:
                    cand = datetime(day.year, day.month, day.day, h, m)
                    if cand > now:
                        found = cand
                        break
                if found:
                    break
            if found:
                if best is None or found < best:
                    best = found
                break
            if _is_oneshot_entry(e) and 'Year' in e and 'Month' in e and 'Day' in e:
                break  # its one day has passed; nothing further
    return best


def job_next_run(job, now=None):
    """(datetime, human) of the job's next fire from its plist structure,
    or None for services, held jobs, and oneshots already past."""
    if job.get('disabled') or job.get('retired') or job['kind'] == 'service':
        return None
    now = now or datetime.now()
    if job['kind'] == 'interval':
        return None  # phase unknown
    nxt = _next_calendar_fire(job.get('calendar') or [], now)
    if not nxt:
        return None
    return (nxt, _human_until(nxt, now))


def get_next_run_time(schedule_str):
    """Calculate the next run time from a schedule string. Returns (datetime, human_str) or None.
    Legacy string path; job_next_run(job) is the structured one."""
    now = datetime.now()

    if 'Always running' in schedule_str or 'Manual' in schedule_str or 'Once' in schedule_str:
        return None

    # Parse "Every Xh/Xm" intervals
    every_match = re.match(r'Every (\d+)(h|m|s)', schedule_str)
    if every_match:
        val, unit = int(every_match.group(1)), every_match.group(2)
        secs = val * {'h': 3600, 'm': 60, 's': 1}[unit]
        # Can't know exact next run for intervals, skip
        return None

    # Parse "Daily at HH:MM" or "Mon, Tue, ... at HH:MM"
    at_match = re.search(r'at\s+([\d:,\s]+)$', schedule_str)
    if not at_match:
        return None

    time_strs = [t.strip() for t in at_match.group(1).split(',')]
    day_part = schedule_str.split(' at ')[0].strip() if ' at ' in schedule_str else 'Daily'

    days_map = {'Mon': 0, 'Tue': 1, 'Wed': 2, 'Thu': 3, 'Fri': 4, 'Sat': 5, 'Sun': 6}

    if day_part == 'Daily':
        allowed_days = list(range(7))
    else:
        allowed_days = [days_map[d.strip()] for d in day_part.split(',') if d.strip() in days_map]
        if not allowed_days:
            allowed_days = list(range(7))

    # Find next occurrence
    candidates = []
    for day_offset in range(8):  # check up to a week ahead
        candidate_date = now + timedelta(days=day_offset)
        if candidate_date.weekday() not in allowed_days:
            continue
        for ts in time_strs:
            try:
                parts = ts.split(':')
                h, m = int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
                candidate = candidate_date.replace(hour=h, minute=m, second=0, microsecond=0)
                if candidate > now:
                    candidates.append(candidate)
            except (ValueError, IndexError):
                continue

    if not candidates:
        return None

    next_run = min(candidates)
    diff = next_run - now
    total_mins = int(diff.total_seconds() / 60)
    if total_mins < 60:
        human = f'{total_mins}m'
    elif total_mins < 1440:
        h = total_mins // 60
        m = total_mins % 60
        human = f'{h}h {m}m' if m else f'{h}h'
    else:
        d = total_mins // 1440
        h = (total_mins % 1440) // 60
        human = f'{d}d {h}h' if h else f'{d}d'

    return (next_run, human)


def get_reliability_strip(prompt, days=14):
    """Build a 14-day reliability strip: list of (date, ran_bool) tuples."""
    runs = get_run_history(prompt, days=days)
    run_dates = set()
    for r in runs:
        run_dates.add(r['time'].date())

    today = datetime.now().date()
    strip = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        strip.append((d, d in run_dates))
    return strip


def _norm_prompt_text(s):
    """Normalize prompt/preview text for prefix matching: literal \\n and real
    newlines become spaces, whitespace collapsed."""
    return re.sub(r'\s+', ' ', s.replace('\\n', ' ').replace('\n', ' ')).strip()


def _job_prompt_prefix(job):
    """First stable ~90 chars of a job's claude prompt, or None.

    90, not 40: a fleet of jobs generated from one template can all open with the
    same ~50 characters of boilerplate ("You are X, Chief of Staff. Daily maintenance — "), the distinguishing
    title lands at chars ~52-70, so a 40-char prefix collided every one of them
    onto whichever job matched first. 90 clears the title and stays under the
    ~100-char session `preview` this is matched against (a longer prefix can only
    tighten matching, never loosen it). Exact per-run attribution — a session-id
    ledger — is the durable fix; this is the cheap one.
    """
    prompt = task_prompt(job)
    if not prompt:
        return None
    lead = re.split(_PROMPT_VAR_RE, prompt)[0]
    lead = _norm_prompt_text(lead)[:90]
    return lead if len(lead) >= 25 else None


def match_job_sessions(jobs, days=14):
    """Match recent conversation sessions to jobs by prompt prefix.

    Returns {label: [{'session_id', 'time' (datetime), 'tokens_out'}, ...]}
    sorted by time descending. Cheap: one pass over the cached session index.
    """
    prefixes = {}
    for job in jobs:
        pfx = _job_prompt_prefix(job)
        if pfx:
            prefixes[job['label']] = pfx

    result = {label: [] for label in prefixes}
    if not prefixes:
        return result

    cutoff = time.time() - days * 86400
    for s in list_conversation_sessions():
        if s['mtime'] < cutoff:
            continue
        preview = _norm_prompt_text(s.get('preview') or '')
        if not preview:
            continue
        for label, pfx in prefixes.items():
            if preview.startswith(pfx):
                t = None
                ts = s.get('first_timestamp')
                if ts:
                    try:
                        t = (datetime.fromisoformat(ts.replace('Z', '+00:00'))
                             .astimezone().replace(tzinfo=None))
                    except (ValueError, TypeError):
                        t = None
                if t is None:
                    t = datetime.fromtimestamp(s['mtime'])
                dur = None
                try:
                    ft, lt = s.get('first_timestamp'), s.get('last_timestamp')
                    if ft and lt:
                        dur = (datetime.fromisoformat(lt.replace('Z', '+00:00'))
                               - datetime.fromisoformat(ft.replace('Z', '+00:00'))
                               ).total_seconds()
                except (ValueError, TypeError):
                    dur = None
                result[label].append({
                    'session_id': s['id'],
                    'time': t,
                    'tokens_out': s.get('tokens_out', 0),
                    'tokens_in': s.get('tokens_in', 0),
                    'model': s.get('model', ''),
                    'duration_secs': dur,
                })
                break

    for label in result:
        result[label].sort(key=lambda r: r['time'], reverse=True)
    return result


def _pid_uptime(pid):
    """Human uptime for a pid via ps etime, e.g. '12d' or '6h'. None on failure."""
    try:
        out = subprocess.run(['ps', '-o', 'etime=', '-p', str(pid)],
                             capture_output=True, text=True).stdout.strip()
        if not out:
            return None
        # etime formats: [[dd-]hh:]mm:ss
        days = 0
        if '-' in out:
            d, out = out.split('-', 1)
            days = int(d)
        parts = [int(p) for p in out.split(':')]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, _ = parts
        if days:
            return f'{days}d'
        if h:
            return f'{h}h'
        return f'{m}m'
    except Exception:
        return None


def _cadence_phrase(cadence_secs):
    if not cadence_secs:
        return 'on schedule'
    if cadence_secs >= 7 * 86400:
        return 'weekly'
    if cadence_secs >= 86400:
        return 'daily'
    if cadence_secs >= 3600:
        return f'every {cadence_secs // 3600}h'
    return f'every {max(1, cadence_secs // 60)}m'


# Jobs that only speak when something is wrong (edge-triggered by design):
# silence is their healthy state, indistinguishable from dead on purpose.
EVENT_TRIGGERED_LABELS = {l.strip() for l in os.environ.get(
    "FILE_EXPLORER_EVENT_TRIGGERED_LABELS", "").split(",") if l.strip()}


def job_health(job, runs):
    """Health verdict for a job. Returns (state, note) where state is one of
    live | down | ok | watching | silent | off | disabled | retired | done."""
    now = datetime.now()

    if job.get('retired'):
        return ('retired', 'retired — folder under ~/tasks/_archive')
    if job.get('disabled'):
        return ('disabled', 'disabled — no symlink in LaunchAgents, will not fire')

    if job.get('kind') == 'service':
        if not job['is_loaded']:
            return ('off', 'not loaded')
        if job.get('pid'):
            up = _pid_uptime(job['pid'])
            return ('live', f'up {up}' if up else f'running (pid {job["pid"]})')
        return ('down', 'service loaded but no process — should be always on')

    if not job['is_loaded']:
        return ('off', 'paused — linked but not registered with launchd')

    # Scheduled job: last activity = max(matched session time, log mtime)
    last = job.get('last_run')
    if runs:
        rt = runs[0].get('time')
        if rt and (last is None or rt > last):
            last = rt

    if job.get('kind') == 'oneshot':
        fire_at = job.get('fire_at')
        if not fire_at:
            return ('silent', 'oneshot with no complete Year/Month/Day — will never fire')
        if fire_at > now:
            return ('ok', f'fires once in {_human_until(fire_at, now)}')
        if last and last >= fire_at - timedelta(minutes=1):
            return ('done', f'fired {_time_ago(last)} — awaiting sweep')
        return ('silent', f'fire time passed {_time_ago(fire_at)} with no trace')

    cadence = job.get('cadence_secs') or 86400
    # Interval jobs may tick faster than they write (a 5m watchdog that logs
    # every ~30m would flap): floor their silence threshold at 45 minutes.
    threshold = 1.75 * cadence
    if job.get('kind') == 'interval' or cadence < 3600:
        threshold = max(threshold, 45 * 60)

    watcher = job['label'] in EVENT_TRIGGERED_LABELS
    watcher_note = ("event-triggered — speaks only when something's wrong; "
                    "silence is normal")

    if last is None:
        if watcher:
            return ('watching', watcher_note)
        # A job younger than its own cadence can't be silent — it's newborn.
        try:
            plist_age = now.timestamp() - Path(job['plist_path']).stat().st_mtime
        except Exception:
            plist_age = None
        if plist_age is not None and plist_age <= threshold:
            next_info = job_next_run(job, now)
            if next_info:
                return ('ok', f'new — first run in {next_info[1]}')
            return ('ok', 'new — first run pending')
        return ('silent', f'no recorded activity — expected {_cadence_phrase(cadence)}')

    age = (now - last).total_seconds()
    if age > threshold and watcher:
        return ('watching', watcher_note)
    if age <= threshold:
        next_info = job_next_run(job, now)
        if next_info:
            return ('ok', f'next in {next_info[1]}')
        return ('ok', f'last activity {_time_ago(last)}')

    days_quiet = int(age // 86400)
    quiet_str = f'{days_quiet} days' if days_quiet >= 2 else f'{int(age // 3600)} hours'
    return ('silent', f'no activity for {quiet_str} — expected {_cadence_phrase(cadence)}')


# Cache for extracted session outputs (extraction reads the whole JSONL —
# keep it bounded and keyed by session_id).
_SESSION_OUTPUT_CACHE = {}


def _session_output_cached(session_id):
    if session_id in _SESSION_OUTPUT_CACHE:
        return _SESSION_OUTPUT_CACHE[session_id]
    if len(_SESSION_OUTPUT_CACHE) > 400:
        _SESSION_OUTPUT_CACHE.clear()
    out = None
    try:
        f = _find_session_file(session_id)
        if f.exists():
            out = _extract_session_output(f)
    except Exception:
        out = None
    _SESSION_OUTPUT_CACHE[session_id] = out
    return out


def _time_ago(dt):
    """Return a human-readable relative time string."""
    diff = datetime.now() - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return 'just now'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes}m ago'
    hours = minutes // 60
    if hours < 24:
        return f'{hours}h ago'
    days = hours // 24
    if days < 7:
        return f'{days}d ago'
    weeks = days // 7
    return f'{weeks}w ago'


def smart_date(ts):
    """Return relative time for recent items, short absolute for older ones."""
    dt = datetime.fromtimestamp(ts)
    diff = datetime.now() - dt
    seconds = int(diff.total_seconds())
    if seconds < 60:
        return 'just now'
    minutes = seconds // 60
    if minutes < 60:
        return f'{minutes}m ago'
    hours = minutes // 60
    if hours < 24:
        return f'{hours}h ago'
    days = hours // 24
    if days < 7:
        return f'{days}d ago'
    return dt.strftime('%b %-d')


def _iso(dt):
    return dt.isoformat() if dt else None


def _md_lite(text):
    """Markdown-lite for run outcomes: escape, then bold/em/code/links,
    markdown tables rendered as a mono block. Returns paragraph HTML."""
    t = html_mod.escape(text)
    t = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', t, flags=re.S)
    t = re.sub(r'(^|[\s(])\*([^*\n]+)\*(?=[\s.,;:)]|$)', r'\1<em>\2</em>', t)
    t = re.sub(r'`([^`]+)`', r'<code>\1</code>', t)
    t = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', t)
    paras = []
    for p in re.split(r'\n\n+', t):
        if not p.strip():
            continue
        lines = p.split('\n')
        if all(l.strip().startswith('|') for l in lines if l.strip()):
            paras.append(f'<div class="obs-table">{p}</div>')
        else:
            paras.append('<p>' + p.replace('\n', '<br>') + '</p>')
    return ''.join(paras)


def _job_last_activity(job, runs):
    """Freshest evidence of life: max(log mtime, latest matched session)."""
    last = job.get('last_run')
    if runs:
        rt = runs[0].get('time')
        if rt and (last is None or rt > last):
            last = rt
    return last


# Outcome text is extracted only for runs inside this window (the sky shows
# roughly the last revolution plus slack), through the bounded session cache.
ORRERY_OUTCOME_WINDOW_H = 60
ORRERY_EXTRACTION_BUDGET = 30


def orrery_payload(jobs=None, matched=None):
    """Build the DATA object the Orrery dial consumes — the live equivalent of
    the mockup's data.json. Reuses the existing data layer wholesale:
    get_launchd_jobs / match_job_sessions / job_health / get_next_run_time."""
    now = datetime.now()
    if jobs is None:
        jobs = get_launchd_jobs()
    # Retired tasks (under _archive) keep a dossier but are not in the sky.
    jobs = [j for j in jobs if not j.get('retired')]
    if matched is None:
        matched = match_job_sessions(jobs)

    # Global extraction budget, spent newest-first across all jobs.
    cutoff = now - timedelta(hours=ORRERY_OUTCOME_WINDOW_H)
    candidates = []
    for job in jobs:
        for r in matched.get(job['label'], []):
            if r['time'] >= cutoff:
                candidates.append((r['time'], r['session_id']))
    candidates.sort(reverse=True)
    budget_ids = {sid for _, sid in candidates[:ORRERY_EXTRACTION_BUDGET]}

    payload_jobs = []
    for job in jobs:
        runs = matched.get(job['label'], [])
        state, note = job_health(job, runs)
        next_info = job_next_run(job, now)

        runs_out = []
        for r in runs[:10]:
            outcome = None
            if r['session_id'] in budget_ids:
                raw = _session_output_cached(r['session_id'])
                if raw:
                    outcome = raw[:1500]
            runs_out.append({
                'session_id': r['session_id'],
                'time': _iso(r['time']),
                'tokens_out': r.get('tokens_out') or 0,
                'tokens_in': r.get('tokens_in') or 0,
                'model': r.get('model') or '',
                'duration_secs': r.get('duration_secs'),
                'outcome': outcome,
            })

        payload_jobs.append({
            'label': job['label'],
            'name': _job_display_name(job['label']),
            'description': job['description'] or '',
            'schedule': job['schedule'],
            'kind': job['kind'],
            'cadence_secs': job['cadence_secs'],
            'disabled': job['disabled'],
            'retired': job['retired'],
            'home': job['home'],
            'is_loaded': job['is_loaded'],
            'pid': job['pid'],
            'health': state,
            'health_note': note,
            'next_run': _iso(next_info[0]) if next_info else None,
            'next_run_human': next_info[1] if next_info else None,
            'last_activity': _iso(_job_last_activity(job, runs)),
            'runs': runs_out,
        })

    return {'generated': now.isoformat(), 'self_label': SELF_LABEL,
            'jobs': payload_jobs}


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en" data-kind="PAGE_KIND">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#1C1917">
<link rel="icon" href="data:image/svg+xml,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2020%2020'%20fill='none'%20stroke='%23D4A574'%20stroke-width='1.5'%20stroke-linecap='round'%20stroke-linejoin='round'%3E%3Cpath%20d='M10%205.2C8.4%204%206.2%203.5%203.5%203.5v10.3c2.7%200%204.9.5%206.5%201.7'/%3E%3Cpath%20d='M10%205.2c1.6-1.2%203.8-1.7%206.5-1.7v10.3c-2.7%200-4.9.5-6.5%201.7'/%3E%3Cpath%20d='M10%205.2v10.3'/%3E%3C/svg%3E">
<title>PAGE_TITLE</title>
VENDOR_HEAD
<meta name="turbo-cache-control" content="no-preview">
<script>
/* Sidebar collapse: restore the saved state before first paint, so a collapsed
   sidebar never flashes open on a cold load. */
/* Two remembered states: file pages default to hidden ("the file gets
   the window"), every other page defaults to shown. The body swap of a Turbo visit carries
   the new page's kind, so the class is settled before the new body paints. */
window.LJSidebar = {
  key: function (kind) { return kind === 'file' ? 'fe-sidebar-file' : 'fe-sidebar'; },
  want: function (kind) {
    var v = null; try { v = localStorage.getItem(this.key(kind)); } catch (e) {}
    return v ? v === 'collapsed' : kind === 'file';
  },
  apply: function (kind) { document.documentElement.classList.toggle('sb-collapsed', this.want(kind)); }
};
LJSidebar.apply(document.documentElement.getAttribute('data-kind'));
document.addEventListener('turbo:before-render', function (e) {
  var nb = e.detail && e.detail.newBody; if (nb) LJSidebar.apply(nb.getAttribute('data-kind'));
});
/* ============================================================
   Turbo Drive plumbing.
   Navigation swaps the <body> without unloading the document.
   The document survives — which means every document/window listener,
   interval and observer a page script registers would PILE UP on the next
   visit. window.LJ is the ledger: register through it, and everything is
   torn down on turbo:before-render, right before the next body evaluates.
   Element-level listeners need no ledger — their elements are replaced.
   ============================================================ */
(function () {
  if (window.LJ) return;
  var listeners = [], timers = [], observers = [];
  window.LJ = {
    on: function (t, type, fn, opts) {
      t.addEventListener(type, fn, opts);
      listeners.push([t, type, fn, opts]);
      return fn;
    },
    every: function (ms, fn) { var id = setInterval(fn, ms); timers.push(id); return id; },
    after: function (ms, fn) { var id = setTimeout(fn, ms); timers.push(id); return id; },
    watch: function (o) { observers.push(o); return o; },
    reset: function () {
      listeners.forEach(function (l) {
        try { l[0].removeEventListener(l[1], l[2], l[3]); } catch (e) {}
      });
      listeners = [];
      timers.forEach(function (id) { clearInterval(id); clearTimeout(id); });
      timers = [];
      observers.forEach(function (o) { try { o.disconnect(); } catch (e) {} });
      observers = [];
    }
  };
  document.addEventListener('turbo:before-render', function () { window.LJ.reset(); });

  /* Snapshots are taken from the live DOM, so anything a page script APPENDED
     to <body> would come back in the snapshot and then be appended a second
     time when that script re-runs on a restoration visit. Strip our own
     floating chrome before the snapshot is cached; every one of these is
     rebuilt from scratch by the script that owns it. Content rendered *into*
     an element in the template (#orrery, #comment-rail, #markdown-rendered)
     is left alone — those are overwritten wholesale, not appended to. */
  document.addEventListener('turbo:before-cache', function () {
    document.querySelectorAll(
      '.nav-rail, .kb-overlay, .cmt-bottomstack, .cmt-addmark'
    ).forEach(function (n) { n.remove(); });
    document.body.classList.remove('has-outline', 'has-comments', 'editing');
  });

  /* Only the explorer's own chrome renders inside this document. /raw, /api
     and anything else get a real browser navigation. */
  var TURBO_OK = /^\\/(?:$|browse\\/|tasks(?:$|\\/)|conversations(?:$|\\/)|health$|models$)/;
  /* A JS navigation (row onclick, keyboard shortcut, search palette) bypasses
     Turbo's link interception entirely and would reload the document.
     Route them through LJ.go instead of assigning location. */
  window.LJ.go = function (url) {
    var u;
    try { u = new URL(url, location.href); } catch (e) { location.href = url; return; }
    if (window.Turbo && u.origin === location.origin && TURBO_OK.test(u.pathname)) Turbo.visit(u.href);
    else location.href = u.href;
  };
  window.LJ.reload = function () {
    if (window.Turbo) Turbo.visit(location.href, { action: 'replace' });
    else location.reload();
  };
  /* The editor (CodeMirror and its modes) is 270 KB that only an edit needs, so
     it is fetched on the first one. LJ.editor(fn) runs fn once it is there. */
  var editorWaiting = null;
  window.LJ.editor = function (fn) {
    if (window.CodeMirror) { fn(); return; }
    if (editorWaiting) { editorWaiting.push(fn); return; }
    editorWaiting = [fn];
    var s = document.createElement('script');
    s.src = 'EDITOR_JS_URL';
    s.onload = function () { var q = editorWaiting; editorWaiting = null; q.forEach(function (f) { f(); }); };
    s.onerror = function () { editorWaiting = null; };
    document.head.appendChild(s);
  };
  document.addEventListener('turbo:click', function (e) {
    var u;
    try { u = new URL(e.detail.url, location.href); } catch (err) { return; }
    if (u.origin !== location.origin || !TURBO_OK.test(u.pathname)) e.preventDefault();
  });
})();
</script>
<style>
  :root {
    --bg-primary: #1C1917;
    --bg-sidebar: #1A1614;
    --bg-surface: #292524;
    --bg-elevated: #332E2B;
    --text-primary: #E7E5E4;
    --text-secondary: #A8A29E;
    --text-tertiary: #78716C;
    --accent: #D4A574;
    --accent-hover: #E0B88A;
    --border: #3D3835;
    --border-subtle: #2D2926;
    --status-green: #86EFAC;
    --status-amber: #FCD34D;
    --font-prose: 'Literata', Georgia, serif;
    --font-mono: 'JetBrains Mono', 'SF Mono', 'Fira Code', monospace;
  }

  * { margin: 0; padding: 0; box-sizing: border-box; }

  body {
    font-family: var(--font-mono);
    background: var(--bg-primary); color: var(--text-primary);
    display: flex; height: 100vh;
  }

  /* Subtle crosshatch texture */
  body::before {
    content: '';
    position: fixed; inset: 0; pointer-events: none; z-index: 9999;
    opacity: 0.025;
    background-image: url("data:image/svg+xml,%3Csvg width='8' height='8' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M0 0l8 8M8 0l-8 8' stroke='%23E7E5E4' stroke-width='0.5'/%3E%3C/svg%3E");
    background-size: 8px 8px;
  }

  a { color: var(--accent); text-decoration: none; transition: color 150ms ease; }
  a:hover { color: var(--accent-hover); }

  /* Sidebar */
  /* ---- Sidebar ---- */
  :root { --sb-w: 264px; }
  .sidebar {
    width: var(--sb-w); min-width: var(--sb-w); position: relative; z-index: 3;
    background: linear-gradient(180deg, #1A1310, #130E0B); border-right: 1px solid rgba(0,0,0,.6);
    box-shadow: inset -1px 0 0 rgba(212,165,116,.07);
    display: flex; flex-direction: column; overflow-y: auto; overflow-x: hidden; padding: 14px 16px;
    font-family: var(--font-prose); color: #E6D8C3; transition: width .22s ease, min-width .22s ease;
    --brass: #D4A574; --brass-dim: #8E6C47; --light: #F4C57E; --muted: #9A8A76; --faint: #6E6153;
    --sb-red: #E39A8D; --patina: #8FB8AA; --sb-line: rgba(212,165,116,.16);
  }
  .sidebar a { color: inherit; text-decoration: none; }
  .sidebar button { font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer; }
  .sb-who { position: relative; display: flex; align-items: center; gap: 8px; margin: 0 0 12px; min-height: 26px; }
  .sb-name { font-size: 19px; font-weight: 500; letter-spacing: -.005em; line-height: 26px; white-space: nowrap; border-radius: 5px; padding: 0 2px; }
  .sb-name small { font: italic 400 11.5px var(--font-prose); color: #6E8B82; margin-left: 5px; }
  .sb-name:hover, .sb-name.active { color: var(--light); }
  .sb-deskicon, .sb-filesicon { display: none; width: 32px; height: 30px; border-radius: 6px; place-items: center; color: #CDBFA9; }
  .sb-deskicon { height: 26px; }
  .sb-deskicon:hover, .sb-filesicon:hover { background: rgba(212,165,116,.1); }
  .sb-deskicon.active { background: rgba(244,197,126,.09); }
  .sidebar svg { fill: none; stroke-linecap: round; stroke-linejoin: round; }
  .sb-deskicon svg, .sb-filesicon svg { width: 16px; height: 16px; stroke: var(--brass); stroke-width: 1.35; }
  .sb-search { position: relative; display: flex !important; align-items: center; gap: 7px; width: 100%; height: 36px; margin-bottom: 14px; padding: 0 8px 0 10px !important;
    border-radius: 8px; background: #0F0B09 !important; border: 1px solid rgba(212,165,116,.2) !important; text-align: left; flex: none; }
  .sb-search:hover { border-color: var(--brass) !important; }
  .sb-search svg { width: 14px; height: 14px; flex: none; stroke: var(--faint); stroke-width: 1.5; }
  .sb-search span { flex: 1; min-width: 0; font-size: 11px; letter-spacing: -.01em; color: var(--faint); white-space: nowrap; overflow: hidden; }
  .sb-search kbd { font: 500 11px var(--font-mono); color: var(--muted); border: 1px solid rgba(212,165,116,.22); border-radius: 5px; padding: 2px 5px; background: #1b1410; flex: none; }
  .sb-grp { margin-bottom: 12px; }
  .sb-grp h2 { font: italic 400 12.5px var(--font-prose); color: var(--faint); margin: 0 0 2px 4px; height: 18px; line-height: 18px; }
  .sb-grp a { display: flex; align-items: center; gap: 10px; min-height: 30px; padding: 5px 8px; border-radius: 6px; font-size: 14.5px; color: #CDBFA9; line-height: 20px; }
  .sb-grp a:hover { background: rgba(212,165,116,.08); color: #E6D8C3; }
  .sb-grp a.active { color: var(--light); background: rgba(244,197,126,.09); }
  .sb-grp a svg { width: 16px; height: 16px; flex: none; stroke: var(--brass); stroke-width: 1.35; opacity: .9; }
  .sb-grp a .lbl { white-space: nowrap; }
  .sb-grp a.mono .lbl { font-family: var(--font-mono); font-size: 12.5px; }
  .sb-files a { padding-left: 10px; }
  .sb-grp a.stopped { color: var(--sb-red); }
  .sb-grp a.stopped svg { stroke: var(--sb-red); }
  .sb-objects { margin: auto -12px 0; padding-top: 10px; display: grid; gap: 8px; flex: none; }
  /* the telephone */
  .sb-phone { display: flex; align-items: center; gap: 12px; height: 48px; padding: 0 5px; border-radius: 10px; background: rgba(236,224,200,.045); border: 1px solid rgba(236,224,200,.14); }
  .sb-phone:hover { background: rgba(236,224,200,.08); }
  .sb-phone svg { width: 44px; height: 35px; flex: none; transition: filter .3s; }
  .sb-phone b { font-weight: 500; font-size: 15px; color: #EFE4CF; white-space: nowrap; }
  .sb-phone .pilot { fill: #4a4038; }
  .sb-phone.open .pilot { fill: #9FD08F; }
  .sb-phone:not(.open) { background: none; }
  .sb-phone:not(.open) svg { filter: saturate(.3) brightness(.6); }
  .sb-phone:not(.open) b { color: var(--muted); }
  /* the sidebar's right border: click to collapse to a rail of icons, click again to open */
  .sb-edge { position: fixed; left: calc(var(--sb-w) - 5px); top: 0; bottom: 0; width: 10px; z-index: 95; padding: 0; border: 0; background: none; cursor: col-resize; transition: left .22s ease; }
  .sb-edge::after { content: ""; position: absolute; left: 4px; top: 0; bottom: 0; width: 2px; background: #D4A574; opacity: 0; transition: opacity .15s; }
  .sb-edge:hover::after { opacity: .55; }
  body[data-kind="html"] .sb-edge { display: none; }
  @media (min-width: 769px) {
    /* Collapsed: same padding, same row heights, same icon positions as open. Only the words go. */
    html.sb-collapsed { --sb-w: 64px; }
    html.sb-collapsed .sidebar { overflow: hidden; }
    html.sb-collapsed .sb-name { display: none; }
    html.sb-collapsed .sb-deskicon { display: grid; }
    html.sb-collapsed .sb-search { width: 32px; background: none !important; border-color: transparent !important; }
    html.sb-collapsed .sb-search:hover { background: rgba(212,165,116,.1) !important; }
    html.sb-collapsed .sb-search svg { stroke: #CDBFA9; }
    html.sb-collapsed .sb-search span, html.sb-collapsed .sb-search kbd { display: none; }
    html.sb-collapsed .sb-grp h2 { visibility: hidden; }
    html.sb-collapsed .sb-grp .lbl, html.sb-collapsed .sb-filelinks { display: none; }
    html.sb-collapsed .sb-grp a { width: 32px; }
    html.sb-collapsed .sb-filesicon { display: grid; }
    html.sb-collapsed .sb-phone { width: 56px; }
    html.sb-collapsed .sb-phone b { display: none; }
  }

  /* The telephone: a lamp floating in the lower right of every page. */
  .call-launcher {
    position: fixed; right: 22px; bottom: calc(22px + env(safe-area-inset-bottom)); z-index: 940;
    display: flex; align-items: center; gap: 0; height: 56px; padding: 0; border-radius: 999px;
    color: var(--text-primary); text-decoration: none;
    background: var(--bg-surface); border: 1px solid var(--border);
    box-shadow: 0 10px 30px rgba(0,0,0,.45), 0 0 0 0 rgba(212,165,116,0);
    transition: box-shadow 300ms ease, transform 200ms cubic-bezier(.2,.7,.2,1), border-color 200ms ease;
  }
  .call-launcher:hover { transform: translateY(-2px); border-color: rgba(212,165,116,.5);
    box-shadow: 0 14px 36px rgba(0,0,0,.5), 0 0 34px rgba(212,165,116,.18); color: var(--text-primary); }
  .call-launcher .call-lamp {
    width: 54px; height: 54px; border-radius: 50%; flex-shrink: 0; display: grid; place-items: center;
    color: #2A1409;
    background: radial-gradient(circle at 50% 42%, #F2C48D 0%, var(--accent) 40%, #B8673A 80%, #6E3B22 100%);
    box-shadow: inset 0 -8px 16px rgba(60,25,10,.5), inset 0 5px 12px rgba(255,235,205,.3), 0 0 18px rgba(212,165,116,.28);
    animation: call-lamp-breathe 6s ease-in-out infinite;
  }
  .call-launcher .call-lamp svg { width: 22px; height: 22px; stroke-width: 1.5; }
  .call-launcher:not(.open) .call-lamp { filter: saturate(.35) brightness(.7); animation: none; box-shadow: inset 0 -8px 16px rgba(60,25,10,.5); }
  @keyframes call-lamp-breathe { 50% { box-shadow: inset 0 -8px 16px rgba(60,25,10,.5), inset 0 5px 12px rgba(255,235,205,.3), 0 0 30px rgba(212,165,116,.5); } }
  /* the label unfolds to the left on hover (pointer devices only) */
  .call-launcher .call-label {
    display: flex; flex-direction: column; justify-content: center; gap: 2px;
    max-width: 0; opacity: 0; overflow: hidden; white-space: nowrap; padding-left: 0;
    transition: max-width 260ms cubic-bezier(.2,.7,.2,1), opacity 200ms ease, padding 260ms ease;
  }
  @media (hover: hover) {
    .call-launcher:hover .call-label { max-width: 160px; opacity: 1; padding-left: 18px; }
  }
  .call-launcher .call-name { font-family: 'Fraunces', var(--font-prose); font-size: 15px; line-height: 1.1; color: var(--text-primary); }
  .call-launcher .call-line { font-family: var(--font-mono); font-size: 10px; letter-spacing: .1em; text-transform: uppercase; color: var(--text-tertiary); }
  .call-launcher.open .call-line { color: var(--accent); }
  .call-launcher .call-label::after { content: ''; display: block; width: 10px; }
  @media (max-width: 768px) {
    .call-launcher { right: 16px; bottom: calc(16px + env(safe-area-inset-bottom)); height: 52px; }
    .call-launcher .call-lamp { width: 50px; height: 50px; }
  }
  /* transient chrome that shared this corner moves up a shelf */
  .fs-toast { bottom: 92px; }

  /* Main content */
  .main { flex: 1; overflow-y: auto; display: flex; flex-direction: column; }

  /* Breadcrumb */
  .breadcrumb {
    padding: 12px 32px; font-size: 13px;
    display: flex; align-items: center; gap: 4px; flex-wrap: wrap;
  }
  .breadcrumb a { color: var(--text-secondary); }
  .breadcrumb a:hover { color: var(--accent); }
  .breadcrumb a:last-child { color: var(--text-primary); }
  .breadcrumb .sep { color: var(--text-tertiary); margin: 0 2px; }

  /* Directory listing */
  .listing { padding: 16px 32px; }
  .listing table { width: 100%; border-collapse: collapse; }
  .listing td {
    padding: 10px 12px; font-size: 14px;
    border-left: 2px solid transparent;
    transition: border-color 150ms ease, background 150ms ease;
  }
  .listing tr:hover td {
    background: rgba(41, 37, 36, 0.5);
    border-left-color: var(--accent);
  }
  .listing .name { display: flex; align-items: center; gap: 10px; }
  .listing .name a { color: var(--text-primary); }
  .listing .name a:hover { color: var(--accent); }
  .listing .icon {
    width: 16px; height: 16px; flex-shrink: 0;
    display: flex; align-items: center; justify-content: center;
    color: var(--text-secondary);
  }
  .listing tr:hover .icon { color: var(--accent); }
  .listing .size, .listing .date { color: var(--text-secondary); font-size: 12px; }

  /* Directory filter + sort control row — kept quiet */
  .listing-controls {
    display: flex; align-items: center; justify-content: space-between;
    gap: 16px; padding: 0 12px 10px 12px; margin-bottom: 2px;
  }
  .listing-filter {
    font-family: 'JetBrains Mono', monospace; font-size: 12px;
    color: var(--text-primary); background: transparent;
    border: 1px solid var(--border-subtle); border-radius: 4px;
    padding: 5px 9px; width: 200px; outline: none;
    transition: border-color 150ms ease;
  }
  .listing-filter::placeholder { color: var(--text-tertiary); }
  .listing-filter:focus { border-color: var(--accent); }
  .listing-sort { display: flex; align-items: center; gap: 12px; }
  .sort-btn {
    font-family: 'JetBrains Mono', monospace; font-size: 11px;
    color: var(--text-tertiary); background: transparent;
    border: none; padding: 0; cursor: pointer;
    transition: color 150ms ease;
  }
  .sort-btn:hover { color: var(--text-secondary); }
  .sort-btn.active { color: var(--accent); }
  .listing-hidden { font-family: 'JetBrains Mono', monospace; font-size: 12px; color: var(--text-tertiary); padding: 14px 12px 6px 46px; }
  .listing-hidden a { color: var(--accent); margin-left: 6px; }
  .listing-count {
    font-family: 'JetBrains Mono', monospace; font-size: 11px;
    color: var(--text-tertiary); margin-left: 4px;
  }
  .listing .date-floor { color: var(--text-tertiary); margin-left: 1px; }
  .listing-note {
    font-family: 'JetBrains Mono', monospace; font-size: 11px;
    color: var(--status-amber); padding: 0 12px 10px 12px;
  }

  /* --- Selection: a checkbox that only shows itself when wanted --- */
  .listing td.sel { width: 22px; padding: 10px 0 10px 8px; }
  .listing .chk {
    display: block; width: 14px; height: 14px; border-radius: 3px;
    border: 1px solid var(--text-tertiary); background: transparent;
    cursor: pointer; padding: 0; opacity: 0;
    transition: opacity 150ms ease, border-color 150ms ease, background 150ms ease;
  }
  .listing tr:hover .chk, .listing tr.kb-focus .chk, .listing.has-selection .chk { opacity: 1; }
  .listing .chk:hover { border-color: var(--accent); }
  .listing .chk:focus { outline: none; }
  .listing .chk:focus-visible { box-shadow: 0 0 0 2px var(--bg-primary), 0 0 0 3px var(--accent); }
  .listing tr.selected .chk {
    opacity: 1; background: var(--accent); border-color: var(--accent);
    background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 14 14'%3E%3Cpath d='M3 7.5l2.5 2.5L11 4.5' fill='none' stroke='%231C1917' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  }
  .listing tr.selected td { background: rgba(212, 165, 116, 0.07); }
  .listing tr.selected:hover td { background: rgba(212, 165, 116, 0.11); }
  .listing tr.fs-leaving { transition: opacity 220ms ease; opacity: 0; }
  .listing tr[data-name=""] .chk { display: none; }

  /* --- Selection bar: rises from the bottom of the main pane --- */
  .fs-bar {
    position: fixed; bottom: 22px; left: 50%; z-index: 900;
    transform: translate(-50%, 12px); opacity: 0; pointer-events: none;
    display: flex; align-items: center; gap: 4px;
    padding: 6px 6px 6px 16px;
    background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 999px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(212, 165, 116, 0.12);
    transition: transform 180ms ease, opacity 180ms ease;
  }
  .fs-bar.open { transform: translate(-50%, 0); opacity: 1; pointer-events: auto; }
  .fs-bar-count {
    font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary);
    margin-right: 10px; white-space: nowrap;
  }
  .fs-bar-count b { color: var(--accent); font-weight: 600; }
  .fs-bar-btn {
    font-family: var(--font-mono); font-size: 12px; cursor: pointer;
    color: var(--text-primary); background: transparent; border: 1px solid transparent;
    padding: 6px 12px; border-radius: 999px; transition: background 120ms ease, color 120ms ease;
  }
  .fs-bar-btn:hover { background: var(--bg-surface); color: var(--accent); }
  .fs-bar-btn.danger:hover { color: #F0A0A0; }
  .fs-bar-x {
    font-family: var(--font-mono); font-size: 11px; cursor: pointer;
    color: var(--text-tertiary); background: transparent; border: none;
    width: 28px; height: 28px; border-radius: 50%; margin-left: 4px;
  }
  .fs-bar-x:hover { color: var(--text-primary); background: var(--bg-surface); }

  /* --- Dialogs share the shortcuts overlay's skin --- */
  .fs-modal.open { display: flex; }
  .fs-panel { width: 520px; padding: 22px 24px 18px; }
  .fs-panel .kb-overlay-title { margin-bottom: 14px; }
  .fs-panel .kb-overlay-title span { color: var(--text-primary); text-transform: none; letter-spacing: 0; }
  .fs-modal-actions {
    display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 16px;
  }
  .fs-modal-actions .btn-cancel, .fs-modal-actions .btn-save {
    font-family: var(--font-mono); font-size: 12px; padding: 6px 14px;
    border: 1px solid var(--border); border-radius: 6px; cursor: pointer;
  }
  .fs-modal-actions .btn-save.danger { background: #A05252; border-color: #A05252; color: #FCEDED; }
  .fs-modal-actions .btn-save.danger:hover { background: #B45E5E; }
  .fs-modal-actions .btn-save:disabled { opacity: 0.4; cursor: default; }
  .fs-modal-status {
    margin-right: auto; font-family: var(--font-mono); font-size: 11px;
    color: var(--text-tertiary); min-height: 1em;
  }
  .fs-modal-status.err { color: #F0A0A0; }
  .fs-hint { font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary); margin: 10px 0 0; }
  .fs-names {
    list-style: none; margin: 0; padding: 0; max-height: 40vh; overflow-y: auto;
    font-family: var(--font-mono); font-size: 13px; color: var(--text-primary);
  }
  .fs-names li { padding: 5px 0; border-bottom: 1px solid var(--border-subtle); display: flex; gap: 10px; align-items: center; }
  .fs-names li:last-child { border-bottom: none; }
  .fs-names li .icon { width: 14px; height: 14px; color: var(--text-secondary); display: flex; }
  .fs-names li.more { color: var(--text-tertiary); font-size: 11px; }

  /* --- Folder picker --- */
  .listing-actions { display: flex; justify-content: flex-end; padding: 0 12px 8px; }
  .fs-new-btn {
    font-family: 'JetBrains Mono', monospace; font-size: 11px;
    color: var(--text-tertiary); background: transparent;
    border: 1px solid var(--border-subtle); border-radius: 6px; padding: 4px 10px; cursor: pointer;
    transition: color 150ms ease, border-color 150ms ease;
  }
  .fs-new-btn:hover { color: var(--accent); border-color: var(--accent); }
  .fs-new-input { border-radius: 6px !important; }
  .fs-picker-path {
    width: 100%; box-sizing: border-box; font-family: var(--font-mono); font-size: 12px;
    color: var(--text-primary); background: var(--bg-primary);
    border: 1px solid var(--border-subtle); border-radius: 6px 6px 0 0; padding: 8px 10px; outline: none;
  }
  .fs-picker-path:focus { border-color: var(--accent); }
  .fs-picker-list {
    list-style: none; margin: 0; padding: 4px 0; height: 40vh; overflow-y: auto;
    border: 1px solid var(--border-subtle); border-top: none; border-radius: 0 0 6px 6px;
    background: var(--bg-primary);
  }
  .fs-picker-list li {
    display: flex; align-items: center; gap: 10px; padding: 7px 10px; cursor: pointer;
    font-family: var(--font-mono); font-size: 13px; color: var(--text-primary);
    border-left: 2px solid transparent;
  }
  .fs-picker-list li:hover, .fs-picker-list li.kb { background: var(--bg-surface); border-left-color: var(--accent); }
  .fs-picker-list li .icon { width: 14px; height: 14px; color: var(--text-secondary); display: flex; flex-shrink: 0; }
  .fs-picker-list li:hover .icon { color: var(--accent); }
  .fs-picker-list li.up { color: var(--text-secondary); }
  .fs-picker-list li.disabled { color: var(--text-tertiary); cursor: default; }
  .fs-picker-list li.disabled:hover { background: transparent; border-left-color: transparent; }
  .fs-picker-list li.disabled .icon { color: var(--text-tertiary); }
  .fs-picker-list li .why { margin-left: auto; font-size: 11px; color: var(--text-tertiary); }
  .fs-picker-list li.empty { color: var(--text-tertiary); font-size: 12px; cursor: default; }
  .fs-picker-list li.empty:hover { background: transparent; border-left-color: transparent; }

  /* --- Toast --- */
  .fs-toast {
    position: fixed; bottom: 22px; right: 24px; z-index: 950;
    max-width: 420px; padding: 10px 14px;
    background: var(--bg-elevated); border: 1px solid var(--border); border-radius: 8px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
    font-family: var(--font-mono); font-size: 12px; color: var(--text-primary); line-height: 1.5;
    transform: translateY(8px); opacity: 0; transition: transform 180ms ease, opacity 180ms ease;
  }
  .fs-toast.open { transform: none; opacity: 1; }
  .fs-toast.err { border-color: #A05252; }
  .fs-toast a { color: var(--accent); }
  .fs-toast .sub { display: block; color: var(--text-tertiary); font-size: 11px; margin-top: 2px; }

  /* --- Git strip: one quiet line above the listing --- */
  .git-strip {
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    margin: 0 12px 12px; padding: 8px 12px;
    background: var(--bg-surface); border: 1px solid var(--border-subtle); border-radius: 6px;
    font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary);
  }
  .git-strip .sep { width: 1px; height: 12px; background: var(--border); }
  .git-strip .grow { flex: 1; }
  .git-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
  .git-dot.clean { background: var(--status-green); }
  .git-dot.dirty { background: var(--status-amber); }
  .git-branch { display: inline-flex; align-items: center; gap: 6px; color: var(--text-primary); }
  .git-branch svg { color: var(--accent); }
  .git-branch.detached { color: var(--status-amber); }
  .git-ahead { color: var(--status-green); }
  .git-behind { color: var(--status-amber); }
  .git-synced { color: var(--text-tertiary); }
  .git-changes { color: var(--status-amber); }
  .git-changes.clean { color: var(--text-tertiary); }
  .git-commit { display: inline-flex; align-items: baseline; gap: 8px; min-width: 0; }
  .git-commit code { color: var(--accent); font-size: 11px; }
  .git-subject { color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 38ch; }
  .git-when { color: var(--text-tertiary); font-size: 11px; }
  .git-root { color: var(--text-tertiary); font-size: 11px; text-decoration: none; }
  .git-root:hover { color: var(--accent); }
  .git-badge {
    display: inline-block; margin-left: 8px; vertical-align: 1px; padding: 0 5px; min-width: 8px; text-align: center;
    font-family: var(--font-mono); font-size: 10px; line-height: 16px; border-radius: 3px;
    color: var(--text-tertiary); background: var(--bg-surface); border: 1px solid var(--border-subtle);
  }
  .git-badge.git-M { color: var(--status-amber); border-color: rgba(252, 211, 77, 0.3); }
  .git-badge.git-A, .git-badge.git-R { color: var(--status-green); border-color: rgba(134, 239, 172, 0.3); }
  .git-badge.git-D { color: #F0A0A0; border-color: rgba(240, 160, 160, 0.3); }

  /* --- Git strip: buttons, branch menu, output, tooltip --- */
  .git-branch {
    background: none; border: none; padding: 2px 6px; margin: -2px -6px; border-radius: 4px;
    font: inherit; cursor: pointer;
  }
  .git-branch:hover { background: var(--bg-elevated); }
  .git-branch .caret { color: var(--text-tertiary); font-size: 9px; margin-left: 2px; }
  .git-stash { color: var(--text-secondary); }
  .git-actions { display: inline-flex; gap: 4px; margin-left: 8px; }
  .git-btn {
    font-family: var(--font-mono); font-size: 11px; cursor: pointer;
    color: var(--text-secondary); background: transparent;
    border: 1px solid var(--border); border-radius: 4px; padding: 3px 9px;
    transition: color 120ms ease, border-color 120ms ease, background 120ms ease;
  }
  .git-btn:hover { color: var(--accent); border-color: var(--accent); }
  .git-btn.primary { color: var(--accent); border-color: rgba(212, 165, 116, 0.5); }
  .git-btn.busy, .git-btn:disabled { opacity: 0.5; cursor: default; }
  .git-btn.busy::after { content: '…'; }
  .git-out {
    margin: -6px 12px 12px; padding: 10px 14px;
    background: var(--bg-primary); border: 1px solid var(--border-subtle); border-top: none;
    border-radius: 0 0 6px 6px; font-family: var(--font-mono); font-size: 12px;
  }
  .git-out[hidden] { display: none; }
  .git-out .cmd { color: var(--accent); margin-bottom: 4px; display: flex; gap: 10px; align-items: baseline; }
  .git-out .cmd .rc { color: var(--text-tertiary); font-size: 11px; }
  .git-out .cmd .rc.bad { color: #F0A0A0; }
  .git-out .cmd .close { margin-left: auto; color: var(--text-tertiary); cursor: pointer; background: none; border: none; font: inherit; }
  .git-out .cmd .close:hover { color: var(--text-primary); }
  .git-out pre { margin: 0; white-space: pre-wrap; word-break: break-word; color: var(--text-secondary); max-height: 40vh; overflow-y: auto; }
  .git-out pre:empty::before { content: '(no output)'; color: var(--text-tertiary); }
  .git-btn.custom { border-style: dashed; }
  .git-compose { display: flex; flex-wrap: wrap; gap: 6px; width: 100%; margin-top: 8px; }
  .git-compose input {
    flex: 1; min-width: 240px; font-family: var(--font-mono); font-size: 12px; color: var(--text-primary);
    background: var(--bg-primary); border: 1px solid var(--accent); border-radius: 5px; padding: 6px 10px; outline: none;
  }
  .git-compose input::placeholder { color: var(--text-tertiary); }
  .git-compose-recent { display: flex; flex-wrap: wrap; gap: 6px; width: 100%; }
  .git-compose-recent .recent {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary); cursor: pointer;
    background: transparent; border: 1px solid var(--border-subtle); border-radius: 999px; padding: 2px 10px;
    max-width: 320px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .git-compose-recent .recent:hover { color: var(--text-secondary); border-color: var(--border); }
  /* --- Intent panel: what the agent is doing, then what it said --- */
  .git-strip.agent-busy .git-btn:not(.busy) { opacity: 0.35; }
  .git-btn.busy { color: var(--accent); border-color: var(--accent); opacity: 1; }
  .git-btn.busy::after { content: ''; }
  .git-out.intent { padding: 0; }
  .intent-head {
    display: flex; align-items: center; gap: 10px; padding: 9px 14px;
    border-bottom: 1px solid var(--border-subtle);
  }
  .intent-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--text-tertiary); flex-shrink: 0; }
  .git-out.running .intent-dot { background: var(--accent); animation: pulse 1.6s ease-in-out infinite; }
  .git-out.success .intent-dot { background: var(--status-green); }
  .git-out.failure .intent-dot, .git-out.unknown .intent-dot { background: #F0A0A0; }
  .git-out.needs_input .intent-dot { background: var(--status-amber); }
  .git-out.needs_input { border-color: rgba(252, 211, 77, 0.35); }
  .git-out.failure { border-color: rgba(240, 160, 160, 0.35); }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
  .intent-title { color: var(--text-primary); }
  .intent-state { color: var(--text-secondary); }
  .git-out.needs_input .intent-state { color: var(--status-amber); }
  .git-out.success .intent-state { color: var(--status-green); }
  .git-out.failure .intent-state, .git-out.unknown .intent-state { color: #F0A0A0; }
  .intent-clock { margin-left: auto; color: var(--text-tertiary); font-size: 11px; font-variant-numeric: tabular-nums; }
  .intent-head .close { color: var(--text-tertiary); cursor: pointer; background: none; border: none; font: inherit; }
  .intent-head .close:hover { color: var(--text-primary); }
  .intent-feed { padding: 6px 14px; }
  .intent-feed:empty { display: none; }
  .intent-feed .ev { display: flex; gap: 8px; padding: 2px 0; font-size: 11px; color: var(--text-tertiary); }
  .intent-feed .ev.hidden { display: none; }
  .intent-feed .ev .t { width: 38px; flex-shrink: 0; text-align: right; font-variant-numeric: tabular-nums; }
  .intent-feed .ev .k { color: var(--text-secondary); flex-shrink: 0; }
  .intent-feed .ev.reply .k { color: var(--accent); }
  .intent-feed .ev .body { color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .intent-feed .ev.say .body { color: var(--text-tertiary); }
  .intent-feed .ev.more { cursor: pointer; padding-left: 46px; }
  .intent-feed .ev.more:hover { color: var(--text-secondary); }
  .git-out.running .intent-feed .ev:last-child .body { color: var(--text-primary); }
  .intent-final {
    padding: 10px 14px 12px; border-top: 1px solid var(--border-subtle);
    font-size: 13px; line-height: 1.6; color: var(--text-primary);
  }
  .intent-final code { color: var(--accent); font-size: 12px; }
  .intent-final a { color: var(--accent); }
  .intent-reply { display: flex; gap: 8px; padding: 0 14px 12px; }
  .intent-reply input {
    flex: 1; font-family: var(--font-mono); font-size: 12px; color: var(--text-primary);
    background: var(--bg-surface); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; outline: none;
  }
  .intent-reply input:focus { border-color: var(--status-amber); }
  .intent-reply .btn-save { font-family: var(--font-mono); font-size: 12px; padding: 6px 14px; border-radius: 6px; border: 1px solid var(--accent); cursor: pointer; }
  .git-menu {
    position: absolute; z-index: 800; min-width: 260px; max-width: 420px;
    background: var(--bg-surface); border: 1px solid var(--border); border-radius: 8px;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45); padding: 6px 0; font-family: var(--font-mono);
  }
  .git-menu-search {
    display: block; width: calc(100% - 12px); box-sizing: border-box; margin: 0 6px 6px;
    font-family: var(--font-mono); font-size: 12px; color: var(--text-primary);
    background: var(--bg-primary); border: 1px solid var(--border-subtle); border-radius: 5px;
    padding: 7px 10px; outline: none;
  }
  .git-menu-search:focus { border-color: var(--accent); }
  .git-menu-search::placeholder { color: var(--text-tertiary); }
  .git-menu li.kb { background: var(--bg-elevated); border-left-color: var(--accent); }
  .git-menu li.remote { color: var(--text-secondary); }
  .git-menu ul { list-style: none; margin: 0; padding: 0; max-height: 40vh; overflow-y: auto; }
  .git-menu li { padding: 6px 14px; font-size: 12px; color: var(--text-primary); cursor: pointer; display: flex; gap: 10px; align-items: baseline; border-left: 2px solid transparent; }
  .git-menu li:hover { background: var(--bg-elevated); border-left-color: var(--accent); }
  .git-menu li.current { color: var(--accent); cursor: default; }
  .git-menu li.current:hover { background: transparent; border-left-color: transparent; }
  .git-menu li .when { margin-left: auto; font-size: 10px; color: var(--text-tertiary); white-space: nowrap; }
  .git-menu li.empty { color: var(--text-tertiary); cursor: default; }
  .git-menu li.empty:hover { background: transparent; border-left-color: transparent; }
  .lj-tip {
    position: fixed; z-index: 1200; pointer-events: none;
    max-width: 320px; padding: 6px 10px;
    background: #0F0D0C; color: var(--text-primary); border: 1px solid var(--border);
    border-radius: 6px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5);
    font-family: var(--font-mono); font-size: 11px; line-height: 1.5;
    opacity: 0; transform: translateY(3px); transition: opacity 120ms ease, transform 120ms ease;
  }
  .lj-tip.open { opacity: 1; transform: none; }
  [data-tip] { cursor: default; }
  button[data-tip], a[data-tip] { cursor: pointer; }
  .git-badge.git-U { color: var(--text-secondary); }
  .git-badge.git-X { color: #F0A0A0; border-color: rgba(240, 160, 160, 0.3); }
  .git-badge.git-dot {
    width: 6px; height: 6px; min-width: 0; padding: 0; border: none; border-radius: 50%;
    background: var(--status-amber); font-size: 0; line-height: 0; vertical-align: middle;
  }

  /* File content */
  /* ---- The desk (2026-10-06): a fixed canvas, the height of the window ---- */
  body[data-kind="desk"] > .main > .breadcrumb { display: none; }
  .dk { --sheet: 500px; --paper: #EBDCBE; --light: #F4C57E; --muted: #9A8A76; --hand: "Caveat", "Bradley Hand", cursive;
    position: relative; flex: 1; min-height: 560px; overflow: hidden; font-family: var(--font-prose); color: #E6D8C3; background-color: #1C1511;
    background-image:
      repeating-linear-gradient(0deg, transparent 0 187px, rgba(0,0,0,.34) 187px 188px, rgba(255,220,170,.03) 188px 189px),
      repeating-linear-gradient(0deg, rgba(255,214,160,.022) 0 2px, transparent 2px 9px, rgba(0,0,0,.07) 9px 10px, transparent 10px 23px, rgba(255,214,160,.014) 23px 24px, transparent 24px 41px); }
  .dk a { color: inherit; text-decoration: none; }
  .dk-scene { position: absolute; left: 0; right: 0; top: 50%; transform: translateY(-44%); padding: 0 44px;
    display: grid; grid-template-columns: minmax(0, var(--sheet)) minmax(0, 1fr) 288px; gap: 36px; }
  .dk-pool { position: absolute; left: -190px; top: -260px; width: 1280px; height: 900px; pointer-events: none; z-index: 0; transition: opacity .9s ease;
    background: radial-gradient(ellipse 44% 46% at 40% 52%, rgba(255,198,120,.21), rgba(255,190,110,.09) 55%, transparent 100%),
                radial-gradient(circle 150px at 55% 31%, rgba(255,214,150,.20), transparent); }
  .dk.idle .dk-pool { opacity: 0; }
  .dk-lamp { position: absolute; left: calc(44px + var(--sheet) - 52px); top: -98px; width: 300px; height: 160px; z-index: 5; display: block; }
  .dk-lamp svg { width: 100%; height: 100%; overflow: visible; filter: drop-shadow(-9px 12px 7px rgba(0,0,0,.5)); }
  .dk-lamp .mouth { fill: url(#dk-bulb); }
  .dk.idle .dk-lamp .mouth { fill: #33271c; }
  .dk.idle .dk-lamp .halo { opacity: 0; }
  .dk.idle .dk-lamp svg { filter: drop-shadow(-3px 5px 6px rgba(0,0,0,.4)) brightness(.62) saturate(.7); }
  .dk-say { position: absolute; left: calc(44px + var(--sheet) + 246px); top: -58px; z-index: 5; line-height: 1.25; white-space: nowrap; }
  .dk-say b { display: block; font-weight: 500; font-size: 15px; color: var(--light); }
  .dk-say span { font: italic 400 12.5px var(--font-prose); color: var(--muted); }
  .dk.idle .dk-say b { color: var(--muted); }
  /* one sheet of paper, written by hand. Every line is one rule tall and is nudged (by the
     script under the sheet) so its baseline rests on the rule. */
  .dk-sheet { --lh: 25px; --base: 19px; position: relative; z-index: 1; padding: 0 22px var(--lh) 50px; color: #2B2219; border-radius: 2px;
    font-family: var(--hand); background-color: var(--paper);
    background-image:
      linear-gradient(90deg, transparent 0 36px, rgba(176,84,62,.38) 36px 37px, transparent 37px),
      radial-gradient(ellipse 80% 70% at 100% -6%, rgba(255,246,220,.9), transparent 70%),
      repeating-linear-gradient(180deg, transparent 0 var(--base), rgba(92,112,138,.34) var(--base) calc(var(--base) + 1px), transparent calc(var(--base) + 1px) var(--lh));
    box-shadow: -14px 20px 40px rgba(0,0,0,.55), -2px 3px 5px rgba(0,0,0,.45);
    transform: rotate(-.35deg); transform-origin: 40% 50%; }
  .dk.idle .dk-sheet { filter: brightness(.69) saturate(.72); box-shadow: 0 10px 26px rgba(0,0,0,.5); }
  .dk-sheet h3 { height: calc(var(--lh) * 2); margin: 0; padding-top: var(--lh); font: 600 23px/var(--lh) var(--hand); color: #3A2A1C; border: 0; }
  .dk-sheet h3 span { position: relative; top: var(--dy-h, 0px); }
  .dk-rows { list-style: none; margin: 0; padding: 0; }
  .dk-rows a, .dk-rows li.none { display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 14px; height: calc(var(--lh) * 2); margin: 0 -8px; padding: 0 8px; border-radius: 3px; }
  .dk-rows a:hover { background: rgba(212,150,70,.22); }
  .dk-rows span { height: var(--lh); line-height: var(--lh); white-space: nowrap; }
  .dk-rows .f { font-weight: 600; font-size: 18.5px; overflow: hidden; text-overflow: ellipsis; position: relative; top: var(--dy-f, 0px); }
  .dk-rows .t { font-weight: 500; font-size: 15.5px; color: #6A5440; grid-row: 1; grid-column: 2; position: relative; top: var(--dy-t, 0px); }
  .dk-rows .t.fresh { color: #9A4A1E; font-weight: 600; }
  .dk-rows .p { grid-column: 1 / -1; font-weight: 400; font-size: 15px; color: #6A5440; overflow: hidden; text-overflow: ellipsis; position: relative; top: var(--dy-p, 0px); }
  .dk-gap { position: relative; min-width: 0; }
  .dk-pen { position: absolute; left: 50%; top: 250px; width: 230px; margin-left: -115px; transform: rotate(-64deg); filter: drop-shadow(-7px 8px 5px rgba(0,0,0,.55)); }
  .dk.idle .dk-pen { filter: drop-shadow(-4px 5px 5px rgba(0,0,0,.5)) brightness(.7); }
  .dk-aside { position: relative; z-index: 1; padding-top: 44px; display: flex; flex-direction: column; gap: 18px; min-width: 0; }
  .dk-cap { font: italic 400 13px var(--font-prose); color: var(--muted); margin: 0; }
  .dk-trust { display: grid; gap: 12px; }
  .dk-cell { display: grid; grid-template-columns: auto 1fr auto; column-gap: 12px; row-gap: 3px; align-items: center; border-radius: 6px; }
  .dk-cell:hover .pct { color: var(--light); }
  .dk-batt { position: relative; display: block; width: 112px; height: 30px; border-radius: 6px; padding: 3px; background: linear-gradient(180deg, #E3C08A, #9B7444 55%, #6E5030); box-shadow: -5px 7px 9px rgba(0,0,0,.45); }
  .dk-batt::after { content: ""; position: absolute; right: -5px; top: 9px; width: 5px; height: 12px; border-radius: 0 3px 3px 0; background: linear-gradient(180deg, #D9B680, #7c5a35); }
  .dk-batt .well { position: relative; display: block; height: 100%; border-radius: 3.5px; background: #120d0a; overflow: hidden; }
  .dk-batt .fill { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 2px 0 0 2px; }
  .dk-batt .fill.low { background: linear-gradient(180deg, #F0A18F, #C8604B); }
  .dk-batt .fill.mid { background: linear-gradient(180deg, #F6D184, #D39A35); }
  .dk-batt .fill.high { background: linear-gradient(180deg, #BFE3A8, #6FA956); }
  .dk-batt .well::after { content: ""; position: absolute; inset: 0; background: linear-gradient(90deg, transparent calc(25% - 1px), #120d0a calc(25% - 1px) 25%, transparent 25% calc(50% - 1px), #120d0a calc(50% - 1px) 50%, transparent 50% calc(75% - 1px), #120d0a calc(75% - 1px) 75%, transparent 75%), linear-gradient(180deg, rgba(255,255,255,.22), transparent 45%); }
  .dk-cell .pct { font-weight: 500; font-size: 21px; font-variant-numeric: tabular-nums; }
  .dk-cell .day { font: italic 400 12.5px var(--font-prose); color: var(--muted); text-align: right; white-space: nowrap; }
  .dk-cell .nm { grid-column: 1 / -1; font-size: 13.5px; color: var(--muted); }
  .dk-cell .nm b { font-weight: 500; color: #E6D8C3; margin-right: 6px; }
  @media (max-height: 820px) { .dk-rows li:nth-child(n+9) { display: none; } }
  @media (max-height: 760px) { .dk-rows li:nth-child(n+8) { display: none; } }
  @media (max-height: 700px) { .dk-rows li:nth-child(n+7) { display: none; } }
  @media (max-width: 1299px) { .dk-pen, .dk-say { display: none; } .dk-scene { grid-template-columns: minmax(0, var(--sheet)) 0 288px; padding: 0 30px; } .dk-lamp { left: calc(30px + var(--sheet) - 52px); } }
  @media (max-width: 1100px) { .dk-scene { grid-template-columns: minmax(0, var(--sheet)) 0 minmax(0, 240px); gap: 20px; } }
  @media (max-width: 768px) {
    /* overflow stays hidden on a phone: the light pool is 1280px wide and would make the page scroll sideways */
    .dk { flex: none; min-height: 0; overflow: hidden; padding: 150px 0 40px; }
    .dk-scene { position: relative; top: auto; transform: none; grid-template-columns: minmax(0, 1fr); padding: 0 14px; gap: 26px; }
    .dk-gap { display: none; }
    .dk-pool { left: -300px; top: -200px; }
    .dk-lamp { left: auto; right: 4px; top: -104px; width: 232px; height: 124px; }
    .dk-say { display: block; left: 16px; top: -64px; }
    .dk-sheet { padding: 0 14px var(--lh) 46px; transform: none; }
    .dk-aside { padding-top: 0; }
    .dk-rows li { display: block !important; }
  }

  /* An .html file gets the whole window under one slim bar */
  body[data-kind="html"] .sidebar, body[data-kind="html"] > .main > .breadcrumb,
  body[data-kind="html"] .call-launcher { display: none; }
  .htmlfull { display: flex; flex-direction: column; height: 100vh; min-height: 0; }
  .htmlfull-bar { display: flex; align-items: center; gap: 14px; padding: 7px 14px; border-bottom: 1px solid var(--border);
    font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: var(--text-secondary); flex: none; }
  .htmlfull-bar .back { color: var(--accent); white-space: nowrap; }
  .htmlfull-bar .name { color: var(--text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  .htmlfull-bar .tools { margin-left: auto; display: flex; gap: 8px; flex: none; }
  .htmlfull-bar .tools a, .htmlfull-bar .tools button { font-family: 'JetBrains Mono', monospace; font-size: 12px; padding: 5px 12px;
    border: 1px solid var(--border); border-radius: 6px; background: transparent; color: var(--text-primary); cursor: pointer; text-decoration: none; }
  .htmlfull-bar .tools a:hover, .htmlfull-bar .tools button:hover { border-color: var(--accent); color: var(--accent); }
  .htmlfull-bar .tools button.on { background: var(--accent); color: var(--bg-primary); border-color: var(--accent); }
  .htmlfull iframe { flex: 1; width: 100%; border: 0; background: #fff; display: block; min-height: 0; }
  .htmlfull #html-code-view { flex: 1; overflow: auto; padding: 16px 24px; min-height: 0; }
  @media (max-width: 768px) { .htmlfull-bar { padding-left: 60px; min-height: 60px; } .htmlfull-bar .tools a, .htmlfull-bar .tools button { padding: 9px 10px; } }
  .media-player { margin-top: 14px; }
  .media-player video { display: block; width: 100%; max-height: calc(100vh - 190px); background: #000; border-radius: 6px; }
  .media-player audio { display: block; width: 100%; max-width: 720px; }
  .health-detail > summary { cursor: pointer; list-style: none; }
  .health-detail > summary::-webkit-details-marker { display: none; }
  .health-detail > summary::before { content: "\\25B8"; display: inline-block; width: 1.3em; }
  .health-detail[open] > summary::before { content: "\\25BE"; }
  .file-content { padding: 24px 40px; flex: 1; }
  .file-content .filename {
    font-size: 13px; color: var(--text-secondary); margin-bottom: 16px;
    padding-bottom: 8px; border-bottom: 1px solid var(--border-subtle);
  }

  /* Markdown rendering */
  .markdown-body {
    max-width: 720px; line-height: 1.75; font-size: 16px;
    font-family: var(--font-prose);
  }
  .markdown-body h1 {
    font-size: 28px; font-weight: 700; line-height: 1.3;
    margin: 24px 0 12px; padding-bottom: 8px; border-bottom: 1px solid var(--border-subtle);
    font-family: var(--font-prose);
  }
  .markdown-body h2 {
    font-size: 22px; font-weight: 700; line-height: 1.35;
    margin: 20px 0 10px; padding-bottom: 6px; border-bottom: 1px solid var(--border-subtle);
    font-family: var(--font-prose);
  }
  .markdown-body h3 { font-size: 18px; font-weight: 700; margin: 16px 0 8px; font-family: var(--font-prose); }
  .markdown-body p { margin: 10px 0; }
  .markdown-body ul, .markdown-body ol { margin: 10px 0; padding-left: 24px; }
  .markdown-body li { margin: 4px 0; }
  .markdown-body code {
    background: var(--bg-surface); padding: 2px 6px; border-radius: 4px;
    font-family: var(--font-mono); font-size: 0.85em;
  }
  /* The <pre> is the horizontal scroller, not the <code> inside it. The two
     background layers are a scroll hint: the dark fade is pinned to the box's
     right edge, and the bg-coloured layer scrolls WITH the content so it only
     covers the fade once you've reached the end. No JS, no measuring. */
  .markdown-body pre {
    background-color: var(--bg-sidebar);
    background-image:
      linear-gradient(to left, var(--bg-sidebar), rgba(26,22,20,0) 100%),
      linear-gradient(to left, rgba(0,0,0,0.55), rgba(0,0,0,0) 100%);
    background-repeat: no-repeat;
    background-position: right center, right center;
    background-size: 26px 100%, 30px 100%;
    background-attachment: local, scroll;
    border: 1px solid var(--border-subtle); border-radius: 6px;
    padding: 16px; overflow-x: auto; margin: 12px 0;
  }
  .markdown-body pre::-webkit-scrollbar { height: 8px; }
  .markdown-body pre::-webkit-scrollbar-track { background: transparent; }
  .markdown-body pre::-webkit-scrollbar-thumb {
    background: var(--border); border-radius: 4px;
  }
  .markdown-body pre::-webkit-scrollbar-thumb:hover { background: var(--text-tertiary); }
  .markdown-body pre code {
    background: none; padding: 0;
    display: block; overflow-x: visible; white-space: pre;
    font-family: var(--font-mono); font-size: 13px; line-height: 1.5;
  }
  .markdown-body blockquote {
    border-left: 3px solid var(--accent); padding-left: 16px;
    color: var(--text-secondary); margin: 10px 0;
    font-style: italic; font-size: 15px; line-height: 1.7;
  }
  .markdown-body table {
    border-collapse: collapse; margin: 12px 0;
    /* Own scroller: a wide table scrolls itself instead of widening .main.
       width:max-content keeps the shrink-to-fit that display:table gave. */
    display: block; width: max-content; max-width: 100%; overflow-x: auto;
  }
  .markdown-body th, .markdown-body td {
    border: 1px solid var(--border); padding: 8px 12px; text-align: left;
  }
  .markdown-body th { background: var(--bg-surface); }
  .markdown-body strong { color: var(--text-primary); }
  .markdown-body hr { border: none; border-top: 1px solid var(--border-subtle); margin: 20px 0; }
  .markdown-body img { max-width: 100%; border-radius: 6px; }
  .markdown-body a { color: var(--accent); }
  .markdown-body a:hover { color: var(--accent-hover); }
  /* GFM task lists: the bullet is redundant next to a checkbox */
  .markdown-body li:has(> input[type=checkbox]) { list-style: none; margin-left: -20px; }
  .markdown-body li > input[type=checkbox] {
    margin-right: 8px; accent-color: var(--accent); vertical-align: middle;
  }

  /* YAML frontmatter — folded into a quiet metadata drawer above the prose */
  .fm-block {
    background: var(--bg-surface); border: 1px solid var(--border-subtle);
    border-radius: 6px; margin: 0 0 18px;
    font-family: var(--font-mono); font-size: 12px;
  }
  .fm-block > summary {
    cursor: pointer; list-style: none; padding: 7px 12px;
    color: var(--text-tertiary); white-space: nowrap;
    overflow: hidden; text-overflow: ellipsis;
  }
  .fm-block > summary::-webkit-details-marker { display: none; }
  .fm-block > summary::before { content: '\\25B8  '; color: var(--text-tertiary); }
  .fm-block[open] > summary::before { content: '\\25BE  '; }
  .fm-block > summary:hover { color: var(--text-secondary); }
  .fm-rows { padding: 6px 12px 10px; border-top: 1px solid var(--border-subtle); }
  .fm-row { display: flex; gap: 10px; padding: 2px 0; line-height: 1.6; }
  .fm-key { color: var(--accent); flex: 0 0 auto; min-width: 96px; }
  .fm-val { color: var(--text-secondary); word-break: break-word; white-space: pre-wrap; }
  .fm-raw { color: var(--text-tertiary); white-space: pre-wrap; line-height: 1.6; padding: 2px 0; }

  /* Code file rendering */
  .code-body pre {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-radius: 6px;
    padding: 16px; overflow-x: auto; font-size: 13px; line-height: 1.5;
    font-family: var(--font-mono);
  }

  /* Edit mode */
  .edit-bar {
    display: flex; align-items: center; gap: 12px; margin-bottom: 16px;
  }
  .edit-bar button {
    padding: 6px 16px; border-radius: 6px; border: 1px solid var(--border);
    font-size: 13px; cursor: pointer; font-family: var(--font-mono);
    transition: background 150ms ease;
  }
  .btn-edit {
    background: var(--accent); color: var(--bg-primary); border-color: var(--accent);
  }
  .btn-edit:hover { background: var(--accent-hover); }
  .btn-download {
    display: inline-block; text-decoration: none; margin-left: auto;
    padding: 6px 16px; border-radius: 6px; border: 1px solid var(--border);
    font-size: 13px; font-family: var(--font-mono); color: var(--text-secondary);
    background: transparent; transition: background 150ms ease, color 150ms ease;
  }
  .btn-download:hover { color: var(--text-primary); border-color: var(--text-secondary); }
  .btn-download + .btn-edit { margin-left: 0; }
  .btn-save {
    background: var(--accent); color: var(--bg-primary); border-color: var(--accent);
  }
  .btn-save:hover { background: var(--accent-hover); }
  .btn-cancel {
    background: var(--bg-surface); color: var(--text-primary);
  }
  .btn-cancel:hover { background: var(--bg-elevated); }
  #edit-area { display: flex; flex-direction: column; height: calc(100vh - 120px); }
  #cm-editor { border: 1px solid var(--border); border-radius: 6px; overflow: hidden; flex: 1; min-height: 0; }
  #cm-editor .CodeMirror {
    height: 100%; background: var(--bg-sidebar); color: var(--text-primary);
    font-family: var(--font-mono); font-size: 14px; line-height: 1.6;
  }
  #cm-editor .CodeMirror-gutters {
    background: var(--bg-sidebar); border-right: 1px solid var(--border-subtle);
    color: var(--text-tertiary);
  }
  #cm-editor .CodeMirror-linenumber { color: var(--text-tertiary); font-size: 12px; }
  #cm-editor .CodeMirror-activeline-background { background: rgba(212, 165, 116, 0.05); }
  #cm-editor .CodeMirror-activeline-gutter .CodeMirror-linenumber { color: var(--accent); }
  #cm-editor .CodeMirror-selected { background: rgba(212, 165, 116, 0.15) !important; }
  #cm-editor .CodeMirror-focused .CodeMirror-selected { background: rgba(212, 165, 116, 0.2) !important; }
  #cm-editor .CodeMirror-cursor { border-left-color: var(--accent); }
  #cm-editor .CodeMirror-matchingbracket { color: var(--accent) !important; text-decoration: underline; }
  /* Editor token palette — warm dark, mirrors the hljs overrides used by the viewer.
     CodeMirror's default theme is designed for white paper (blue/purple/red) and is unreadable here,
     so every token class it emits gets an explicit colour. Rule of the house: no blue anywhere. */
  #cm-editor .CodeMirror-line, #cm-editor .cm-variable, #cm-editor .cm-variable-2, #cm-editor .cm-variable-3,
  #cm-editor .cm-def, #cm-editor .cm-property, #cm-editor .cm-punctuation { color: var(--text-primary); }
  #cm-editor .cm-header { color: var(--accent); font-weight: 700; }
  #cm-editor .cm-header-1 { font-size: 1.3em; }
  #cm-editor .cm-header-2 { font-size: 1.15em; }
  #cm-editor .cm-header-3 { font-size: 1.05em; }
  #cm-editor .cm-strong { color: var(--text-primary); font-weight: 700; }
  #cm-editor .cm-em { color: var(--text-primary); font-style: italic; }
  #cm-editor .cm-link { color: var(--accent); }
  #cm-editor .cm-url { color: var(--text-secondary); text-decoration: underline; text-decoration-color: var(--border); }
  #cm-editor .cm-comment { color: var(--text-tertiary); font-style: italic; }
  #cm-editor .cm-quote { color: var(--text-secondary); font-style: italic; }
  #cm-editor .cm-formatting { color: var(--text-tertiary); font-weight: 400; }
  #cm-editor .cm-formatting-header { color: var(--accent); opacity: .55; }
  #cm-editor .cm-formatting-list { color: var(--accent); }
  #cm-editor .cm-formatting-code, #cm-editor .cm-formatting-code-block { color: var(--text-tertiary); }
  #cm-editor .cm-hr { color: var(--text-tertiary); }
  #cm-editor .cm-keyword { color: var(--accent); }
  #cm-editor .cm-string { color: #A3BE8C; }
  #cm-editor .cm-string-2 { color: #D8B48C; }
  #cm-editor .cm-number, #cm-editor .cm-atom { color: #D08770; }
  #cm-editor .cm-builtin, #cm-editor .cm-type { color: #EBCB8B; }
  #cm-editor .cm-attribute, #cm-editor .cm-qualifier { color: #EBCB8B; }
  #cm-editor .cm-tag { color: var(--accent); }
  #cm-editor .cm-bracket, #cm-editor .cm-operator { color: var(--text-secondary); }
  #cm-editor .cm-meta { color: var(--text-tertiary); }
  #cm-editor .cm-error { color: #DE7452; background: transparent; }
  #cm-editor .cm-invalidchar { color: #DE7452; }
  /* inline `code` in markdown: same treatment as the viewer's code spans */
  #cm-editor .cm-comment.cm-m-markdown:not(.cm-formatting) { color: #D8B48C; font-style: normal; }
  /* YAML frontmatter (yaml-frontmatter mode): keys in accent, values plain */
  #cm-editor .cm-m-yaml.cm-atom { color: var(--accent); }
  #cm-editor .cm-m-yaml.cm-string, #cm-editor .cm-m-yaml.cm-number { color: var(--text-primary); }
  #cm-editor .cm-m-yaml.cm-meta { color: var(--text-tertiary); }
  #cm-editor .CodeMirror-dialog { background: var(--bg-surface); border-bottom: 1px solid var(--border); color: var(--text-primary); padding: 4px 8px; }
  #cm-editor .CodeMirror-dialog input { background: var(--bg-sidebar); color: var(--text-primary); border: 1px solid var(--border); border-radius: 4px; padding: 2px 6px; font-family: var(--font-mono); }
  .save-status {
    font-size: 13px; color: var(--status-green); display: none;
  }

  /* ============================================================
     Inline comments — margin rail (Study aesthetic, Docs interaction)
     Desktop: cards live in a rail beside the 720px prose column, parked
     next to their anchor. Mobile (<=900px): numbered markers + bottom sheet.
     ============================================================ */

  /* layout: prose column + rail */
  .md-page { display: flex; gap: 36px; align-items: flex-start; }
  /* Prose yields width before the row can overflow; it never grows past 720. */
  .md-page > .markdown-body { flex: 0 1 720px; min-width: 480px; max-width: 720px; }
  .comment-rail {
    flex: 1 1 auto; min-width: 200px; max-width: 340px; position: relative;
    border-left: 1px solid var(--border-subtle); padding-left: 24px;
    font-family: var(--font-prose);
  }
  .comment-rail.empty { border-left-color: transparent; }
  /* Editing: the editor takes the prose column's place, beside the same rail. */
  .md-page > #edit-area { flex: 1 1 auto; min-width: 0; }

  /* Markdown pages can carry a fixed .nav-rail outline pinned to the viewport
     edge. Three columns — prose | margin notes | spine — only genuinely fit at
     1440px and up, so that is the only place the gutter is reserved. Below it
     the outline yields rather than being painted over: an index is a
     convenience, the margin notes are the work. A doc with no comments keeps
     its outline at every width, because nothing is competing for the space. */
  @media (min-width: 1440px) {
    /* the spine is an index, not a reading column, so it gives up width here:
       150px vs the conversation minimap's 200px */
    body.has-outline.has-comments .nav-rail { width: 150px; }
    body.has-outline.has-comments .file-content { padding-right: 182px; }
    /* the outline is hidden while editing, so there is nothing to make room for */
    body.editing.has-outline.has-comments .file-content { padding-right: 40px; }
    body.has-outline.has-comments .md-page { gap: 28px; }
  }
  @media (max-width: 1439px) {
    body.has-outline.has-comments .nav-rail { display: none; }
  }

  /* anchors in the prose */
  .comment-highlight {
    border-bottom: 1.5px dotted var(--accent);
    cursor: pointer;
    background: transparent;
    color: inherit;
    border-radius: 0;
    transition: background 150ms ease, border-bottom-color 150ms ease;
  }
  .comment-highlight.warm {
    background: rgba(212, 165, 116, 0.14);
    border-bottom-color: var(--accent-hover);
  }
  .comment-highlight.resolved { border-bottom-color: var(--text-tertiary); opacity: 0.5; }
  /* the live selection, while its composer is open */
  .comment-highlight.pending {
    background: rgba(212, 165, 116, 0.20);
    border-bottom: 1.5px solid var(--accent);
    cursor: default;
  }

  /* rail cards */
  .cmt-card {
    position: absolute; left: 24px; right: 0;
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-left: 2px solid var(--border);
    border-radius: 6px;
    padding: 13px 14px 11px;
    transition: border-color 150ms ease, background 150ms ease, margin 150ms ease;
  }
  .cmt-card .who {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-secondary);
    display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 7px;
  }
  .cmt-card .when { color: var(--text-tertiary); }
  .cmt-card .body { font-size: 14px; line-height: 1.6; color: var(--text-primary); white-space: pre-wrap; }
  .cmt-card .quote {
    font-size: 13px; font-style: italic; color: var(--text-secondary);
    border-left: 2px solid var(--border); padding-left: 10px; margin: 9px 0 0;
  }
  .cmt-card .foot {
    margin-top: 10px; padding-top: 9px; border-top: 1px solid var(--border-subtle);
    font-family: var(--font-mono); font-size: 11px;
    display: flex; gap: 16px; align-items: center;
  }
  .cmt-card .foot a { color: var(--text-tertiary); text-decoration: none; cursor: pointer; }
  .cmt-card .foot a:hover { color: var(--accent); }
  .cmt-card .foot a.danger:hover { color: #f85149; }
  /* replies: a thread under the comment, indented by a rule on the left */
  .cmt-replies { margin-top: 10px; border-left: 2px solid var(--border-subtle); padding-left: 10px; }
  .cmt-reply + .cmt-reply { margin-top: 10px; }
  .cmt-reply .who { margin-bottom: 3px; }
  .cmt-reply .body { font-size: 13.5px; }
  .cmt-reply .del { color: var(--text-tertiary); cursor: pointer; text-decoration: none; opacity: 0; transition: opacity 120ms ease; }
  .cmt-reply:hover .del, .cmt-sheet .cmt-reply .del { opacity: 1; }
  .cmt-reply .del:hover { color: #f85149; }
  .cmt-replybox { margin-top: 10px; }
  .cmt-card .cmt-replybox textarea {
    width: 100%; box-sizing: border-box; min-height: 52px; max-height: 60vh; resize: vertical;
    overflow-y: auto; background: var(--bg-sidebar); color: var(--text-primary);
    border: 1px solid var(--accent); border-radius: 4px; padding: 7px 9px;
    font-family: var(--font-prose); font-size: 13.5px; line-height: 1.5; outline: none;
  }
  .cmt-replybox textarea::placeholder { color: var(--text-tertiary); }
  .cmt-sheet .cmt-replies { margin-top: 14px; }
  .cmt-sheet .cmt-replybox textarea { min-height: 56px; }

  /* warm = linked hover, both directions; active also leans toward the text */
  .cmt-card.warm {
    border-color: var(--border);
    border-left-color: var(--accent);
    background: var(--bg-elevated);
  }
  .cmt-card.active { margin-left: -14px; margin-right: 14px; }

  /* composer */
  .cmt-card.composer {
    border-left-color: var(--accent);
    background: var(--bg-elevated);
    border-color: var(--border);
    margin-left: -14px; margin-right: 14px;
  }
  .cmt-card.composer textarea {
    width: 100%; box-sizing: border-box; min-height: 74px; max-height: 60vh; resize: vertical;
    overflow-y: auto;   /* autoGrow() sets the height; past 60vh it scrolls */
    background: var(--bg-sidebar); color: var(--text-primary);
    border: 1px solid var(--accent); border-radius: 4px; padding: 8px 9px;
    font-family: var(--font-prose); font-size: 14px; line-height: 1.5;
    outline: none;
  }
  .cmt-card.composer textarea::placeholder { color: var(--text-tertiary); }
  .cmt-card .btns { display: flex; gap: 8px; justify-content: flex-end; margin-top: 10px; }
  .cmt-btn {
    font-family: var(--font-mono); font-size: 12px; padding: 5px 12px; border-radius: 4px;
    border: 1px solid var(--border); cursor: pointer; background: var(--bg-elevated);
    color: var(--text-primary);
  }
  .cmt-btn:hover { background: var(--bg-surface); }
  .cmt-btn.primary { background: var(--accent); border-color: var(--accent); color: var(--bg-primary); }
  .cmt-btn.primary:hover { background: var(--accent-hover); }

  /* author picker (asked once per browser, no auth exists) */
  .cmt-who-pick {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary);
    display: flex; align-items: center; gap: 8px; margin-bottom: 9px;
  }
  .cmt-who-pick .cmt-btn { padding: 3px 10px; font-size: 11px; }

  /* rail sections: orphans + resolved */
  .cmt-section { position: absolute; left: 24px; right: 0; }
  .cmt-section .hd {
    font-family: var(--font-mono); font-size: 10px; letter-spacing: .12em;
    text-transform: uppercase; color: var(--ember); margin-bottom: 9px;
    display: flex; align-items: center; gap: 8px;
  }
  .cmt-section .hd::after { content: ''; flex: 1; height: 1px; background: var(--border-subtle); }
  .cmt-section.quiet .hd { color: var(--text-tertiary); }
  .cmt-card.orphan { position: static; border-left-color: var(--ember); margin-bottom: 10px; }
  .cmt-card.orphan .quote { border-left-color: #6B4A3E; color: var(--text-tertiary); }
  .cmt-tag {
    display: inline-block; font-family: var(--font-mono); font-size: 9px;
    letter-spacing: .06em; text-transform: uppercase; color: var(--ember);
    border: 1px solid var(--ember); border-radius: 3px; padding: 1px 5px; margin-bottom: 7px;
  }
  .cmt-card.resolved {
    position: static; opacity: .42; border-left-color: var(--border-subtle);
    background: transparent; padding: 10px 14px 9px; margin-bottom: 4px;
  }
  .cmt-card.resolved:hover { opacity: .85; background: var(--bg-surface); }
  .cmt-card.resolved .body { font-size: 13px; color: var(--text-secondary); }
  .cmt-check { color: var(--status-green); font-family: var(--font-mono); font-size: 11px; }

  /* count badge in the edit bar */
  .comment-badge {
    font-family: var(--font-mono);
    font-size: 12px;
    color: var(--accent);
    cursor: pointer;
    padding: 4px 8px;
    border-radius: 4px;
    border: 1px solid var(--border);
    background: transparent;
    transition: background 150ms ease;
  }
  .comment-badge:hover { background: var(--bg-elevated); color: var(--accent-hover); }

  /* ---------- mobile: markers + bottom sheet ---------- */
  .cmt-marker {
    display: none;
    vertical-align: super;
    font-family: var(--font-mono); font-size: 9px; line-height: 15px;
    width: 15px; height: 15px; text-align: center; border-radius: 50%;
    background: var(--accent); color: var(--bg-primary); margin-left: 3px;
    cursor: pointer; user-select: none;
  }
  .cmt-marker.done { background: var(--bg-elevated); color: var(--text-secondary); box-shadow: inset 0 0 0 1px var(--border); }

  .cmt-bottomstack {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 180;
    display: none;
  }
  .cmt-sheet {
    background: var(--bg-surface);
    border-top: 1px solid var(--border);
    border-radius: 16px 16px 0 0;
    padding: 10px 18px 22px;
    max-height: 68vh; overflow-y: auto;
    box-shadow: 0 -6px 24px rgba(0,0,0,.45);
  }
  .cmt-sheet .grip {
    width: 38px; height: 4px; border-radius: 2px; background: var(--border);
    margin: 0 auto 14px;
  }
  .cmt-sheet .who {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-secondary);
    display: flex; justify-content: space-between; margin-bottom: 8px;
  }
  .cmt-sheet .who .when { color: var(--text-tertiary); }
  .cmt-sheet .quote {
    font-size: 13px; font-style: italic; color: var(--text-secondary);
    border-left: 2px solid var(--accent); padding-left: 11px; margin: 0 0 13px;
  }
  .cmt-sheet .body { font-size: 15px; line-height: 1.6; white-space: pre-wrap; }
  .cmt-sheet .acts {
    margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border-subtle);
    display: flex; gap: 22px; align-items: center;
    font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary);
  }
  .cmt-sheet .acts a { color: var(--text-tertiary); text-decoration: none; cursor: pointer; }
  .cmt-sheet .acts a:hover { color: var(--accent); }
  .cmt-sheet .nav { margin-left: auto; display: flex; gap: 12px; align-items: center; color: var(--text-tertiary); }
  .cmt-sheet .nav span { cursor: pointer; }
  .cmt-sheet textarea {
    width: 100%; box-sizing: border-box; min-height: 78px; max-height: 40vh; overflow-y: auto; resize: none;
    background: var(--bg-sidebar); color: var(--text-primary);
    border: 1px solid var(--accent); border-radius: 6px; padding: 10px 11px;
    font-family: var(--font-prose); font-size: 15px; line-height: 1.5; outline: none;
  }
  .cmt-sheet .btns { display: flex; gap: 10px; justify-content: flex-end; margin-top: 12px; }
  .cmt-sheet .cmt-btn { font-size: 13px; padding: 8px 16px; }

  .cmt-chip {
    margin: 0 auto 12px; width: max-content;
    display: flex; align-items: center; gap: 8px;
    background: var(--bg-elevated); border: 1px solid var(--ember);
    color: var(--ember); border-radius: 18px; padding: 7px 15px;
    font-family: var(--font-mono); font-size: 11.5px; white-space: nowrap;
    cursor: pointer;
  }
  .cmt-chip .n {
    background: var(--ember); color: var(--bg-primary); border-radius: 9px;
    padding: 0 6px; font-size: 10px; line-height: 15px;
  }

  /* Selecting text offers a quiet comment mark beside the selection. Clicking it
     opens the composer — selecting to read or copy leaves no residue. Same mark
     on both platforms; only its size and placement change on touch. */
  .cmt-addmark {
    position: fixed; display: none; z-index: 190;
    width: 26px; height: 26px; padding: 4px; margin: 0;
    background: var(--bg-surface); border: 1px solid var(--border);
    border-radius: 5px; color: var(--text-secondary); cursor: pointer;
    line-height: 0;
    -webkit-appearance: none; appearance: none;   /* it's a <button> */
    touch-action: manipulation;                   /* no 300ms tap delay on iOS */
    transition: color 150ms ease, border-color 150ms ease, background 150ms ease;
  }
  .cmt-addmark:hover {
    color: var(--accent); border-color: var(--accent); background: var(--bg-elevated);
  }
  .cmt-addmark svg { display: block; width: 100%; height: 100%; }
  /* Touch: a 44px target (Apple's minimum), and loud enough to read as tappable
     next to iOS's own selection callout. */
  .cmt-addmark.touch {
    width: 44px; height: 44px; padding: 10px; border-radius: 22px;
    background: var(--bg-elevated); border-color: var(--accent); color: var(--accent);
    box-shadow: 0 2px 12px rgba(0,0,0,.45);
  }

  @media (max-width: 900px) {
    .md-page { display: block; }
    .md-page > .markdown-body { flex: none; width: auto; min-width: 0; max-width: 100%; }
    .comment-rail { display: none; }
    .cmt-marker { display: inline-block; }
  }


  /* ---- Scheduled tasks: THE ORRERY ---- */
  /* Tasks: a plain list first, the dial behind a tab */
  .tasks-head { display: flex; align-items: center; gap: 20px; padding: 6px 44px 10px; }
  .tasks-head h1 { font-family: var(--font-prose); font-size: 26px; font-weight: 700; color: var(--text-primary); margin: 0; }
  .tasks-tabs { margin-left: auto; display: flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .tasks-tabs button { font-family: 'JetBrains Mono', monospace; font-size: 12px; padding: 6px 14px; border: 0; background: transparent; color: var(--text-secondary); cursor: pointer; }
  .tasks-tabs button.on { background: var(--accent); color: var(--bg-primary); }
  .tasks-list { max-width: 980px; padding: 0 44px 80px; }
  .tl-verdict { font-family: 'JetBrains Mono', monospace; font-size: 13px; color: var(--text-secondary); margin: 2px 0 6px; }
  .tl-verdict b { font-weight: 600; color: var(--text-primary); margin-right: 10px; }
  .tl-verdict b.bad { color: #E8927C; } .tl-verdict b.good { color: var(--status-green); }
  .tl-h { font-family: var(--font-prose); font-size: 18px; font-weight: 600; color: var(--text-primary); margin: 30px 0 4px; }
  .tl-row { display: grid; grid-template-columns: 14px minmax(0, 1fr); gap: 12px; align-items: baseline; padding: 11px 4px; border-bottom: 1px solid var(--border-subtle); }
  .tl-row.next { grid-template-columns: 110px minmax(0, 1fr) max-content; }
  .tl-row.cols { grid-template-columns: minmax(0, 1.4fr) minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 1fr); }
  .tl-name { font-family: var(--font-prose); font-size: 16px; color: var(--text-primary); }
  .tl-name:hover { color: var(--accent); }
  .tl-note { font-family: 'JetBrains Mono', monospace; font-size: 12px; color: var(--text-tertiary); margin-left: 12px; }
  .tl-row.cols .tl-note { margin-left: 0; }
  .tl-time { font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: var(--accent); }
  .tl-in { font-family: 'JetBrains Mono', monospace; font-size: 12px; color: var(--text-secondary); }
  .tl-dot { width: 8px; height: 8px; border-radius: 50%; border: 1.5px solid var(--text-tertiary); display: inline-block; }
  .tl-dot.bad { background: #E8644A; border-color: #E8644A; } .tl-dot.good { background: var(--status-green); border-color: var(--status-green); }
  .tl-groups { margin-top: 34px; }
  .tl-group { border-top: 1px solid var(--border-subtle); }
  .tl-group > summary { cursor: pointer; list-style: none; padding: 12px 4px; font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: var(--text-secondary); }
  .tl-group > summary::-webkit-details-marker { display: none; }
  .tl-group > summary::before { content: "\\25B8"; display: inline-block; width: 1.4em; color: var(--text-tertiary); }
  .tl-group[open] > summary::before { content: "\\25BE"; }
  .tl-group > summary span { color: var(--text-tertiary); }
  .tl-group .tl-list { padding: 0 0 14px 20px; }
  .tasks-day .orrery-stage { height: calc(100vh - 45px - 52px); }
  @media (max-width: 768px) {
    .tasks-head { padding: 6px 16px 10px; } .tasks-list { padding: 0 16px 80px; }
    .tl-row.cols { grid-template-columns: 1fr; gap: 2px; } .tl-row.next { grid-template-columns: 76px minmax(0, 1fr); } .tl-row.next .tl-in { grid-column: 2; }
    .tl-note { display: block; margin-left: 0; margin-top: 2px; }
    .tasks-day .orrery-stage { height: auto; }
  }
  .orrery-stage {
    display: flex; height: calc(100vh - 45px); min-height: 620px;
    background: radial-gradient(1150px 850px at 36% 44%, #221B1C 0%, #171314 60%, #0F0D0E 100%);
    --brass: var(--accent); --brass-dim: #8F7350; --brass-faint: rgba(212,165,116,.28);
    --bone: var(--text-primary); --bone-dim: #A29B90;
    --ember: #DE7452; --ember-dim: #A5624C;
    --held-gray: #98938B;
    --night-hair: rgba(212,165,116,.16);
  }
  .orrery-dialwrap {
    position: relative; flex: 1 1 auto; min-width: 0;
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }
  .orrery-dialwrap svg {
    width: min(100%, calc(100vh - 70px)); max-width: 980px; height: auto; display: block;
  }
  /* dial engraving */
  #orrery text { font-family: var(--font-mono); fill: var(--bone-dim); }
  #orrery .hourlab { font-size: 11px; letter-spacing: .14em; fill: var(--bone-dim); }
  #orrery .hourlab.major { fill: var(--brass); font-size: 12px; }
  #orrery .cardinal {
    font-family: 'Fraunces', var(--font-prose); font-size: 11px; letter-spacing: .5em;
    fill: rgba(231,229,228,.32); font-style: italic;
  }
  #orrery .orbit { fill: none; stroke: var(--brass); stroke-width: .6; opacity: .06; }
  #orrery .orbit-near { fill: none; stroke: var(--brass); stroke-width: .8; opacity: .28; }
  #orrery .orbit-silent { fill: none; stroke: var(--ember); stroke-width: .7; opacity: .22; stroke-dasharray: 2 5; }
  #orrery .tail1 { fill: none; stroke: var(--brass); stroke-width: 2.2; opacity: .30; stroke-linecap: round; }
  #orrery .tail2 { fill: none; stroke: var(--brass); stroke-width: 1; opacity: .14; stroke-linecap: round; }
  #orrery .joblab {
    font-size: 13px; letter-spacing: .05em; fill: #CFC8BC; pointer-events: none;
    opacity: 0; transition: opacity .15s ease, fill .2s;
    paint-order: stroke; stroke: rgba(20,16,17,.85); stroke-width: 3.5px;
  }
  /* only the body (its hit circle) should reveal a label — not the orbit ring,
     tail, or the invisible label box */
  #orrery .orbit, #orrery .orbit-silent, #orrery .orbit-near,
  #orrery .tail1, #orrery .tail2, #orrery .silentleader { pointer-events: none; }
  #orrery .joblab .t { fill: var(--accent-hover); }
  #orrery .job:hover .joblab, #orrery .job.sel .joblab { opacity: 1; }
  #orrery .job:hover .joblab { fill: var(--bone); }
  #orrery .job.silent .joblab { fill: var(--ember); }
  #orrery .job.silent:hover .joblab { fill: #ECA184; }
  #orrery .job.held .joblab { fill: var(--held-gray); font-style: italic; }
  #orrery .job.sel .joblab { fill: var(--bone); }
  #orrery .body-past { fill: var(--accent-hover); stroke: rgba(231,229,228,.85); stroke-width: .8; cursor: pointer; }
  #orrery .body-future { fill: #171314; stroke: var(--accent-hover); stroke-width: 1.5; cursor: pointer; }
  #orrery .body-ghost { fill: none; stroke: var(--brass-dim); stroke-width: 1; stroke-dasharray: 2 2.5; cursor: pointer; }
  #orrery .body-silent { fill: none; stroke: var(--ember); stroke-width: 1.6; cursor: pointer; }
  #orrery .body-held { fill: none; stroke: var(--held-gray); stroke-width: 1.2; cursor: pointer; }
  #orrery .hit { fill: transparent; cursor: pointer; }
  #orrery .silentleader { stroke: var(--ember); stroke-width: .6; opacity: .5; stroke-dasharray: 1.5 3; }
  #orrery .star { fill: var(--brass); opacity: .9; }
  #orrery .star.dead { fill: none; stroke: var(--ember); stroke-width: 1; opacity: .9; }
  #orrery .star-pulse { animation: pulse 4.2s ease-in-out infinite; }
  #orrery .svclab { font-size: 8.5px; letter-spacing: .06em; fill: var(--bone-dim); pointer-events: none; opacity: 0; transition: opacity .15s ease; }
  #orrery .svc:hover .svclab { opacity: 1; }
  #orrery .svclab tspan.up { fill: var(--status-green); opacity: .75; font-size: 8px; }
  #orrery .svclab tspan.up.dead { fill: var(--ember); opacity: .95; }
  #orrery .handline { stroke: var(--brass); stroke-width: 1.4; }
  #orrery .handglow { stroke: var(--brass); stroke-width: 5; opacity: .10; }
  #orrery .nowlab { font-size: 10px; fill: var(--brass); letter-spacing: .22em; }
  #orrery .medal-date { font-family: 'Fraunces', var(--font-prose); font-size: 12px; letter-spacing: .3em; fill: var(--bone-dim); }
  #orrery .medal-time { font-family: 'Fraunces', var(--font-prose); font-size: 30px; font-weight: 300; letter-spacing: .1em; fill: var(--bone); }
  #orrery .medal-sub { font-size: 8.5px; letter-spacing: .18em; fill: var(--brass-dim); }
  #orrery .medal-alert { font-size: 8.5px; letter-spacing: .18em; fill: var(--ember); }
  #orrery .medal-alert.calm { fill: var(--status-green); opacity: .7; }
  #orrery.focused .job { opacity: .52; transition: opacity .4s; }
  #orrery.focused .job.sel { opacity: 1; }
  #orrery.focused .skyfield, #orrery.focused .services { opacity: .7; transition: opacity .4s; }
  #orrery .job { transition: opacity .4s; }
  #orrery .reticle { pointer-events: none; }
  #orrery .reticle .r1 { fill: none; stroke: var(--bone); stroke-width: .7; opacity: .8; }
  #orrery .reticle .r2 { fill: none; stroke: var(--brass); stroke-width: .5; opacity: .5; stroke-dasharray: 2 4; }
  #orrery .reticle line { stroke: var(--bone); stroke-width: .8; opacity: .8; }
  #orrery .reticle .spin { transform-box: fill-box; transform-origin: center; animation: orrery-spin 36s linear infinite; }
  @keyframes orrery-spin { to { transform: rotate(360deg); } }

  /* the observer's ledger (right panel) */
  .orrery-panel {
    width: clamp(360px, 30vw, 470px); flex: none; min-height: 0;
    border-left: 1px solid var(--night-hair);
    background: linear-gradient(180deg, #1B1617 0%, #141011 100%);
    display: flex; flex-direction: column; z-index: 4;
    overflow-y: auto;
  }
  .orrery-panel::-webkit-scrollbar { width: 4px; }
  .orrery-panel::-webkit-scrollbar-thumb { background: var(--brass-faint); border-radius: 2px; }
  .orrery-panel header { padding: 24px 28px 16px; border-bottom: 1px solid var(--night-hair); }
  .orrery-panel header .eyebrow {
    font-size: 10.5px; letter-spacing: .32em; color: var(--brass-dim); text-transform: uppercase;
  }
  .orrery-panel header h2 {
    font-family: 'Fraunces', var(--font-prose); font-weight: 400; font-size: 20px;
    letter-spacing: .05em; margin-top: 5px; color: var(--bone);
  }
  .orr-secttl {
    font-size: 10px; letter-spacing: .3em; color: var(--bone-dim);
    text-transform: uppercase; margin-bottom: 9px;
  }
  .orr-secttl .em { color: var(--ember); }
  .orr-cats { display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 28px 4px; }
  .orr-cat {
    font-family: var(--font-mono); font-size: 10px; letter-spacing: .1em; text-transform: uppercase;
    padding: 3px 9px; border: 1px solid var(--border); border-radius: 10px; cursor: pointer;
    color: var(--accent); background: rgba(212,165,116,.07); transition: opacity .15s, color .15s;
    user-select: none;
  }
  .orr-cat:hover { background: rgba(212,165,116,.14); }
  .orr-cat.off { color: var(--text-tertiary); background: transparent; opacity: .55; text-decoration: line-through; }
  .orr-anomalies { padding: 14px 28px 6px; }
  .orr-anom {
    display: flex; gap: 10px; align-items: baseline; padding: 4px 8px; margin: 0 -8px;
    cursor: pointer; border-radius: 2px; transition: background .2s; color: inherit;
  }
  .orr-anom:hover { background: rgba(208,135,112,.08); }
  .orr-anom .dot { width: 6px; height: 6px; border: 1px solid var(--ember); border-radius: 50%; flex: 0 0 6px; position: relative; top: -1px; }
  .orr-anom.first .dot { background: var(--ember); }
  .orr-anom .nm { font-family: var(--font-prose); font-size: 13.5px; color: var(--bone); white-space: nowrap; }
  .orr-anom .note { font-size: 10.5px; color: var(--ember-dim); }
  .orr-anom.first .note { color: var(--ember); }
  .orr-anom.held .dot, .orr-anom.off .dot { border-color: var(--bone-dim); border-style: dashed; }
  .orr-anom.held .nm, .orr-anom.off .nm { color: var(--bone-dim); font-style: italic; }
  .orr-anom.held .note, .orr-anom.off .note { color: var(--bone-dim); }
  .orr-calm { font-family: var(--font-prose); font-style: italic; font-size: 13px; color: var(--bone-dim); padding: 2px 0 4px; }
  .orr-upnext { padding: 10px 28px 14px; border-bottom: 1px solid var(--night-hair); }
  .orr-next { display: flex; gap: 12px; align-items: baseline; padding: 2.5px 0; cursor: pointer; }
  .orr-next:hover .nm { color: var(--bone); }
  .orr-next .tm { font-size: 11px; color: var(--brass); width: 50px; flex: 0 0 50px; letter-spacing: .06em; }
  .orr-next .nm { font-family: var(--font-prose); font-size: 12.5px; color: var(--bone-dim); transition: color .2s; }
  .orr-next .rel { font-size: 10px; color: rgba(162,155,144,.8); margin-left: auto; }
  .orr-quiet { font-family: var(--font-prose); font-style: italic; font-size: 12.5px; color: var(--bone-dim); padding: 4px 0 2px; }
  .orr-focal { flex: 0 0 auto; overflow: visible; display: flex; flex-direction: column; }
  .orr-focalin { flex: 0 0 auto; overflow: visible; padding: 18px 28px 34px; }
  .orr-focalin::-webkit-scrollbar { width: 4px; }
  .orr-focalin::-webkit-scrollbar-thumb { background: var(--brass-faint); border-radius: 2px; }
  .orr-focalin.focusing { animation: orrery-focus .55s ease-out; }
  @keyframes orrery-focus {
    0% { filter: blur(9px); opacity: .15; }
    60% { filter: blur(2px); opacity: .8; }
    100% { filter: blur(0); opacity: 1; }
  }
  .f-eyebrow { font-size: 10px; letter-spacing: .18em; color: var(--brass-dim); }
  .f-name {
    font-family: 'Fraunces', var(--font-prose); font-weight: 500; font-size: 24px;
    margin: 4px 0 2px; color: var(--bone);
  }
  .f-desc { font-family: var(--font-prose); font-size: 12.5px; font-style: italic; color: var(--bone-dim); line-height: 1.45; margin-bottom: 6px; }
  .f-dossier-link { font-size: 10.5px; letter-spacing: .08em; color: var(--brass); }
  .f-dossier-link:hover { color: var(--accent-hover); }
  .f-meta {
    display: grid; grid-template-columns: auto 1fr; gap: 3px 16px; font-size: 11.5px;
    padding: 10px 0 12px; border-top: 1px solid var(--night-hair);
    border-bottom: 1px solid var(--night-hair); margin: 12px 0 16px;
  }
  .f-meta .k { color: rgba(162,155,144,.85); text-transform: uppercase; font-size: 10px; letter-spacing: .18em; padding-top: 1px; }
  .f-meta .v { color: var(--bone); }
  .f-meta .v.ok { color: var(--status-green); opacity: .85; }
  .f-meta .v.em { color: var(--ember); }
  .f-meta .v.brass { color: var(--brass); }
  .f-quiet { font-family: var(--font-prose); font-size: 12.5px; font-style: italic; color: var(--bone-dim); line-height: 1.6; }

  /* observations (shared: focal card + dossier) */
  .obs-ttl { font-size: 10px; letter-spacing: .3em; color: var(--bone-dim, var(--text-tertiary)); text-transform: uppercase; margin: 2px 0 12px; }
  .obs { margin-bottom: 18px; }
  .obs-hd { display: flex; align-items: baseline; gap: 10px; margin-bottom: 6px; font-size: 11px; color: var(--accent); letter-spacing: .06em; }
  .obs-hd .tok { color: var(--text-secondary); font-size: 10px; }
  .obs-hd .transcript { margin-left: auto; font-size: 11px; color: var(--text-secondary); }
  .obs-hd .transcript:hover { color: var(--accent); }
  .obs-tx {
    font-family: var(--font-prose); font-size: 13px; line-height: 1.65; color: var(--text-primary);
    border-left: 1px solid rgba(212,165,116,.3); padding-left: 14px;
  }
  .obs-tx p { margin-bottom: 9px; }
  .obs-tx p:last-child { margin-bottom: 0; }
  .obs-tx strong { color: var(--text-primary); }
  .obs-tx code {
    font-family: var(--font-mono); font-size: 11px; color: var(--accent);
    background: rgba(212,165,116,.07); padding: 0 3px; border-radius: 2px;
  }
  .obs-tx .obs-table {
    font-family: var(--font-mono); font-size: 10px; color: var(--text-secondary);
    white-space: pre; overflow-x: auto; line-height: 1.7; margin-bottom: 9px;
  }
  .obs-tx.err { border-left-color: #96604F; color: #D08770; font-style: italic; }
  .obs-quiet {
    font-family: var(--font-prose); font-style: italic; font-size: 12.5px;
    color: var(--text-tertiary); border-left: 1px solid var(--border-subtle);
    padding-left: 14px; margin-bottom: 20px; line-height: 1.6;
  }

  /* steering controls (dossier + focal card) */
  .steer-row { display: flex; align-items: center; gap: 10px; margin: 12px 0 4px; flex-wrap: wrap; }
  .steer-btn {
    background: none; border: 1px solid var(--border); border-radius: 3px; cursor: pointer;
    font-family: var(--font-mono); font-size: 10px; letter-spacing: .14em; text-transform: uppercase;
    color: var(--text-secondary); padding: 4px 12px;
    transition: color 150ms ease, border-color 150ms ease;
  }
  .steer-btn:hover { color: var(--accent); border-color: var(--accent); }
  .steer-link {
    background: none; border: none; cursor: pointer; font-family: var(--font-mono);
    font-size: 10px; letter-spacing: .1em; color: var(--text-tertiary); padding: 0;
    margin-left: 10px; transition: color 150ms ease;
  }
  .steer-link:hover { color: var(--accent); }
  .steer-note {
    font-family: var(--font-mono); font-size: 10px; color: var(--text-tertiary);
    margin: 12px 0 4px; letter-spacing: .04em;
  }
  .steer-status { font-family: var(--font-mono); font-size: 10px; color: #D08770; }
  .orbit-editor {
    margin: -14px 0 26px; padding: 14px 16px; background: var(--bg-sidebar);
    border: 1px solid var(--border-subtle); border-radius: 8px;
  }
  .orbit-row {
    display: flex; align-items: center; gap: 6px; margin-bottom: 8px;
    font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary);
  }
  .orbit-row input, .orbit-row select {
    background: var(--bg-surface); border: 1px solid var(--border); border-radius: 3px;
    color: var(--text-primary); font-family: var(--font-mono); font-size: 12px;
    padding: 4px 6px; width: 58px;
  }
  .orbit-row select { width: auto; }
  .orbit-colon { color: var(--text-tertiary); }
  .orbit-note {
    font-family: var(--font-mono); font-size: 10px; color: var(--text-tertiary);
    margin: 10px 0; line-height: 1.6;
  }
  .orbit-actions { display: flex; align-items: center; gap: 10px; }
  .prompt-editarea {
    width: 100%; background: var(--bg-sidebar); border: 1px solid var(--border-subtle);
    border-radius: 8px; padding: 16px; font-family: var(--font-mono); font-size: 12px;
    line-height: 1.7; color: var(--text-primary); resize: vertical; box-sizing: border-box;
  }

  /* Hamburger menu button (hidden on desktop) */
  .hamburger {
    display: none; position: fixed; top: 10px; left: 10px; z-index: 1000;
    background: var(--bg-surface); border: 1px solid var(--border); border-radius: 6px;
    color: var(--text-primary); font-size: 22px; width: 40px; height: 40px;
    cursor: pointer; align-items: center; justify-content: center; line-height: 1;
  }
  .sidebar-overlay {
    display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.5); z-index: 998;
  }

  /* Mobile responsive */
  /* ---- Task dossier ---- */
  .dossier { padding: 28px 42px 64px; max-width: 900px; }
  .dossier-back { font-size: 12px; color: var(--text-tertiary); display: inline-block; margin-bottom: 22px; }
  .dossier-back:hover { color: var(--accent); }
  .dossier-eyebrow { font-size: 10px; letter-spacing: .2em; color: var(--text-tertiary); }
  .dossier h1 {
    font-family: 'Fraunces', var(--font-prose); font-weight: 500; font-size: 30px;
    margin: 6px 0 4px; color: var(--text-primary);
  }
  .dossier-desc {
    font-family: var(--font-prose); font-style: italic; font-size: 14px;
    color: var(--text-secondary); margin-bottom: 18px; line-height: 1.5;
  }
  .dossier-meta {
    display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 6px 22px; font-size: 12px;
    padding: 14px 0 16px; border-top: 1px solid var(--border-subtle);
    border-bottom: 1px solid var(--border-subtle); margin-bottom: 28px;
  }
  .dossier-meta .k { color: var(--text-tertiary); text-transform: uppercase; font-size: 10px; letter-spacing: .16em; padding-top: 2px; }
  .dossier-meta .v { color: var(--text-primary); }
  .dossier-meta .v.brass { color: var(--accent); }
  .dossier-meta .v.ok { color: var(--status-green); opacity: .85; }
  .dossier-meta .v.em { color: #D08770; }
  .obsrecord { display: flex; align-items: center; gap: 10px; }
  .obsrecord svg { display: block; }
  .obsrecord .cap { font-size: 9px; color: var(--text-tertiary); letter-spacing: .08em; }
  .obs.obs-flash { animation: obsflash 2.2s ease-out; }
  @keyframes obsflash {
    0% { background: rgba(212,165,116,.16); border-left-color: var(--accent); }
    100% { background: transparent; }
  }

  /* the instrument (collapsed forensics) */
  .instrument { margin-top: 38px; }
  .instrument-toggle {
    background: none; border: none; cursor: pointer; font-family: var(--font-mono);
    font-size: 10px; letter-spacing: .26em; text-transform: uppercase;
    color: var(--text-tertiary); padding: 0; margin-bottom: 16px; transition: color 150ms ease;
  }
  .instrument-toggle:hover { color: var(--text-secondary); }
  .instrument-toggle .chev { display: inline-block; transition: transform 200ms ease; font-size: 9px; margin-right: 7px; }
  .instrument-toggle.open .chev { transform: rotate(90deg); }
  .instrument-body { display: none; }
  .instrument-body.open { display: block; }
  .instrument-grid { display: grid; grid-template-columns: auto 1fr; gap: 6px 22px; font-size: 12px; margin-bottom: 20px; }
  .instrument-grid .k { color: var(--text-tertiary); text-transform: uppercase; font-size: 10px; letter-spacing: .16em; padding-top: 2px; }
  .instrument-grid .v { color: var(--text-primary); word-break: break-all; }
  .instrument-grid .v a { color: var(--accent); }
  .prompt-box {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-radius: 8px;
    padding: 18px; font-size: 13px; line-height: 1.75; color: var(--text-secondary);
    white-space: pre-wrap; word-wrap: break-word; font-family: var(--font-prose);
    max-height: 300px; overflow-y: auto; margin-bottom: 20px;
  }
  .prompt-box .bash-var { color: var(--accent); font-weight: 500; font-family: var(--font-mono); }
  .log-section { margin-top: 16px; }
  .log-section h3 {
    font-size: 11px; margin-bottom: 8px; color: var(--text-secondary);
    font-family: var(--font-mono); text-transform: uppercase; letter-spacing: .5px;
  }
  .log-box {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-radius: 6px;
    padding: 14px; font-family: var(--font-mono); font-size: 11px; line-height: 1.6;
    max-height: 400px; overflow-y: auto; white-space: pre-wrap; word-break: break-all;
    color: var(--text-tertiary);
  }
  .log-box .log-empty { color: var(--text-tertiary); font-style: italic; }

  /* Diary entry listing — special date formatting */
  .diary-date { font-family: var(--font-prose); font-style: italic; }

  /* Hero section for home page */
  .hero-section {
    padding: 32px 32px 0;
    text-align: center;
  }
  .hero-section img {
    max-width: 100%; height: auto; max-height: 260px;
    border-radius: 8px; opacity: 0.9;
  }
  /* highlight.js warm overrides */
  .hljs { background: var(--bg-sidebar) !important; }
  .hljs-keyword, .hljs-selector-tag { color: var(--accent) !important; }
  .hljs-string, .hljs-addition { color: #A3BE8C !important; }
  .hljs-comment, .hljs-quote { color: var(--text-tertiary) !important; }
  .hljs-number, .hljs-literal { color: #D08770 !important; }
  .hljs-title, .hljs-section { color: var(--accent-hover) !important; }
  .hljs-attr, .hljs-attribute { color: #EBCB8B !important; }
  /* atom-one-dark leaves these blue; the study has no blue in it. */
  .hljs-meta { color: var(--text-tertiary) !important; }
  .hljs-subst { color: var(--text-primary) !important; }
  .hljs-params { color: #D8B48C !important; }

  /* ============================================================
     CONVERSATIONS TAB
     ============================================================ */

  /* Index page */
  .conv-index { max-width: 760px; margin: 0 auto; }
  .conv-index-header { text-align: center; margin-bottom: 32px; }
  .conv-index-header h1 {
    font-family: var(--font-prose); font-size: 32px; font-weight: 700;
    color: var(--text-primary); margin: 0 0 8px; letter-spacing: -0.01em;
  }
  .conv-index-header .subtitle {
    font-family: var(--font-mono); font-size: 14px; color: var(--text-tertiary); margin: 0;
  }

  /* Date group tabs — horizontal row, sticky */
  .conv-group-tabs {
    display: flex; gap: 0;
    border-bottom: 1px solid rgba(212, 165, 116, 0.35);
    margin-bottom: 0;
    position: sticky; top: 0; z-index: 10;
    background: var(--bg-primary);
  }
  .conv-group-tabs .group-tab {
    font-family: var(--font-mono); font-size: 12px; font-weight: 500;
    color: var(--text-tertiary); text-transform: uppercase; letter-spacing: 0.06em;
    padding: 12px 24px; cursor: pointer; position: relative;
    border-bottom: 2px solid transparent; transition: color 0.15s;
    white-space: nowrap; margin-bottom: -1px;
    text-decoration: none;
  }
  .conv-group-tabs .group-tab:hover { color: var(--text-secondary); }
  .conv-group-tabs .group-tab.active {
    color: var(--accent); border-bottom-color: var(--accent);
  }

  /* Section label inside each group */
  .conv-section-label {
    font-family: var(--font-mono); font-size: 11px; font-weight: 500;
    color: var(--text-tertiary); text-transform: uppercase; letter-spacing: 0.05em;
    padding: 16px 20px 8px;
  }

  .conv-group-section {
    display: block;
    scroll-margin-top: 48px;
  }
  .conv-group-section + .conv-group-section {
    border-top: 1px solid var(--border-subtle);
  }

  /* Fallback stacked groups */
  .conv-date-group { margin-bottom: 0; }
  .conv-date-group .group-label {
    font-family: var(--font-mono); font-size: 11px; font-weight: 500;
    color: var(--text-tertiary); text-transform: uppercase; letter-spacing: 0.05em;
    padding: 12px 0 8px; margin-bottom: 0; border-bottom: 1px solid var(--border);
  }

  .conv-row {
    display: flex; align-items: center; gap: 14px;
    padding: 18px 20px; border-bottom: 1px solid rgba(212, 165, 116, 0.12);
    text-decoration: none; color: inherit;
    cursor: pointer; transition: background 0.12s;
  }
  .conv-row:last-child { border-bottom: none; }
  .conv-row:hover { background: rgba(212, 165, 116, 0.10); }

  /* The row marker. Drawn here once, not as an <svg> in every row. */
  .conv-row::before {
    content: ''; flex-shrink: 0; width: 16px; height: 16px; background: var(--accent); opacity: 0.5;
    -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='black' stroke-width='1.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M8 2v12M2 8h12M4.5 4.5l7 7M11.5 4.5l-7 7'/%3E%3C/svg%3E") center / 16px 16px no-repeat;
    mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='none' stroke='black' stroke-width='1.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M8 2v12M2 8h12M4.5 4.5l7 7M11.5 4.5l-7 7'/%3E%3C/svg%3E") center / 16px 16px no-repeat;
  }
  .conv-row:hover::before { opacity: 1; }

  .conv-row .conv-time {
    font-family: var(--font-mono); font-size: 14px; font-weight: 600;
    color: var(--text-primary); min-width: 44px; flex-shrink: 0;
  }
  .conv-row .conv-info { flex: 1; min-width: 0; overflow: hidden; }
  .conv-row .conv-preview {
    font-family: var(--font-prose); font-size: 15px; color: var(--text-primary);
    line-height: 1.5; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    display: block;
  }
  .conv-row .conv-size {
    font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary);
    min-width: 128px; text-align: right; flex-shrink: 0; white-space: nowrap;
  }

  /* Source badge chips + noise filter */
  .conv-badge {
    font-family: var(--font-mono); font-size: 10px; font-weight: 500;
    letter-spacing: 0.02em; line-height: 1;
    padding: 3px 7px; border-radius: 5px; flex-shrink: 0;
    border: 1px solid transparent; white-space: nowrap;
  }
  .conv-badge.kind-channel { background: rgba(212, 165, 116, 0.15); color: var(--accent); }
  .conv-badge.kind-dm { background: rgba(134, 239, 172, 0.1); color: var(--status-green); }
  .conv-badge.kind-scheduled { background: var(--bg-elevated); color: var(--text-tertiary); }
  .conv-badge.kind-terminal { background: transparent; color: var(--text-secondary); border-color: var(--border); }
  .conv-badge.kind-operator { background: rgba(167, 139, 250, 0.14); color: #a78bfa; }

  .conv-filter-bar {
    display: flex; gap: 8px; align-items: center;
    padding: 4px 0 14px;
  }
  .conv-filter-chip {
    font-family: var(--font-mono); font-size: 11px; font-weight: 500;
    letter-spacing: 0.03em; color: var(--text-tertiary);
    padding: 5px 12px; border-radius: 6px; cursor: pointer;
    background: transparent; border: 1px solid var(--border);
    transition: color 0.12s, background 0.12s, border-color 0.12s;
  }
  .conv-filter-chip:hover { color: var(--text-secondary); }
  .conv-filter-chip.active {
    background: rgba(212, 165, 116, 0.15); color: var(--accent);
    border-color: rgba(212, 165, 116, 0.35);
  }
  .conv-live { flex: none; width: 16px; height: 16px; display: inline-flex; align-items: center; justify-content: center; }
  .conv-live::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--status-green); box-shadow: 0 0 0 3px rgba(134,239,172,.18); }
  .conv-job { color: var(--text-primary); }
  .conv-jobraw { color: var(--text-tertiary); margin-left: 12px; font-size: .86em; }
  .conv-empty { font-family: 'JetBrains Mono', monospace; font-size: 13px; color: var(--text-tertiary); padding: 40px 0; text-align: center; }
  .conv-empty a { color: var(--accent); }
  /* A running session shows the green dot in place of the CSS-drawn marker. */
  .conv-row.live::before { display: none; }
  .conv-badge.kind-call { background: rgba(127, 177, 224, 0.14); color: #7fb1e0; }
  .conv-filter-sep { width: 1px; height: 16px; background: var(--border); margin: 0 4px; flex-shrink: 0; }

  /* Detail page */
  .conv-detail { max-width: 760px; margin: 0 auto; }
  .conv-detail-back {
    font-family: var(--font-mono); font-size: 13px; color: var(--text-secondary);
    text-decoration: none; display: inline-block; margin-bottom: 16px;
  }
  .conv-detail-back:hover { color: var(--accent); }
  .conv-detail-header { margin-bottom: 32px; border-bottom: 1px solid var(--border-subtle); padding-bottom: 20px; }
  .conv-detail-header h1 { font-family: var(--font-prose); font-size: 24px; font-weight: 700; margin: 0 0 10px; }
  .conv-detail-header .conv-header-meta {
    font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary);
    display: flex; gap: 16px; flex-wrap: wrap;
  }

  /* Live session indicator */
  .conv-live-indicator {
    display: inline-flex; align-items: center; gap: 6px;
    font-family: var(--font-mono); font-size: 11px; color: var(--status-green);
    text-transform: lowercase; letter-spacing: 0.5px;
  }
  .conv-live-dot {
    width: 7px; height: 7px; border-radius: 50%;
    background: var(--status-green);
    animation: pulse 3s ease-in-out infinite;
  }
  .conv-live-indicator.ended { color: var(--text-tertiary); }
  .conv-live-indicator.ended .conv-live-dot { background: var(--text-tertiary); animation: none; }

  /* Message blocks */
  .conv-message { margin-bottom: 0; padding: 0; }
  .conv-message + .conv-message.role-user { margin-top: 28px; }
  .conv-message.role-user + .conv-message.role-assistant { margin-top: 20px; }

  .conv-message.role-user .conv-text {
    background: rgba(212, 165, 116, 0.06);
    border-left: 3px solid var(--accent);
    padding: 16px 20px;
    border-radius: 0 6px 6px 0;
    margin: 8px 0 0;
  }
  .conv-message.role-user .conv-text .conv-markdown {
    font-family: var(--font-prose); font-size: 15px; line-height: 1.7;
    color: var(--text-primary);
  }

  .conv-message.role-assistant .conv-text {
    padding: 8px 0;
    margin: 4px 0;
  }
  .conv-message.role-assistant .conv-text .conv-markdown {
    font-family: var(--font-prose); font-size: 15px; line-height: 1.7;
    color: var(--text-primary);
  }

  /* Markdown inside conversations */
  .conv-markdown p { margin: 0 0 10px; }
  .conv-markdown p:last-child { margin-bottom: 0; }
  .conv-markdown code {
    font-family: var(--font-mono); font-size: 13px;
    background: var(--bg-surface); padding: 2px 5px; border-radius: 3px;
  }
  .conv-markdown pre { background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-radius: 6px; padding: 14px; overflow-x: auto; margin: 10px 0; }
  .conv-markdown pre code { background: none; padding: 0; font-size: 13px; line-height: 1.5; }
  .conv-markdown h1, .conv-markdown h2, .conv-markdown h3 { font-family: var(--font-prose); color: var(--text-primary); margin: 16px 0 8px; }
  .conv-markdown h1 { font-size: 22px; }
  .conv-markdown h2 { font-size: 18px; }
  .conv-markdown h3 { font-size: 16px; }
  .conv-markdown ul, .conv-markdown ol { padding-left: 24px; margin: 8px 0; }
  .conv-markdown li { margin: 4px 0; }
  .conv-markdown blockquote { border-left: 3px solid var(--border); padding-left: 14px; color: var(--text-secondary); font-style: italic; margin: 10px 0; }
  .conv-markdown strong { font-weight: 700; }
  .conv-markdown a { color: var(--accent); text-decoration: none; }
  .conv-markdown a:hover { color: var(--accent-hover); text-decoration: underline; }
  .conv-markdown table { border-collapse: collapse; margin: 10px 0; width: 100%; }
  .conv-markdown th, .conv-markdown td { border: 1px solid var(--border-subtle); padding: 6px 10px; font-size: 14px; text-align: left; }
  .conv-markdown th { background: var(--bg-surface); font-weight: 500; }

  /* Thinking blocks */
  .conv-thinking {
    margin: 3px 0; border-radius: 6px; font-family: var(--font-mono); font-size: 11px;
  }
  .conv-thinking summary {
    cursor: pointer; color: var(--text-tertiary); padding: 4px 10px;
    display: flex; align-items: center; gap: 6px; user-select: none;
    border-radius: 6px; transition: background 0.15s; opacity: 0.6;
  }
  .conv-thinking summary:hover { background: var(--bg-surface); opacity: 1; color: var(--text-secondary); }
  .conv-thinking .thinking-icon { display: flex; align-items: center; }
  .conv-thinking .thinking-body {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle);
    border-radius: 0 0 6px 6px; padding: 12px 14px; margin-top: 2px;
  }
  .conv-thinking .thinking-body pre {
    margin: 0; white-space: pre-wrap; word-break: break-word;
    font-family: var(--font-mono); font-size: 12px; line-height: 1.6;
    color: var(--text-secondary);
  }

  /* Tool use blocks */
  .conv-tool-use {
    margin: 3px 0; border-radius: 6px; font-family: var(--font-mono); font-size: 12px;
  }
  .conv-tool-use summary {
    cursor: pointer; color: var(--text-secondary); padding: 6px 10px;
    display: flex; align-items: center; gap: 6px; user-select: none;
    border-radius: 6px; transition: background 0.15s;
  }
  .conv-tool-use[open] summary { background: var(--bg-surface); border-radius: 6px 6px 0 0; }
  .conv-tool-use summary:hover { background: var(--bg-surface); }
  .conv-tool-use .tool-icon { display: flex; align-items: center; color: var(--accent); opacity: 0.7; }
  .conv-tool-use .tool-name { font-weight: 500; color: var(--accent); }
  .conv-tool-use .tool-summary { color: var(--text-tertiary); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .conv-tool-use .tool-body {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-top: none;
    border-radius: 0 0 6px 6px; padding: 12px 14px; overflow-x: auto;
  }
  .conv-tool-use .tool-file { font-size: 12px; color: var(--text-secondary); margin-bottom: 8px; word-break: break-all; }
  .conv-tool-use .tool-desc { font-size: 12px; color: var(--text-secondary); margin-bottom: 8px; font-style: italic; }
  .conv-tool-use .tool-note { font-size: 12px; color: var(--text-tertiary); }
  .conv-tool-use .code-block pre {
    margin: 0; background: var(--bg-primary); border: 1px solid var(--border-subtle);
    border-radius: 4px; padding: 10px 12px; overflow-x: auto;
    font-size: 12px; line-height: 1.5; color: var(--text-primary);
  }

  /* Diff rendering */
  .diff-block pre {
    margin: 0; background: var(--bg-primary); border: 1px solid var(--border-subtle);
    border-radius: 4px; padding: 10px 12px; overflow-x: auto;
    font-size: 12px; line-height: 1.7;
  }
  .diff-add { color: #A3BE8C; display: block; background: rgba(163, 190, 140, 0.08); margin: 0 -12px; padding: 0 12px; }
  .diff-del { color: #BF616A; display: block; background: rgba(191, 97, 106, 0.08); margin: 0 -12px; padding: 0 12px; text-decoration: line-through; opacity: 0.7; }
  .diff-hunk { color: var(--text-tertiary); display: block; font-style: italic; }
  .diff-ctx { color: var(--text-secondary); display: block; }
  .diff-flag { color: var(--accent); font-weight: normal; font-size: 11px; }

  /* Tool result blocks */
  .conv-tool-result {
    margin: 0 0 3px; border-radius: 6px; font-family: var(--font-mono); font-size: 11px;
  }
  .conv-tool-result summary {
    cursor: pointer; color: var(--text-tertiary); padding: 4px 10px;
    display: flex; align-items: center; gap: 6px; user-select: none;
    border-radius: 6px; transition: background 0.15s; opacity: 0.7;
  }
  .conv-tool-result summary:hover { background: var(--bg-surface); opacity: 1; }
  .conv-tool-result .result-icon { display: flex; align-items: center; color: var(--status-green); }
  .conv-tool-result.tool-error .result-icon { color: #BF616A; }
  .conv-tool-result.tool-error summary { opacity: 1; }
  .conv-tool-result .result-preview { color: var(--text-tertiary); font-size: 10px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 500px; }
  .conv-tool-result .result-body {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle);
    border-radius: 0 0 6px 6px; padding: 12px 14px; margin-top: 2px;
  }
  .conv-tool-result .result-body pre {
    margin: 0; white-space: pre-wrap; word-break: break-word;
    font-size: 12px; line-height: 1.5; color: var(--text-secondary);
  }

  /* Role label */
  .conv-role-label {
    font-family: var(--font-mono); font-size: 11px; font-weight: 600;
    text-transform: uppercase; letter-spacing: 0.06em;
    padding: 0 0 6px; color: var(--text-tertiary);
    display: flex; align-items: center; gap: 8px;
  }
  .conv-message.role-user .conv-role-label { color: var(--accent); }
  .conv-role-label .conv-ts { font-weight: 400; text-transform: none; letter-spacing: 0; opacity: 0.6; font-size: 10px; }
  /* Fork: quiet until the turn is hovered; a branch glyph, not a library icon */
  .conv-fork {
    margin-left: auto; display: inline-flex; align-items: center; gap: 4px;
    font: inherit; font-weight: 400; text-transform: none; letter-spacing: 0;
    color: var(--text-tertiary); background: none; border: 1px solid transparent;
    border-radius: 3px; padding: 1px 6px; cursor: pointer; opacity: 0;
  }
  .conv-message:hover .conv-fork, .conv-fork:focus-visible, .conv-fork[data-state] { opacity: 1; }
  .conv-fork:hover { color: var(--accent); border-color: var(--border); }
  .conv-fork[data-state="busy"] { color: var(--text-secondary); cursor: progress; }
  .conv-fork[data-state="done"] { color: var(--status-green); }
  .conv-fork[data-state="error"] { color: #D08770; }
  .conv-fork a { color: inherit; }
  /* Tool-result-only user turns are part of the tool exchange, not "YOU" */
  .conv-message.role-tool-result { margin-top: -6px; }
  .conv-message.role-tool-result .conv-role-label { color: var(--text-tertiary); }
  /* Empty thinking (encrypted by model): single muted marker, no expandable UI */
  .conv-thinking-empty {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary);
    font-style: italic; opacity: 0.7; padding: 2px 0 4px;
  }
  /* Full tool I/O: lazy-loaded, pretty-printed, scrollable */
  details.tool-full { margin-top: 8px; }
  details.tool-full > summary {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary);
    cursor: pointer; user-select: none; list-style: none; display: inline-flex;
    align-items: center; gap: 5px; padding: 2px 6px; border: 1px solid var(--border-subtle);
    border-radius: 5px;
  }
  details.tool-full > summary::before { content: '{ }'; opacity: 0.6; font-size: 10px; }
  details.tool-full > summary:hover { color: var(--text-secondary); border-color: var(--border); }
  details.tool-full[open] > summary { color: var(--text-secondary); }
  .tool-full-pre {
    max-height: 420px; overflow: auto; margin: 6px 0 0;
    font-family: var(--font-mono); font-size: 12px; line-height: 1.5;
    white-space: pre-wrap; word-break: break-word;
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle);
    border-radius: 6px; padding: 10px 12px; color: var(--text-secondary);
  }
  /* Delegation: link from an Agent tool call to its sidechain transcript */
  .agent-link {
    font-family: var(--font-mono); font-size: 11px; color: #a78bfa;
    text-decoration: none; white-space: nowrap; flex-shrink: 0;
  }
  .agent-link:hover { text-decoration: underline; }
  /* Boot header: model + battery metadata strip */
  .conv-boot-strip {
    display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
    margin: 10px 0 0;
  }
  .boot-chip {
    font-family: var(--font-mono); font-size: 11px; color: var(--text-tertiary);
    border: 1px solid var(--border-subtle); border-radius: 5px; padding: 3px 8px;
  }
  .boot-chip.boot-battery { color: #a78bfa; border-color: rgba(167, 139, 250, 0.3); }
  /* Session stats: one table, loaded after the page (big sessions take a second) */
  .conv-stats { margin: 16px 0 0; font-family: var(--font-mono); font-size: 12px; }
  .conv-stats-pending { color: var(--text-tertiary); }
  .conv-stats table { border-collapse: collapse; width: 100%; max-width: 460px; }
  .conv-stats td { padding: 5px 0; border-bottom: 1px solid var(--border-subtle); }
  .conv-stats td:first-child { color: var(--text-tertiary); padding-right: 24px; }
  .conv-stats td:last-child { color: var(--text-primary); text-align: right; font-variant-numeric: tabular-nums; }
  .conv-stats tr:last-child td { border-bottom: none; }

  /* Load more button */
  .conv-load-more {
    font-family: var(--font-mono); font-size: 13px; color: var(--accent);
    background: var(--bg-surface); border: 1px solid var(--border);
    border-radius: 6px; padding: 10px 20px; cursor: pointer;
    display: block; margin: 24px auto; transition: background 0.15s;
  }
  .conv-load-more:hover { background: var(--bg-elevated); }

  #conv-sentinel {
    text-align: center; margin: 24px auto; min-height: 20px;
  }
  .conv-sentinel-label {
    font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary);
    letter-spacing: 0.02em;
  }

  /* Pagination — amber dots */
  .conv-pagination {
    display: flex; justify-content: center; gap: 10px; align-items: center;
    margin-top: 32px; padding-top: 0;
  }
  .conv-pagination > * {
    display: inline-block; width: 10px; height: 10px; min-width: 10px; min-height: 10px;
    border-radius: 50%; font-size: 0; line-height: 0; color: transparent;
    text-decoration: none; transition: all 0.15s; vertical-align: middle;
    background: rgba(212, 165, 116, 0.35);
  }
  .conv-pagination a:hover { background: var(--accent); transform: scale(1.3); cursor: pointer; }
  .conv-pagination .current { background: var(--accent); width: 11px; height: 11px; min-width: 11px; min-height: 11px; }

  /* Skill/meta messages — collapsed by default */
  .conv-meta-msg { margin: 6px 0; }
  .conv-skill-loaded {
    margin: 6px 18px; border-radius: 6px; font-family: var(--font-mono); font-size: 12px;
  }
  .conv-skill-loaded summary {
    cursor: pointer; color: var(--text-tertiary); padding: 8px 12px;
    display: flex; align-items: center; gap: 6px; user-select: none;
    background: var(--bg-surface); border: 1px solid var(--border-subtle);
    border-radius: 6px; transition: background 0.15s;
  }
  .conv-skill-loaded[open] summary { border-radius: 6px 6px 0 0; }
  .conv-skill-loaded summary:hover { background: var(--bg-elevated); color: var(--text-secondary); }
  .conv-skill-loaded .skill-icon { display: flex; align-items: center; color: var(--accent); }
  .conv-skill-loaded .skill-size { color: var(--text-tertiary); font-size: 11px; opacity: 0.7; }
  .conv-skill-loaded .skill-body {
    background: var(--bg-sidebar); border: 1px solid var(--border-subtle); border-top: none;
    border-radius: 0 0 6px 6px; padding: 12px 14px; max-height: 400px; overflow-y: auto;
  }

  /* Top bar with back + Slack button */
  .conv-detail-topbar {
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 8px;
  }
  .conv-slack-btn {
    font-family: var(--font-mono); font-size: 12px; color: var(--text-secondary);
    text-decoration: none; display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 14px; border: 1px solid var(--border); border-radius: 6px;
    background: var(--bg-surface); transition: all 0.15s;
  }
  .conv-slack-btn:hover { color: var(--accent); border-color: var(--accent); background: var(--bg-elevated); }
  .conv-slack-btn svg { flex-shrink: 0; }

  /* Keyboard navigation focus + shortcuts overlay */
  .listing tr.kb-focus td { background: var(--bg-elevated); border-left-color: var(--accent); }
  .listing tr.kb-focus .icon { color: var(--accent); }
  .conv-row.kb-focus { background: var(--bg-elevated); box-shadow: inset 3px 0 0 var(--accent); }
  .task-card.kb-focus { background: var(--bg-elevated); border-left-color: var(--accent); }
  .kb-overlay {
    position: fixed; inset: 0; z-index: 1000;
    display: none; align-items: center; justify-content: center;
    background: rgba(28, 25, 23, 0.72);
  }
  .kb-overlay.open { display: flex; }
  .kb-overlay-panel {
    background: var(--bg-surface); border: 1px solid var(--border); border-radius: 10px;
    padding: 28px 32px; min-width: 380px; max-width: 90vw; max-height: 82vh; overflow-y: auto;
  }
  .kb-overlay-title {
    font-family: var(--font-mono); font-size: 13px; letter-spacing: 0.04em;
    text-transform: uppercase; color: var(--text-secondary);
    margin: 0 0 18px; padding-bottom: 10px; border-bottom: 1px solid var(--border-subtle);
  }
  .kb-overlay-grid {
    display: grid; grid-template-columns: auto 1fr; gap: 10px 20px; align-items: baseline;
  }
  .kb-overlay-key {
    font-family: var(--font-mono); font-size: 13px; color: var(--accent);
    white-space: nowrap; text-align: right;
  }
  .kb-overlay-desc {
    font-family: var(--font-mono); font-size: 13px; color: var(--text-secondary);
  }

  /* --- Cmd+K search palette --- */
  #search-palette {
    display: none; position: fixed; inset: 0; z-index: 1000;
    background: rgba(0,0,0,0.5);
  }
  #search-palette.open { display: block; }
  .search-box {
    position: absolute; top: 15vh; left: 50%; transform: translateX(-50%);
    width: 90%; max-width: 640px;
    background: var(--bg-surface); border: 1px solid var(--border);
    border-radius: 10px; overflow: hidden;
    display: flex; flex-direction: column;
  }
  #search-input {
    width: 100%; border: none; outline: none;
    background: transparent; color: var(--text-primary);
    font-family: var(--font-mono); font-size: 15px;
    padding: 16px 18px;
    border-bottom: 1px solid var(--border-subtle);
  }
  #search-input::placeholder { color: var(--text-tertiary); }
  #search-results {
    list-style: none; max-height: 52vh; overflow-y: auto;
    margin: 0; padding: 6px 0;
  }
  .search-result {
    padding: 8px 18px; cursor: pointer;
    border-left: 3px solid transparent;
    display: flex; flex-direction: column; gap: 2px;
  }
  .search-result.active {
    border-left-color: var(--accent);
    background: var(--bg-elevated);
  }
  .search-result .sr-name {
    font-family: var(--font-mono); font-size: 14px;
    color: var(--text-primary);
  }
  .search-result .sr-path {
    font-family: var(--font-mono); font-size: 11px;
    color: var(--text-tertiary);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .search-head { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase;
    color: var(--text-tertiary); padding: 10px 18px 4px; }
  .search-note { font-family: var(--font-mono); font-size: 12px; color: var(--text-tertiary); padding: 10px 18px; }
  .search-result .sr-snip { font-family: var(--font-prose); font-size: 13px; color: var(--text-secondary); line-height: 1.4;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .search-result.sr-inside { border-top: 1px solid var(--border-subtle); margin-top: 6px; padding-top: 12px; padding-bottom: 12px; }
  .search-result.sr-inside .sr-name { color: var(--text-secondary); }
  .search-empty {
    padding: 20px 18px; color: var(--text-tertiary);
    font-family: var(--font-mono); font-size: 13px;
  }
  /* Navigation rails — conversation minimap & markdown TOC (desktop only, a quiet study aid) */
  /* top clears the Download/Edit row, which sits at the same right edge. */
  .nav-rail {
    position: fixed; right: 16px; top: 124px;
    max-height: calc(100vh - 164px); overflow-y: auto;
    width: 200px; padding: 4px 0;
    z-index: 50;
  }
  .nav-rail-item {
    display: block; box-sizing: border-box; width: 100%;
    font-family: var(--font-mono); font-size: 10px; line-height: 1.5;
    color: var(--text-tertiary); text-align: left; background: none;
    padding: 3px 8px; border-left: 2px solid transparent;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    cursor: pointer; text-decoration: none;
    transition: color 150ms ease, border-color 150ms ease;
  }
  .nav-rail-item:hover { color: var(--text-secondary); text-decoration: none; }
  .nav-rail-item.active { color: var(--accent); border-left-color: var(--accent); }
  @media (max-width: 1099px) { .nav-rail { display: none; } }
  /* The rail is fixed at right:16px and would sit on top of the editor and its
     Save/Cancel buttons. Reading aid, not an editing aid — hide it while editing. */
  body.editing .nav-rail { display: none !important; }
  /* Conversation jump buttons: a small column stacked on the telephone lamp's
     axis (lamp is 56px at right:22px, so its centre is 50px in). The minimap
     rail shares that corner, so on a transcript it stops short of the pair. */
  .conv-jump {
    position: fixed; right: 33px; bottom: calc(92px + env(safe-area-inset-bottom)); z-index: 930;
    display: flex; flex-direction: column; gap: 6px;
  }
  .conv-jump button {
    width: 34px; height: 34px; padding: 0; border-radius: 50%; cursor: pointer;
    display: grid; place-items: center;
    color: var(--text-secondary); background: var(--bg-surface);
    border: 1px solid var(--border); box-shadow: 0 6px 18px rgba(0,0,0,.4);
    transition: opacity 150ms ease, color 150ms ease, border-color 150ms ease;
  }
  .conv-jump button:hover, .conv-jump button.following { color: var(--accent); border-color: rgba(212,165,116,.5); }
  .conv-jump button.off { opacity: 0; pointer-events: none; }
  body:has(.conv-jump) .nav-rail { max-height: calc(100vh - 124px - 200px); }
  /* Opening the editor deep in a long file would leave Save/Cancel scrolled off
     the top. .main is a column flexbox, so #edit-area is shrunk to the viewport
     and sticky has nothing to stick inside — pin the bar to the window instead,
     in the gutter the outline rail just vacated. */
  body.editing #edit-area .edit-bar {
    position: fixed; top: 14px; right: 24px; z-index: 60;
    background: var(--bg-primary); padding: 8px 12px;
    border: 1px solid var(--border-subtle); border-radius: 8px;
  }

  /* ---- Health: the barometer on the study wall ---- */
  .health-page { max-width: 780px; padding: 8px 40px 60px; }
  .health-header h1 { font-family: 'Fraunces', Literata, serif; font-size: 28px;
    font-weight: 600; margin: 0 0 6px; }
  .health-header .subtitle { font-family: 'JetBrains Mono', monospace; font-size: 12px;
    color: var(--text-tertiary); margin-bottom: 34px; }

  .health-stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 1px;
    background: var(--border-subtle); border: 1px solid var(--border-subtle);
    margin-bottom: 44px; }
  .health-stat { background: var(--bg-primary); padding: 20px 22px 18px; }
  .health-stat-label { font-family: 'JetBrains Mono', monospace; font-size: 11px;
    letter-spacing: .08em; text-transform: uppercase; color: var(--text-tertiary);
    margin-bottom: 12px; }
  .health-stat-value { font-family: 'Fraunces', Literata, serif; font-size: 34px;
    line-height: 1; font-weight: 600; color: var(--text-primary); }
  .health-stat-value .unit { font-size: 17px; color: var(--text-tertiary); margin-left: 2px; }
  .health-stat-value.dim { font-size: 17px; color: var(--text-tertiary); font-style: italic; }
  .health-stat-note { font-family: 'JetBrains Mono', monospace; font-size: 11px;
    color: var(--text-tertiary); margin-top: 9px; }
  .health-stat-note.push { margin-top: 21px; }

  .health-meter { height: 3px; background: var(--bg-surface); margin-top: 14px; }
  .health-meter-fill { height: 100%; }
  .tone-ok { color: var(--text-primary); }
  .tone-warn { color: var(--status-amber); }
  .tone-crit { color: #DE7452; }
  .health-meter-fill.tone-ok { background: var(--accent); }
  .health-meter-fill.tone-warn { background: var(--status-amber); }
  .health-meter-fill.tone-crit { background: #DE7452; }

  .health-section-label { font-family: 'JetBrains Mono', monospace; font-size: 11px;
    letter-spacing: .08em; text-transform: uppercase; color: var(--text-tertiary);
    padding-bottom: 10px; border-bottom: 1px solid var(--border-subtle); margin-bottom: 4px; }
  .health-row { display: grid; grid-template-columns: 15.5em 2.6em 1fr 5.5em; align-items: center;
    gap: 12px; padding: 7px 0; border-bottom: 1px solid var(--border-subtle); }
  .health-name { font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    color: var(--text-secondary); white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis; }
  .health-count { font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    color: var(--accent); }
  .health-bar { display: block; height: 5px; background: var(--bg-surface); }
  .health-bar-fill { display: block; height: 100%; background: var(--accent); opacity: .75; }
  .health-mb { font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    color: var(--text-primary); text-align: right; }
  .health-empty { font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    color: var(--text-tertiary); padding: 14px 0; }

  .health-footnote, .health-instrument { font-family: 'JetBrains Mono', monospace;
    font-size: 11.5px; color: var(--text-tertiary); line-height: 1.7; }
  .health-footnote { margin-top: 16px; }
  .health-instrument { margin-top: 40px; padding-top: 16px;
    border-top: 1px solid var(--border-subtle); }
  .health-instrument a { color: var(--text-secondary); }
  .health-instrument a:hover { color: var(--accent); }

  @media (max-width: 720px) {
    .health-page { padding: 8px 20px 60px; }
    .health-stats { grid-template-columns: 1fr; }
    .health-row { grid-template-columns: 9.5em 2.4em 1fr 5em; gap: 8px; }
  }

  /* ---- Models: which model answers in which channel ---- */
  .models-page { max-width: 820px; padding: 8px 40px 60px; --models-cols: 208px 1fr 168px; }  /* name · model · effort; px so the 11px header and the rows share one grid */
  .models-page h1 { font-family: 'Fraunces', Literata, serif; font-size: 28px; font-weight: 600; margin: 0 0 6px; }
  .models-page .subtitle { font-family: 'JetBrains Mono', monospace; font-size: 12px;
    color: var(--text-tertiary); margin-bottom: 30px; line-height: 1.9; }
  .models-tabs { display: flex; gap: 18px; margin: 0 0 26px; border-bottom: 1px solid var(--border-subtle); }
  .models-tab { font-family: 'JetBrains Mono', monospace; font-size: 12px; color: var(--text-tertiary);
    text-decoration: none; padding: 0 0 8px; margin-bottom: -1px; border-bottom: 2px solid transparent; }
  .models-tab:hover { color: var(--text-secondary); }
  .models-tab.active { color: var(--text-primary); border-bottom-color: var(--accent); }
  .models-section { margin-bottom: 44px; }
  .models-section.default { margin-bottom: 30px; }
  .models-section-label { font-family: 'JetBrains Mono', monospace; font-size: 11px;
    letter-spacing: .08em; text-transform: uppercase; color: var(--text-tertiary);
    padding-bottom: 10px; border-bottom: 1px solid var(--border-subtle); margin-bottom: 4px;
    display: flex; justify-content: space-between; align-items: baseline; gap: 16px; }
  .models-section-label .hint { text-transform: none; letter-spacing: 0; font-size: 11px; text-align: right; }
  /* column labels sit over the columns they name — same grid as the rows */
  .models-section-label.cols { display: grid; grid-template-columns: var(--models-cols); gap: 14px; }
  .models-section-label.cols .col { text-transform: none; letter-spacing: 0; }
  .models-row { display: grid; grid-template-columns: var(--models-cols); align-items: center;
    gap: 14px; padding: 8px 0; border-bottom: 1px solid var(--border-subtle); }
  .models-name { font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .models-name .note { font-size: 11px; color: var(--text-tertiary); }
  /* the default row: model is read-only text (it lives in settings.json; the reason is printed inline), effort is a real dropdown */
  .models-row.default .fixed { font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: var(--text-primary);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .models-row.default .fixed .why { font-size: 11px; color: var(--text-tertiary); white-space: normal; line-height: 1.6; margin-top: 3px; }
  .models-page select, .models-page input[type=text] {
    background: var(--bg-surface); color: var(--text-primary); border: 1px solid var(--border);
    border-radius: 3px; font-family: 'JetBrains Mono', monospace; font-size: 12.5px;
    padding: 5px 8px; width: 100%; box-sizing: border-box; }
  .models-page select:focus, .models-page input[type=text]:focus, .models-page textarea:focus {
    outline: none; border-color: var(--accent); }
  .models-page select.inherit { color: var(--text-tertiary); font-style: italic; }
  .models-saved { font-family: 'JetBrains Mono', monospace; font-size: 10px; letter-spacing: .1em;
    text-transform: uppercase; color: var(--text-tertiary); text-align: right; opacity: 0;
    transition: opacity 400ms ease; }
  .models-saved.show { opacity: 1; color: var(--status-green); }
  .models-saved.err { opacity: 1; color: #DE7452; text-transform: none; letter-spacing: 0; }
  /* one save-status line for the whole page, stuck to the bottom of the view — rows don't reserve a column for it */
  .models-status { position: sticky; bottom: 0; padding: 8px 0; background: var(--bg-primary); }
  /* channels on the default are folded away — the list is long and mostly says "nothing set here" */
  .models-more { display: flex; align-items: center; gap: 10px; padding: 10px 0 2px; }
  .models-more .count { font-family: 'JetBrains Mono', monospace; font-size: 11px; color: var(--text-tertiary); }
  .models-none { font-family: 'JetBrains Mono', monospace; font-size: 11.5px; color: var(--text-tertiary); padding: 4px 0 2px; }
  /* the add-a-model box is the last row of the model list */
  .models-add { display: grid; grid-template-columns: 1fr auto; gap: 10px; align-items: center; padding: 12px 0 10px; }
  .models-prompt { padding: 14px 0 18px; border-bottom: 1px solid var(--border-subtle); }
  .models-prompt-head { display: flex; align-items: baseline; justify-content: space-between; gap: 16px; margin-bottom: 8px; }
  .models-prompt-head .model { font-family: 'JetBrains Mono', monospace; font-size: 12.5px; color: var(--text-primary); }
  .models-prompt-head .left { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
  .models-cadence { font-family: 'JetBrains Mono', monospace; font-size: 11px; color: var(--text-tertiary);
    display: inline-flex; align-items: center; gap: 6px; }
  .models-page select.cadence { padding: 2px 6px; font-size: 11px; }
  .models-page select.cadence.off { color: var(--text-tertiary); font-style: italic; }
  .models-prompt-head .where { font-family: 'JetBrains Mono', monospace; font-size: 11px; color: var(--text-tertiary); text-align: right; line-height: 1.8; }
  .models-prompt textarea { width: 100%; box-sizing: border-box; min-height: 96px; resize: vertical;
    background: var(--bg-sidebar); color: var(--text-primary); border: 1px solid var(--border-subtle);
    border-radius: 3px; font-family: Literata, serif; font-size: 14.5px; line-height: 1.6; padding: 10px 12px; }
  .models-prompt textarea::placeholder { color: var(--text-tertiary); font-family: 'JetBrains Mono', monospace; font-size: 11.5px; }
  .models-prompt-foot { display: flex; align-items: center; gap: 12px; margin-top: 6px; }
  .models-prompt-foot .steer-link { margin-left: 0; }
  /* text links in the prompt section must not read as captions next to the grey where-used label */
  .models-page .steer-link { font-size: 11px; letter-spacing: 0; color: var(--text-secondary);
    text-decoration: underline dotted; text-underline-offset: 3px; }
  .models-page .steer-link:hover { color: var(--accent); }
  .models-foot { font-family: 'JetBrains Mono', monospace; font-size: 11px; color: var(--text-tertiary); margin-top: 8px; }
  .models-foot a { color: var(--text-secondary); }
  .models-foot a:hover { color: var(--accent); }
  @media (max-width: 720px) {
    .models-page { padding: 8px 20px 60px; }
    .models-section-label.cols { display: flex; }
    .models-section-label.cols .col { display: none; }
    .models-row { grid-template-columns: 1fr 1fr; }
    .models-name, .models-row.default .fixed { grid-column: 1 / -1; }
  }

  /* ============================================================
     PHONES (<=768px) — keep this block LAST in the stylesheet.
     It used to sit ~800 lines earlier, above the .dossier, .log-box and
     .edit-textarea base rules it was trying to override; at equal specificity
     the later base rule won and four of these declarations were dead code
     (the dossier kept its 42px desktop gutters on a 390px screen). Anything
     added here from now on is safe because nothing follows it.
     ============================================================ */
  @media (max-width: 768px) {
    body { flex-direction: column; }
    .hamburger { display: flex; }
    .sb-edge { display: none; }
    .sb-who { padding-left: 46px; min-height: 36px; }
    .sidebar {
      position: fixed; left: -290px; top: 0; bottom: 0; z-index: 999;
      width: 264px; min-width: 264px; transition: left 0.25s ease;
    }
    .sidebar.open { left: 0; }
    .sidebar-overlay.open { display: block; }
    .main { width: 100%; }
    .breadcrumb { padding: 12px 16px; padding-left: 56px; font-size: 12px; }
    .listing { padding: 8px 12px; }
    .listing td:nth-child(4) { display: none; }
    .listing td { padding: 8px; font-size: 13px; }
    .file-content { padding: 16px; }
    .file-content > .edit-bar { flex-wrap: wrap; row-gap: 8px; }
    .file-content > .edit-bar > .filename { flex: 1 1 100%; }
    .markdown-body { font-size: 15px; }
    .markdown-body pre { padding: 10px; }
    .markdown-body pre code { font-size: 12px; }
    .code-body pre { font-size: 11px; padding: 10px; }
    /* Long unbreakable strings — inline code, bare URLs — are the last thing
       widening the prose column once the 480px floor is gone. */
    .markdown-body code, .markdown-body a,
    .conv-markdown code, .conv-markdown a,
    .conv-detail a { overflow-wrap: anywhere; word-break: break-word; }
    .orrery-stage { flex-direction: column; height: auto; }
    .orrery-panel { width: 100%; border-left: none; border-top: 1px solid var(--night-hair); }
    .dossier { padding: 16px; }
    .dossier h1 { font-size: 1.3em; }
    .log-box { font-size: 11px; padding: 10px; max-height: 300px; }
    .edit-textarea { font-size: 12px; min-height: 50vh; }

    /* ---- Conversations: had no mobile rules at all ---- */
    /* .main is a COLUMN flex container, and these carry `margin: 0 auto`.
       Auto cross-axis margins suppress flex stretch, so instead of taking the
       390px container width they sized to their own content and hit the 760px
       max-width — the whole index overflowed by 370px. Kill the auto margins. */
    .conv-index, .conv-detail {
      width: 100%; max-width: 100%; margin-left: 0; margin-right: 0;
      padding-left: 12px; padding-right: 12px;
    }
    /* Five nowrap tabs are the single widest thing on the index. Let the row
       scroll itself rather than push the page sideways. */
    .conv-group-tabs { overflow-x: auto; -webkit-overflow-scrolling: touch; }
    .conv-group-tabs .group-tab { padding: 12px 14px; font-size: 11px; }
    /* 128px of a 390px screen for a byte count, and flex-shrink:0 + nowrap kept
       it at its content width even at min-width:0. Drop it, as the listing
       already drops its date column here; the numbers are on the transcript. */
    .conv-row .conv-size { display: none; }
    .conv-row .conv-time { min-width: 0; }
    /* nowrap flex row of filter chips: 366px box, 469px of chips. Wrap them —
       they are small enough that a second line beats a hidden scroller. */
    .conv-filter-bar { flex-wrap: wrap; row-gap: 8px; }
    .conv-tool-result .result-preview { max-width: 100%; }
    .conv-markdown table { display: block; width: max-content; max-width: 100%; overflow-x: auto; }
  }

</style>
</head>
<body data-kind="PAGE_KIND">
<button class="hamburger" id="hamburger-btn">&#9776;</button>
<div class="sidebar-overlay" id="sidebar-overlay"></div>
<div class="sidebar" id="sidebar">
  SIDEBAR_LINKS
  <div class="sb-objects">
    CALL_LAUNCHER
  </div>
</div>
<button type="button" class="sb-edge" id="sb-edge" aria-label="Collapse or expand the sidebar" title="Click to collapse or expand the sidebar"></button>
<div class="main">
  <div class="breadcrumb">BREADCRUMB</div>
  CONTENT
</div>
<div id="search-palette">
  <div class="search-box">
    <input id="search-input" type="text" autocomplete="off" spellcheck="false"
           placeholder="Search files and conversations">
    <ul id="search-results"></ul>
  </div>
</div>
<script>
// Sidebar toggle for mobile
var hamburger = document.getElementById('hamburger-btn');
var sidebar = document.getElementById('sidebar');
var overlay = document.getElementById('sidebar-overlay');
function toggleSidebar() {
  sidebar.classList.toggle('open');
  overlay.classList.toggle('open');
}
hamburger.addEventListener('click', toggleSidebar);
overlay.addEventListener('click', toggleSidebar);
// Close sidebar when clicking a link (mobile)
sidebar.querySelectorAll('a').forEach(a => a.addEventListener('click', () => {
  sidebar.classList.remove('open');
  overlay.classList.remove('open');
}));

// Sidebar collapse for desktop: click the sidebar's right border. Collapsed, it is a rail of
// icons. The class sits on <html> (the head script puts it there before first paint) so it
// outlives every body swap; file pages and other pages remember their own state.
function setSidebarCollapsed(collapsed) {
  document.documentElement.classList.toggle('sb-collapsed', collapsed);
  try { localStorage.setItem(LJSidebar.key(document.body.getAttribute('data-kind')), collapsed ? 'collapsed' : 'open'); } catch (e) {}
  setTimeout(function () { window.dispatchEvent(new Event('resize')); }, 240);  // the comment rail and outline re-park on resize
}
document.getElementById('sb-edge').addEventListener('click', function () {
  setSidebarCollapsed(!document.documentElement.classList.contains('sb-collapsed'));
});
document.getElementById('sb-filesicon').addEventListener('click', function () { setSidebarCollapsed(false); });
document.getElementById('sb-search').addEventListener('click', function () {
  sidebar.classList.remove('open'); overlay.classList.remove('open');
  if (window.LJSearch) window.LJSearch.open();
});
// ---- Markdown rendering: one path for first paint and post-save re-render ----
// YAML frontmatter is lifted out before marked sees it — otherwise the opening
// `---` becomes an <hr> and the first key becomes a giant setext <h2>.
function fmEscape(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
function splitFrontmatter(raw) {
  var lines = raw.split('\\n');
  if (!lines.length || lines[0].trim() !== '---') return { fm: null, body: raw };
  for (var i = 1; i < lines.length; i++) {
    var t = lines[i].trim();
    if (t === '---' || t === '...') {
      return { fm: lines.slice(1, i), body: lines.slice(i + 1).join('\\n') };
    }
  }
  return { fm: null, body: raw };
}
// Line-wise `key: value`, deliberately not a YAML parser. Nested keys keep
// their indentation and anything that isn't a pair is shown verbatim.
function frontmatterHtml(fm) {
  var rows = [], keys = [];
  fm.forEach(function (line) {
    if (!line.trim()) return;
    var indent = line.length - line.replace(/^\s+/, '').length;
    var m = /^(\s*)([A-Za-z0-9_.\-$ ]+):(?:\s+(.*))?$/.exec(line);
    if (m) {
      if (!m[1]) keys.push(m[2]);
      rows.push('<div class="fm-row" style="padding-left:' + (indent * 8) + 'px">' +
        '<span class="fm-key">' + fmEscape(m[2]) + '</span>' +
        '<span class="fm-val">' + fmEscape(m[3] || '') + '</span></div>');
    } else {
      rows.push('<div class="fm-raw" style="padding-left:' + (indent * 8 + 8) + 'px">' +
        fmEscape(line.trim()) + '</div>');
    }
  });
  if (!rows.length) return '';
  var label = keys.slice(0, 5).join(', ') + (keys.length > 5 ? '…' : '');
  return '<details class="fm-block"><summary>frontmatter' +
    (label ? ' &middot; ' + fmEscape(label) : '') +
    '</summary><div class="fm-rows">' + rows.join('') + '</div></details>';
}
// Not `renderMarkdown` — the conversations page declares its own by that name
// in the page body, which this script block follows and would otherwise clobber.
// (And never write the page's placeholder token in here: _render_page string-
// replaces it, so the whole body would land inside this script.)
function renderMarkdownInto(raw, target) {
  var split = splitFrontmatter(raw);
  target.innerHTML = (split.fm ? frontmatterHtml(split.fm) : '') + marked.parse(split.body);
  target.querySelectorAll('pre code').forEach(function (el) { hljs.highlightElement(el); });
  return target;
}

// Render markdown content if present
// Undo the server's `</script` escape (see raw_for_script) once per element;
// a Turbo cache restore brings the element back already decoded.
(function decodeRawScripts() {
  ['markdown-raw', 'code-raw'].forEach(function (id) {
    var el = document.getElementById(id);
    if (!el || el.dataset.decoded) return;
    el.textContent = el.textContent.replace(/<(\\\\*)\\\\\\/(script)/gi, '<$1/$2');
    el.dataset.decoded = '1';
  });
})();
var mdEl = document.getElementById('markdown-raw');
if (mdEl) renderMarkdownInto(mdEl.textContent, document.getElementById('markdown-rendered'));
// Apply syntax highlighting to code files
document.querySelectorAll('.code-body pre code').forEach(el => hljs.highlightElement(el));

// Edit functionality for any editable text file — CodeMirror 5.
// Markdown renders through marked; everything else is a <pre><code> re-highlight.
// `412 lines · 20,431 characters`, matching _text_stats on the server.
function setFileStats(t) {
  var el = document.getElementById('file-stats');
  if (!el) return;
  var lines = !t ? 0 : t.split('\\n').length - (t.charAt(t.length - 1) === '\\n' ? 1 : 0);
  var chars = Array.from(t).length;
  el.textContent = lines.toLocaleString('en-US') + ' line' + (lines === 1 ? '' : 's') + ' · ' +
    chars.toLocaleString('en-US') + ' character' + (chars === 1 ? '' : 's') + ' · ~' +
    fmtTokenEstimate(estimateTokens(t)) + ' tokens';
}
// Same fit as _estimate_tokens on the server.
function estimateTokens(t) {
  return Math.round(0.3108 * Array.from(t).length + 0.5498 * Array.from(t.replace(/[\\sA-Za-z]+/g, '')).length);
}
function fmtTokenEstimate(n) {
  if (n < 1000) return (n >= 100 ? Math.round(n / 10) * 10 : n).toLocaleString('en-US');
  if (n < 100000) return (n / 1000).toFixed(1).replace(/\\.0$/, '') + 'k';
  if (n < 1000000) return Math.round(n / 1000) + 'k';
  return (n / 1000000).toFixed(1).replace(/\\.0$/, '') + 'M';
}

var editBtn = document.getElementById('btn-edit');
if (editBtn) {
  const filePath = editBtn.dataset.path;
  const isMd = !!document.getElementById('markdown-raw');
  const rendered = document.getElementById('markdown-rendered') || document.getElementById('code-view');
  const rawEl = document.getElementById('markdown-raw') || document.getElementById('code-raw');
  const codeEl = isMd ? null : rendered.querySelector('code');
  const isJson = /\.json$/i.test(filePath);
  const scroller = document.querySelector('.main');
  let savedScrollTop = 0;
  let jsonWarned = false;
  const editArea = document.getElementById('edit-area');
  const cmContainer = document.getElementById('cm-editor');
  const saveBtn = document.getElementById('btn-save');
  const cancelBtn = document.getElementById('btn-cancel');
  const status = document.getElementById('save-status');
  const conflictWarning = document.getElementById('conflict-warning');
  const overwriteBtn = document.getElementById('btn-overwrite');
  const reloadBtn = document.getElementById('btn-reload');
  let cmEditor = null;
  let dirty = false;       // unsaved changes in the editor
  let editing = false;     // edit mode active
  let expectedMtime = editBtn.dataset.mtime ? parseFloat(editBtn.dataset.mtime) : null;

  function setDirty(v) {
    dirty = v;
    if (v) { conflictWarning.style.display = 'none'; jsonWarned = false; }
  }

  // Where is the reader looking? Find the last heading at or above the top of
  // the viewport and match it back to its line in the source, so the editor
  // opens on the same passage instead of dumping them at line 1. Falls back to
  // a proportional guess (works for code files, which have no headings).
  function sourceLineForViewport() {
    const lines = rawEl.textContent.split('\\n');
    if (isMd) {
      const hs = rendered.querySelectorAll('h1, h2, h3, h4, h5, h6');
      let target = null;
      for (let i = 0; i < hs.length; i++) {
        if (hs[i].getBoundingClientRect().top <= 140) target = hs[i]; else break;
      }
      if (target) {
        const text = (target.textContent || '').trim();
        for (let j = 0; j < lines.length; j++) {
          const l = lines[j].trim();
          if (l.charAt(0) === '#' && l.replace(/^#+\s*/, '') === text) return j;
        }
      }
    }
    const max = scroller ? (scroller.scrollHeight - scroller.clientHeight) : 0;
    const ratio = max > 0 ? Math.min(1, Math.max(0, scroller.scrollTop / max)) : 0;
    return Math.floor(lines.length * ratio);
  }

  // Warn before leaving with unsaved changes. beforeunload covers a real
  // browser navigation; turbo:before-visit covers an in-document Turbo visit,
  // which never unloads the page and so never fires beforeunload.
  LJ.on(window, 'beforeunload', function(e) {
    if (editing && dirty) {
      e.preventDefault();
      e.returnValue = '';
      return '';
    }
  });
  LJ.on(document, 'turbo:before-visit', function(e) {
    if (editing && dirty && !confirm('Discard unsaved changes?')) e.preventDefault();
    if (!e.defaultPrevented) discardIfBlank();
  });

  // A note opened via /new that was only ever used as scratch space: if the
  // editor is left holding nothing (or just the seeded heading), delete the
  // file. sendBeacon survives tab close; the server double-checks emptiness.
  const notePath = decodeURIComponent(location.pathname);
  const isNote = notePath.indexOf('/browse__FE_NOTES__/') === 0 && /^\\d{4}-\\d{2}-\\d{2}-[a-z0-9-]+\\.md$/.test(notePath.split('/').pop());
  function discardIfBlank() {
    if (!isNote || !cmEditor) return;
    const lines = cmEditor.getValue().split('\\n').filter(l => l.trim());
    const blank = lines.length === 0 || (lines.length === 1 && lines[0].startsWith('# '));
    if (blank) navigator.sendBeacon('/api/notes/discard', JSON.stringify({ path: filePath }));
  }
  LJ.on(window, 'pagehide', discardIfBlank);

  // force = re-POST without expected_mtime (overwrite anyway).
  function doSave(force) {
    if (!cmEditor) return;
    const content = cmEditor.getValue();
    // A broken .json file is usually a typo, not an intention. Say so once;
    // a second click on Save goes through anyway.
    if (isJson && !jsonWarned) {
      try {
        JSON.parse(content);
      } catch (err) {
        jsonWarned = true;
        status.textContent = 'Invalid JSON — save anyway?';
        status.style.color = 'var(--status-amber)';
        status.style.display = 'inline';
        return;
      }
    }
    saveBtn.disabled = true;
    saveBtn.textContent = 'Saving...';
    conflictWarning.style.display = 'none';
    const body = {path: filePath, content: content};
    if (!force && expectedMtime !== null) body.expected_mtime = expectedMtime;
    fetch('/save', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)
    }).then(r => r.json().then(result => ({status: r.status, result}))).then(({status: httpStatus, result}) => {
      if (result.ok) {
        if (typeof result.mtime === 'number') expectedMtime = result.mtime;
        setDirty(false);
        jsonWarned = false;
        status.textContent = 'Saved ✓';
        status.style.display = 'inline';
        status.style.color = 'var(--status-green)';
        if (isMd) {
          renderMarkdownInto(content, rendered);
        } else {
          // hljs 11 refuses to touch an element it already highlighted.
          codeEl.removeAttribute('data-highlighted');
          codeEl.textContent = content;
          hljs.highlightElement(codeEl);
        }
        rawEl.textContent = content;
        setFileStats(content);
        setTimeout(() => {
          editArea.style.display = 'none';
          rendered.style.display = 'block';
          editBtn.style.display = 'inline-block';
          status.style.display = 'none';
          editing = false;
          document.body.classList.remove('editing');
          if (scroller) scroller.scrollTop = savedScrollTop;
        }, 1500);
      } else if (httpStatus === 409 || result.conflict) {
        // Surface conflict inline in the edit bar (no browser alert).
        if (typeof result.current_mtime === 'number') expectedMtime = result.current_mtime;
        conflictWarning.style.display = 'inline-flex';
      } else {
        status.textContent = 'Error: ' + result.error;
        status.style.color = '#BF616A';
        status.style.display = 'inline';
      }
    }).catch(e => {
      status.textContent = 'Error: ' + e.message;
      status.style.color = '#BF616A';
      status.style.display = 'inline';
    }).finally(() => {
      saveBtn.disabled = false;
      saveBtn.textContent = 'Save';
    });
  }

  editBtn.addEventListener('click', function openEditor() {
    // First edit in this tab: fetch the editor, then come back here.
    if (!window.CodeMirror) { LJ.editor(function () { if (editBtn.isConnected) openEditor(); }); return; }
    savedScrollTop = scroller ? scroller.scrollTop : 0;
    const targetLine = sourceLineForViewport();
    rendered.style.display = 'none';
    editArea.style.display = 'block';
    editBtn.style.display = 'none';
    editing = true;
    // Kills the fixed TOC rail, which otherwise lies across the editor
    // and the Save/Cancel buttons.
    document.body.classList.add('editing');
    if (scroller) scroller.scrollTop = 0;
    setDirty(false);
    jsonWarned = false;
    conflictWarning.style.display = 'none';

    const extraKeys = {
      'Cmd-S': function() { doSave(false); },
      'Ctrl-S': function() { doSave(false); },
    };
    if (isMd) extraKeys['Enter'] = 'newlineAndIndentContinueMarkdownList';

    if (!cmEditor) {
      cmEditor = CodeMirror(cmContainer, {
        value: rawEl.textContent,
        mode: (cmContainer.dataset.mode || 'markdown') === 'markdown' ? { name: 'yaml-frontmatter', base: { name: 'markdown', xml: false, highlightFormatting: true } } : cmContainer.dataset.mode,
        lineNumbers: true,
        lineWrapping: true,
        styleActiveLine: true,
        matchBrackets: true,
        indentUnit: 2,
        tabSize: 2,
        indentWithTabs: false,
        addModeClass: true,
        extraKeys: extraKeys,
      });
      cmEditor.on('change', () => { setDirty(true); });
      // Header counts follow the text being typed.
      let statsTimer = null;
      cmEditor.on('changes', () => {
        clearTimeout(statsTimer);
        statsTimer = setTimeout(() => setFileStats(cmEditor.getValue()), 150);
      });
      cmContainer._cm = cmEditor;   // the comment rail anchors into the editor through this
    } else {
      cmEditor.setValue(rawEl.textContent);
      setDirty(false);
    }
    setTimeout(() => {
      cmEditor.refresh();
      if (targetLine > 0) {
        cmEditor.setCursor(targetLine, 0);
        cmEditor.scrollIntoView({ line: targetLine, ch: 0 }, 60);
        // The editor has no fixed height — it grows and .main does the
        // scrolling, so CodeMirror's own scrollIntoView has nothing to move.
        if (scroller) {
          const y = cmEditor.charCoords({ line: targetLine, ch: 0 }, 'page').top;
          scroller.scrollTop = Math.max(0, scroller.scrollTop + y - 100);
        }
      }
      cmEditor.focus();
    }, 10);
  });

  cancelBtn.addEventListener('click', () => {
    if (dirty && !confirm('Discard unsaved changes?')) return;
    setFileStats(rawEl.textContent);
    editArea.style.display = 'none';
    rendered.style.display = 'block';
    editBtn.style.display = 'inline-block';
    conflictWarning.style.display = 'none';
    editing = false;
    setDirty(false);
    document.body.classList.remove('editing');
    if (scroller) scroller.scrollTop = savedScrollTop;
  });

  overwriteBtn.addEventListener('click', () => { doSave(true); });
  reloadBtn.addEventListener('click', () => {
    if (dirty && !confirm('Discard unsaved changes?')) return;
    LJ.reload();
  });

  saveBtn.addEventListener('click', () => doSave(false));

  // /new lands here with ?edit=1: skip the rendered view, open the editor,
  // cursor on line one. Rendered empty markdown is a blank page anyway.
  if (new URLSearchParams(location.search).get('edit') === '1') {
    LJ.editor(function () {
      if (!editBtn.isConnected) return;
      editBtn.click();
      setTimeout(() => { if (cmEditor) { cmEditor.setCursor(cmEditor.lineCount() - 1, 0); cmEditor.focus(); } }, 30);
    });
  }
}

// ============================================================
// INLINE COMMENT SYSTEM
// Desktop: a margin rail beside the prose, cards parked next to their anchor
// (Google Docs behaviour). Mobile (<=900px): numbered markers + a bottom sheet.
// Comments that can no longer find their anchor text are shown as "text
// changed" rather than silently dropped.
// ============================================================
(function() {
  var fileContent = document.querySelector('.file-content[data-file-path]');
  var mdRendered = document.getElementById('markdown-rendered');
  var rail = document.getElementById('comment-rail');
  if (!fileContent || !mdRendered || !rail) return;

  var filePath = fileContent.dataset.filePath;
  var badge = document.getElementById('comment-badge');

  var MOBILE_MAX = 900;
  var AUTHOR_KEY = 'fe-comment-author';
  var AUTHORS = __FE_COMMENT_AUTHORS__;

  var comments = [];        // server truth
  var placed = {};          // comment id -> {first: mark, last: mark}
  var cards = {};           // comment id -> rail card element
  var orphans = [];         // comment objects whose anchor text is gone
  var composer = null;      // {anchorText, paragraphPrefix, mark, el}
  var order = [];           // ids in reading order, for the mobile < n of N > walk
  var sheetId = null;

  var stack = null, sheet = null, chip = null, addMark = null;

  function isMobile() { return window.innerWidth <= MOBILE_MAX; }
  function isEditing() {
    var ea = document.getElementById('edit-area');
    return !!(ea && ea.style.display !== 'none');
  }

  // --- small helpers ---
  function mk(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  // The composer grows with what is typed. On the rail the
  // cards below are re-parked so the taller box never overlaps them.
  function autoGrow(ta) {
    function fit() {
      ta.style.height = 'auto';
      ta.style.height = (ta.scrollHeight + 2) + 'px';   // +2: the 1px borders
    }
    ta.addEventListener('input', function() {
      fit();
      if (!isMobile() && lastFlow.length) layout(lastFlow);
    });
    requestAnimationFrame(fit);   // a restored draft starts at its full height
  }
  function link(text, cls, fn) {
    var a = mk('a', cls || null, text);
    a.addEventListener('click', function(ev) { ev.preventDefault(); ev.stopPropagation(); fn(); });
    return a;
  }
  function timeAgo(isoStr) {
    if (!isoStr) return '';
    var d = new Date(isoStr);
    if (isNaN(d.getTime())) return '';
    var diff = Math.floor((new Date() - d) / 1000);
    if (diff < 60) return 'just now';
    if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    if (diff < 172800) return 'yesterday';
    if (diff < 604800) return Math.floor(diff / 86400) + 'd ago';
    return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
  }
  function quoted(s) {
    s = (s || '').replace(/\s+/g, ' ').trim();
    if (s.length > 160) s = s.slice(0, 158) + '…';
    return '“' + s + '”';
  }

  // --- author (no auth exists; ask once per browser) ---
  function getAuthor() {
    try { return localStorage.getItem(AUTHOR_KEY) || ''; } catch (e) { return ''; }
  }
  function setAuthor(name) {
    try { localStorage.setItem(AUTHOR_KEY, name); } catch (e) {}
  }

  // --- api ---
  function fetchComments() {
    return fetch('/comments?path=' + encodeURIComponent(filePath))
      .then(function(r) { return r.json(); })
      .then(function(data) { comments = data || []; render(); })
      .catch(function() { comments = []; render(); });
  }
  function postComment(action, payload) {
    payload.path = filePath;
    payload.action = action;
    return fetch('/comments', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    })
    .then(function(r) { return r.json().catch(function() { return { ok: false, error: 'HTTP ' + r.status }; }); })
    .then(function(result) {
      if (result.ok) { comments = result.comments || []; render(); }
      return result;
    });
  }

  // ============================================================
  // Anchoring.
  // The prose is read as one string: every text node in document order, minus
  // our own markers. A comment stores its text plus up to 40 characters either
  // side, so a phrase that appears five times lands on the instance that was
  // selected. Matching ignores whitespace differences, which is what lets a
  // selection run across paragraphs, list items, table cells and inline code.
  // Comments saved before 2026-11-19 have no context; they fall back to
  // paragraph_prefix, then to the first match.
  // ============================================================
  var CTX = 40;
  var WS = /\\s/;

  function squash(s) { return (s || '').replace(/\\s+/g, ' ').trim(); }
  function bare(s) { return (s || '').replace(/\\s+/g, ''); }

  function textSpans(root) {
    var walker = document.createTreeWalker(root || mdRendered, NodeFilter.SHOW_TEXT, {
      acceptNode: function(n) {
        var p = n.parentNode;
        return (p && p.closest && p.closest('.cmt-marker'))
          ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      }
    }, false);
    var spans = [], pos = 0, n;
    while ((n = walker.nextNode())) {
      spans.push({ node: n, start: pos });
      pos += n.nodeValue.length;
    }
    return { spans: spans, length: pos };
  }

  // raw: the prose as one string. norm: whitespace runs collapsed to one space.
  // bare: no whitespace at all (last resort for old anchors whose whitespace
  // came from the browser's idea of a selection, not from the document).
  // map/bmap: index in norm/bare -> index in raw.
  function textIndex(root) {
    var t = textSpans(root), raw = '';
    t.spans.forEach(function(sp) { raw += sp.node.nodeValue; });
    var norm = '', map = [], b = '', bmap = [], inWs = false;
    for (var i = 0; i < raw.length; i++) {
      var ch = raw.charAt(i);
      if (WS.test(ch)) {
        if (!inWs) { norm += ' '; map.push(i); }
        inWs = true;
      } else {
        inWs = false;
        norm += ch; map.push(i);
        b += ch; bmap.push(i);
      }
    }
    return { spans: t.spans, raw: raw, norm: norm, map: map, bare: b, bmap: bmap };
  }

  function allIndexes(hay, needle) {
    var out = [], i = hay.indexOf(needle);
    while (i !== -1) { out.push(i); i = hay.indexOf(needle, i + 1); }
    return out;
  }
  function firstAtOrAfter(map, raw) {
    var lo = 0, hi = map.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (map[mid] < raw) lo = mid + 1; else hi = mid; }
    return lo;
  }
  function commonSuffix(a, b) {
    var n = 0;
    while (n < a.length && n < b.length && a.charAt(a.length - 1 - n) === b.charAt(b.length - 1 - n)) n++;
    return n;
  }
  function commonPrefix(a, b) {
    var n = 0;
    while (n < a.length && n < b.length && a.charAt(n) === b.charAt(n)) n++;
    return n;
  }

  function blockFor(node, root) {
    root = root || mdRendered;
    var block = node && node.nodeType === 3 ? node.parentNode : node;
    while (block && block !== root) {
      if (block.tagName && /^(P|LI|H[1-6]|BLOCKQUOTE|DIV|TD|TH)$/.test(block.tagName)) return block;
      block = block.parentNode;
    }
    return null;
  }
  function nodeAtRaw(idx, rawPos) {
    var sp = idx.spans, lo = 0, hi = sp.length - 1;
    while (lo < hi) { var mid = (lo + hi + 1) >> 1; if (sp[mid].start <= rawPos) lo = mid; else hi = mid - 1; }
    return sp.length ? sp[lo].node : null;
  }

  // c: {anchor_text, context_before, context_after, occurrence, paragraph_prefix}
  // -> {start, end} raw offsets, or null when the text is no longer there.
  function locate(idx, c) {
    var needle = squash(c.anchor_text);
    if (!needle) return null;
    var hay = idx.norm, map = idx.map;
    var hits = allIndexes(hay, needle);
    if (!hits.length) {
      needle = bare(needle); hay = idx.bare; map = idx.bmap;
      hits = needle ? allIndexes(hay, needle) : [];
      if (!hits.length) return null;
    }
    var best = hits[0];
    if (hits.length > 1) {
      var before = bare(c.context_before), after = bare(c.context_after);
      var pp = squash(c.paragraph_prefix);
      var occ = typeof c.occurrence === 'number' ? c.occurrence : -1;
      var bestScore = -1;
      hits.forEach(function(h, k) {
        var score = 0;
        if (before || after) {
          var hb = bare(hay.slice(Math.max(0, h - before.length - 20), h));
          var ha = bare(hay.slice(h + needle.length, h + needle.length + after.length + 20));
          score = commonSuffix(hb, before) + commonPrefix(ha, after);
        } else if (pp) {
          var blk = blockFor(nodeAtRaw(idx, map[h]));
          if (blk && squash(blk.textContent).indexOf(pp) === 0) score = 1;
        }
        if (k === occ) score += 0.5;   // tie-break: same position as when saved
        if (score > bestScore) { bestScore = score; best = h; }
      });
    }
    return { start: map[best], end: map[best + needle.length - 1] + 1 };
  }

  // Wrap raw [start, end) in <mark>s, one per text node. Whitespace-only nodes
  // that sit between blocks (inside <ul>, <tr>, or the prose root) are left
  // alone: a <mark> there is invalid markup and draws stray underlines.
  var BETWEEN_BLOCKS = /^(UL|OL|TABLE|THEAD|TBODY|TFOOT|TR|BLOCKQUOTE|DIV|DETAILS|SECTION)$/;
  function wrapRange(start, end, commentId, extraClass) {
    var spans = textSpans().spans, first = null, last = null;
    for (var i = 0; i < spans.length; i++) {
      var node = spans[i].node, s = spans[i].start, len = node.nodeValue.length;
      if (s + len <= start || s >= end) continue;
      var par = node.parentNode;
      if (!/\\S/.test(node.nodeValue) && (par === mdRendered || BETWEEN_BLOCKS.test(par.tagName))) continue;
      var ls = Math.max(0, start - s), le = Math.min(len, end - s);
      if (ls > 0) { node = node.splitText(ls); }
      if (le - ls < node.nodeValue.length) node.splitText(le - ls);
      var mark = document.createElement('mark');
      mark.className = 'comment-highlight' + (extraClass ? ' ' + extraClass : '');
      mark.dataset.commentId = commentId;
      node.parentNode.insertBefore(mark, node);
      mark.appendChild(node);
      if (!first) first = mark;
      last = mark;
    }
    return first ? { first: first, last: last } : null;
  }

  // A live selection -> what a comment needs to find its way back to it.
  // The anchor text is read from the document, not from sel.toString(): the
  // browser invents tabs and blank lines that the prose does not contain.
  function rawOffsetOf(idx, container, offset) {
    if (container.nodeType === 3) {
      for (var i = 0; i < idx.spans.length; i++) {
        if (idx.spans[i].node === container) return idx.spans[i].start + offset;
      }
    }
    var pt = document.createRange();
    try { pt.setStart(container, offset); } catch (e) { return -1; }
    pt.collapse(true);
    for (var j = 0; j < idx.spans.length; j++) {
      if (pt.comparePoint(idx.spans[j].node, 0) >= 0) return idx.spans[j].start;
    }
    return idx.raw.length;
  }
  function captureSelection(range) {
    var idx = textIndex();
    var s = rawOffsetOf(idx, range.startContainer, range.startOffset);
    var e = rawOffsetOf(idx, range.endContainer, range.endOffset);
    if (s < 0 || e < 0) return null;
    return describeRange(idx, s, e, mdRendered);
  }
  // raw [s, e) of an index -> the anchor fields a comment stores
  function describeRange(idx, s, e, root) {
    while (s < e && WS.test(idx.raw.charAt(s))) s++;
    while (e > s && WS.test(idx.raw.charAt(e - 1))) e--;
    var text = idx.raw.slice(s, e);
    var needle = squash(text);
    if (needle.length < 2) return null;
    var ns = firstAtOrAfter(idx.map, s);
    var block = blockFor(nodeAtRaw(idx, s), root);
    return {
      text: text, start: s, end: e,
      before: squash(idx.raw.slice(Math.max(0, s - CTX * 3), s)).slice(-CTX),
      after: squash(idx.raw.slice(e, e + CTX * 3)).slice(0, CTX),
      occurrence: allIndexes(idx.norm, needle).filter(function(h) { return h < ns; }).length,
      prefix: block ? (block.textContent || '').substring(0, 100) : ''
    };
  }

  // ============================================================
  // Comments while editing.
  // Comments anchor to the rendered text, but the editor shows markdown source.
  // sourceView() renders the editor's text one top-level block at a time
  // (marked.lexer gives each block's source), so every rendered character can be
  // traced to a source character inside its block by a forward scan that skips
  // markup. The same anchor fields are stored either way, so a comment made in
  // the editor lands on the same words in the reading view, and back.
  // ============================================================
  var cmMarks = [];
  function cmInstance() {
    var el = document.getElementById('cm-editor');
    return (isEditing() && el && el._cm) ? el._cm : null;
  }
  function clearCmMarks() {
    cmMarks.forEach(function(m) { m.clear(); });
    cmMarks = [];
  }

  // Source spans that render to no text of their own: images, link targets,
  // HTML tags, reference definitions. Blanked before the scan so rendered
  // letters are never matched inside a URL.
  var MASKS = [/!\\[[^\\]]*\\]\\([^)]*\\)/g, /\\]\\([^)]*\\)/g, /<\\/?[A-Za-z][^>]*>/g, /^ {0,3}\\[[^\\]]+\\]:.*$/gm];

  var srcCache = null;
  function sourceView(value) {
    if (srcCache && srcCache.value === value) return srcCache;
    var split = splitFrontmatter(value);
    var bodyStart = value.length - split.body.length;
    var host = document.createElement('div'), blocks = [];
    function add(html, a, b) {
      var d = document.createElement('div');
      d.innerHTML = html;
      host.appendChild(d);
      blocks.push({ el: d, srcStart: a, srcEnd: b, rs: -1, re: -1, rmap: null });
    }
    if (split.fm) add(frontmatterHtml(split.fm), 0, bodyStart);
    var tokens = [];
    try { tokens = marked.lexer(split.body); } catch (e) { tokens = []; }
    var cur = 0;
    tokens.forEach(function(tok) {
      if (!tok.raw) return;
      var at = split.body.indexOf(tok.raw, cur);
      if (at === -1) return;
      cur = at + tok.raw.length;
      if (tok.type === 'space') return;
      var one = [tok];
      one.links = tokens.links || {};
      var html;
      try { html = marked.parser(one); } catch (e) { return; }
      add(html, bodyStart + at, bodyStart + cur);
    });
    var idx = textIndex(host);
    var byEl = new Map();
    blocks.forEach(function(b) { byEl.set(b.el, b); });
    idx.spans.forEach(function(sp) {
      var n = sp.node;
      while (n && n.parentNode !== host) n = n.parentNode;
      var b = n && byEl.get(n);
      if (!b) return;
      if (b.rs < 0) b.rs = sp.start;
      b.re = sp.start + sp.node.nodeValue.length;
    });
    srcCache = { value: value, host: host, idx: idx, blocks: blocks };
    return srcCache;
  }

  // rendered char i of block b -> absolute source offset, or -1 (whitespace, or
  // a character the source spells differently, like &amp;)
  function alignBlock(sv, b) {
    if (b.rmap) return b.rmap;
    var R = sv.idx.raw.slice(b.rs, b.re);
    var S = sv.value.slice(b.srcStart, b.srcEnd);
    MASKS.forEach(function(re) {
      S = S.replace(re, function(m) { return new Array(m.length + 1).join('\\u0000'); });
    });
    var rmap = new Array(R.length), j = 0;
    for (var i = 0; i < R.length; i++) {
      var ch = R.charAt(i);
      if (WS.test(ch)) { rmap[i] = -1; continue; }
      var k = S.indexOf(ch, j);
      if (k === -1 || k - j > 400) { rmap[i] = -1; continue; }
      rmap[i] = b.srcStart + k;
      j = k + 1;
    }
    b.rmap = rmap;
    return rmap;
  }
  function renderedToSource(sv, s, e) {
    var from = -1, to = -1;
    sv.blocks.forEach(function(b) {
      if (b.rs < 0 || b.re <= s || b.rs >= e) return;
      var rm = alignBlock(sv, b);
      for (var i = Math.max(s, b.rs); i < Math.min(e, b.re); i++) {
        var v = rm[i - b.rs];
        if (v < 0) continue;
        if (from < 0) from = v;
        to = v + 1;
      }
    });
    return from < 0 ? null : { from: from, to: to };
  }
  function sourceToRendered(sv, from, to) {
    var s = -1, e = -1;
    sv.blocks.forEach(function(b) {
      if (b.rs < 0 || b.srcEnd <= from || b.srcStart >= to) return;
      var rm = alignBlock(sv, b);
      for (var i = 0; i < rm.length; i++) {
        var v = rm[i];
        if (v >= from && v < to) { if (s < 0) s = b.rs + i; e = b.rs + i + 1; }
      }
    });
    return s < 0 ? null : { start: s, end: e };
  }

  // Anchor every unresolved comment (and an open composer) into the editor.
  function anchorInEditor(cm) {
    var sv = sourceView(cm.getValue()), at = {};
    comments.forEach(function(c) {
      if (c.resolved) return;
      var hit = c.anchor_text ? locate(sv.idx, c) : null;
      var src = hit ? renderedToSource(sv, hit.start, hit.end) : null;
      if (src) at[c.id] = src; else orphans.push(c);
    });
    comments.forEach(function(c) {
      if (!at[c.id]) return;
      var m = cm.markText(cm.posFromIndex(at[c.id].from), cm.posFromIndex(at[c.id].to),
        { className: 'comment-highlight', attributes: { 'data-comment-id': c.id } });
      cmMarks.push(m);
      placed[c.id] = { cm: m };
    });
    if (composer) {
      var src = composer.src;
      if (!src) {
        var hit = locate(sv.idx, asAnchor(composer));
        src = hit ? renderedToSource(sv, hit.start, hit.end) : null;
      }
      composer.cmMark = src ? cm.markText(cm.posFromIndex(src.from), cm.posFromIndex(src.to),
        { className: 'comment-highlight pending' }) : null;
      if (composer.cmMark) cmMarks.push(composer.cmMark);
      composer.mark = null;
      composer.el = null;
    }
  }

  // Viewport top of an anchor: a <mark> in the prose, or a CodeMirror mark.
  function topOf(p) {
    if (!p) return null;
    if (p.cm) {
      var f = p.cm.find(), cm = cmInstance();
      return (f && cm) ? cm.charCoords(f.from, 'window').top : null;
    }
    return p.first ? p.first.getBoundingClientRect().top : null;
  }
  function composerTop() {
    if (!composer) return null;
    if (composer.cmMark) return topOf({ cm: composer.cmMark });
    return composer.mark ? composer.mark.getBoundingClientRect().top : null;
  }

  // Editor selection -> the same add mark as the prose, parked in the gap
  // between the editor and the rail so it never covers the text.
  function checkEditorSelection() {
    var cm = cmInstance();
    if (!cm || !cm.somethingSelected()) { hideAddMark(); return; }
    var from = cm.indexFromPos(cm.getCursor('from')), to = cm.indexFromPos(cm.getCursor('to'));
    var sv = sourceView(cm.getValue());
    var r = sourceToRendered(sv, from, to);
    var d = r ? describeRange(sv.idx, r.start, r.end, sv.host) : null;
    if (!d) { hideAddMark(); return; }
    d.src = { from: from, to: to };
    var startC = cm.charCoords(cm.getCursor('from'), 'window');
    var endC = cm.charCoords(cm.getCursor('to'), 'window');
    d.top = startC.top;

    ensureAddMark();
    var touch = isMobile();
    addMark.classList.toggle('touch', touch);
    addMark._data = d;
    addMark.style.display = 'block';
    var mw = addMark.offsetWidth || (touch ? 44 : 26);
    var mh = addMark.offsetHeight || (touch ? 44 : 26);
    var left, top;
    if (touch) {
      left = endC.left - mw / 2;
      top = endC.bottom + 12;
      if (top + mh > window.innerHeight - 8) top = startC.top - mh - 12;
    } else {
      left = cm.getWrapperElement().getBoundingClientRect().right + 5;
      top = (endC.top + endC.bottom) / 2 - mh / 2;
    }
    addMark.style.left = Math.max(8, Math.min(left, window.innerWidth - mw - 8)) + 'px';
    addMark.style.top = Math.max(8, Math.min(top, window.innerHeight - mh - 8)) + 'px';
  }

  // Wired once per editor instance.
  var lastFlow = [];
  function wireEditor(cm) {
    if (cm._ljComments) return;
    cm._ljComments = true;
    var selT = null, flowT = null, anchorT = null;
    cm.on('cursorActivity', function() {
      clearTimeout(selT);
      if (!cm.somethingSelected()) { hideAddMark(); return; }
      selT = LJ.after(180, checkEditorSelection);
    });
    // Marks ride along with typing; the cards follow them, and the anchors are
    // re-found once typing pauses (an edit can orphan a comment, or restore one).
    cm.on('changes', function() {
      clearTimeout(flowT);
      flowT = LJ.after(120, function() { if (!isMobile() && lastFlow.length && cmInstance()) layout(lastFlow); });
      clearTimeout(anchorT);
      anchorT = LJ.after(1500, function() { if (cmInstance() && !composer) render(); });
    });
    cm.getWrapperElement().addEventListener('click', function(e) {
      var m = e.target.closest && e.target.closest('.comment-highlight[data-comment-id]');
      if (!m) return;
      var id = m.getAttribute('data-comment-id');
      if (isMobile()) { openSheet(id); return; }
      if (!cards[id]) return;
      warm(id, true);
      setTimeout(function() { warm(id, false); }, 1400);
    });
  }

  function clearMarks() {
    Array.prototype.slice.call(mdRendered.querySelectorAll('.cmt-marker'))
      .forEach(function(m) { m.remove(); });
    var marks = Array.prototype.slice.call(mdRendered.querySelectorAll('mark.comment-highlight'));
    marks.forEach(function(m) {
      var parent = m.parentNode;
      if (!parent) return;
      while (m.firstChild) parent.insertBefore(m.firstChild, m);
      parent.removeChild(m);
      parent.normalize();
    });
  }

  // The page scrolls inside .main on desktop and the document on phones.
  function scrollBox() {
    var m = document.querySelector('.main');
    if (m && m.scrollHeight > m.clientHeight + 1) return m;
    return document.scrollingElement || document.documentElement;
  }

  // ============================================================
  // Render
  // ============================================================
  function updateBadge() {
    if (!badge) return;
    var unresolved = comments.filter(function(c) { return !c.resolved; }).length;
    var total = comments.length;
    if (total === 0) { badge.style.display = 'none'; return; }
    badge.style.display = 'inline-block';
    if (unresolved > 0) {
      badge.textContent = unresolved + ' comment' + (unresolved === 1 ? '' : 's');
      badge.style.color = 'var(--accent)';
    } else {
      badge.textContent = total + ' resolved';
      badge.style.color = 'var(--text-tertiary)';
    }
  }

  function asAnchor(comp) {
    return { anchor_text: comp.anchorText, context_before: comp.before, context_after: comp.after,
             occurrence: comp.occurrence, paragraph_prefix: comp.paragraphPrefix };
  }

  function render() {
    var ta0 = composer && composer.el ? composer.el.querySelector('textarea') : null;
    var pendingValue = ta0 ? ta0.value : (composer && composer.draft) || null;
    var hadFocus = !!(ta0 && document.activeElement === ta0);

    // Everything below rebuilds marks and cards in place. None of it should move
    // the page, so remember where the reader is and put them back afterwards.
    // The rail keeps its height while it is empty: a page that briefly gets
    // shorter than the scroll position snaps the reader upwards.
    var box = scrollBox(), boxTop = box.scrollTop;
    rail.style.minHeight = rail.offsetHeight + 'px';

    clearMarks();
    clearCmMarks();
    placed = {}; cards = {}; orphans = []; order = [];
    rail.innerHTML = '';
    rail.style.display = '';

    var cm = cmInstance();
    if (cm) { wireEditor(cm); anchorInEditor(cm); }
    else {
    // 1. locate every unresolved comment on one reading of the prose, then wrap.
    //    Wrapping splits text nodes but never changes the text, so the offsets hold.
    var idx = textIndex(), at = {};
    comments.forEach(function(c) {
      if (c.resolved) return;
      var hit = c.anchor_text ? locate(idx, c) : null;
      if (hit) at[c.id] = hit; else orphans.push(c);
    });
    comments.forEach(function(c) {
      if (!at[c.id]) return;
      var m = wrapRange(at[c.id].start, at[c.id].end, c.id);
      if (m) placed[c.id] = m; else orphans.push(c);
    });

    // 2. re-mark the in-flight selection by its offsets (the prose has not changed
    //    since it was made), so the composer stays on the instance that was picked.
    if (composer) {
      var span = idx.raw.slice(composer.start, composer.end) === composer.anchorText
        ? { start: composer.start, end: composer.end } : locate(idx, asAnchor(composer));
      var pm = span ? wrapRange(span.start, span.end, '__pending', 'pending') : null;
      composer.mark = pm ? pm.first : null;
      composer.cmMark = null;
      composer.el = null;
    }
    }   // end prose branch

    var anchoredIds = comments
      .filter(function(c) { return !c.resolved && placed[c.id]; })
      .sort(function(a, b) { return (topOf(placed[a.id]) || 0) - (topOf(placed[b.id]) || 0); })
      .map(function(c) { return c.id; });

    order = anchoredIds.concat(orphans.map(function(c) { return c.id; }));

    if (isMobile()) {
      rail.classList.add('empty');
      rail.style.minHeight = '';
      document.body.classList.remove('has-comments');   // no rail on mobile
      if (!cm) renderMarkers(anchoredIds);
      renderMobileChrome();
    } else {
      rail.classList.remove('empty');
      buildRail(anchoredIds, pendingValue);
      hideSheet();
    }
    updateBadge();

    // 3. put the reader back. When the composer has just opened, keep the
    //    selected text exactly where it was on screen, even if opening the rail
    //    reflowed the prose (it narrows when an outline is showing).
    box.scrollTop = boxTop;
    if (replyFocus && !isMobile()) {
      var rc = rail.querySelector('.cmt-card[data-comment-id="' + replyFocus + '"]');
      if (rc) {
        focusReply(rc);
        var rr = rc.getBoundingClientRect();
        if (rr.bottom > window.innerHeight - 16) {
          box.scrollTop += Math.min(rr.bottom - window.innerHeight + 32, Math.max(0, rr.top - 80));
        }
      } else replyFocus = null;
    }
    var ct = composerTop();
    if (composer && ct !== null && composer.keepTop != null) {
      box.scrollTop += ct - composer.keepTop;
      composer.keepTop = null;
    }
    if (composer && composer.el && (composer.focus || hadFocus)) {
      var ta = composer.el.querySelector('textarea');
      if (ta) {
        ta.focus({ preventScroll: true });
        if (composer.focus) { var v = ta.value.length; ta.setSelectionRange(v, v); }
      }
      composer.focus = false;
      // Cards above can push the composer down; bring it into view only if it is
      // off screen, and only as far as needed.
      var r = composer.el.getBoundingClientRect(), vh = window.innerHeight;
      if (r.bottom > vh - 16) box.scrollTop += Math.min(r.bottom - vh + 32, Math.max(0, r.top - 80));
    }
  }

  function byId(id) {
    for (var i = 0; i < comments.length; i++) if (comments[i].id === id) return comments[i];
    return null;
  }

  // ---------- desktop rail ----------
  function buildRail(anchoredIds, pendingValue) {
    var flow = [];

    anchoredIds.forEach(function(id) {
      var c = byId(id);
      var card = makeCard(c, 'anchored');
      card._top = (function(p) { return function() { return topOf(p); }; })(placed[id]);
      cards[id] = card;
      rail.appendChild(card);
      flow.push(card);
    });

    if (composer) {
      var comp = makeComposer(pendingValue);
      composer.el = comp;
      if (composer.mark || composer.cmMark) comp._top = composerTop;
      rail.appendChild(comp);
      flow.push(comp);
    }

    flow.sort(function(a, b) {
      var at = a._top ? a._top() : 1e9;
      var bt = b._top ? b._top() : 1e9;
      return at - bt;
    });

    if (orphans.length) {
      var sec = mk('div', 'cmt-section');
      sec.appendChild(mk('div', 'hd',
        orphans.length + ' comment' + (orphans.length === 1 ? '' : 's') + ' · text changed'));
      orphans.forEach(function(c) { sec.appendChild(makeCard(c, 'orphan')); });
      rail.appendChild(sec);
      flow.push(sec);
    }

    var resolved = comments.filter(function(c) { return c.resolved; });
    if (resolved.length) {
      var rsec = mk('div', 'cmt-section quiet');
      rsec.appendChild(mk('div', 'hd', resolved.length + ' resolved'));
      resolved.forEach(function(c) { rsec.appendChild(makeCard(c, 'resolved')); });
      rail.appendChild(rsec);
      flow.push(rsec);
    }

    // Nothing to show: drop the divider rather than leave a stray rule down the page.
    rail.classList.toggle('empty', flow.length === 0);
    // Drives the three-column media queries — only compete with the outline for
    // the gutter when the rail actually has something in it. Toggled before
    // layout() so the cards are parked against the resulting width.
    document.body.classList.toggle('has-comments', flow.length > 0);
    lastFlow = flow;
    layout(flow);   // focus is render()'s job, after the scroll is restored
  }

  function layout(flow) {
    var railTop = rail.getBoundingClientRect().top;
    var cursor = 0;
    flow.forEach(function(item) {
      var top;
      var t = item._top ? item._top() : null;
      if (t !== null && t !== undefined) top = t - railTop - 2;
      else top = cursor + 34;
      if (top < cursor) top = cursor;
      item.style.top = top + 'px';
      cursor = top + item.offsetHeight + 14;
    });
    rail.style.minHeight = (cursor + 20) + 'px';
  }

  function whoRow(c, extra) {
    var who = mk('div', 'who');
    who.appendChild(mk('span', null, c.author || ''));   // no author on older comments
    var when = mk('span', 'when');
    when.textContent = timeAgo(c.timestamp);
    if (extra) {
      when.textContent = when.textContent + ' · ';
      when.appendChild(extra);
    }
    who.appendChild(when);
    return who;
  }

  // ---------- replies (2026-11-30) ----------
  // replyDraft[commentId] exists while that comment's reply box is open and
  // holds what has been typed, so a re-render (another save, a resize, the
  // editor re-anchoring) never loses it.
  var replyDraft = {}, replyFocus = null;

  function threadEl(c) {
    var rs = c.replies || [];
    if (!rs.length) return null;
    var wrap = mk('div', 'cmt-replies');
    rs.forEach(function(r) {
      var el = mk('div', 'cmt-reply');
      var who = whoRow(r, null);
      // the separator lives inside the link, so nothing dangles while it is hidden
      who.querySelector('.when').appendChild(link(' · delete', 'del', function() {
        postComment('delete_reply', { id: c.id, reply_id: r.id });
      }));
      el.appendChild(who);
      el.appendChild(mk('div', 'body', r.comment || ''));
      wrap.appendChild(el);
    });
    return wrap;
  }
  function openReply(id) {
    if (!(id in replyDraft)) replyDraft[id] = '';
    replyFocus = id;
    if (isMobile()) openSheet(id); else render();
  }
  function closeReply(id) {
    delete replyDraft[id];
    if (isMobile()) openSheet(id); else render();
  }
  function sendReply(id) {
    var text = (replyDraft[id] || '').trim();
    if (!text) { closeReply(id); return; }
    var payload = { id: id, comment: text };
    var author = getAuthor();
    if (author) payload.author = author;
    delete replyDraft[id];
    function failed(why) {
      replyDraft[id] = text; replyFocus = id;   // never eat what was typed
      window.alert('Reply not saved (' + (why || 'server error') + '). Your text is back in the box.');
      if (isMobile()) openSheet(id); else render();
    }
    postComment('reply', payload).then(function(res) {
      if (!res || !res.ok) failed(res && res.error);
    }, function() { failed('network error'); });
  }
  function replyBox(id) {
    var box = mk('div', 'cmt-replybox');
    if (!getAuthor()) {
      var pick = mk('div', 'cmt-who-pick');
      pick.appendChild(mk('span', null, 'Replying as'));
      AUTHORS.forEach(function(name) {
        var b = mk('button', 'cmt-btn', name);
        b.addEventListener('click', function() { setAuthor(name); openReply(id); });
        pick.appendChild(b);
      });
      box.appendChild(pick);
    }
    var ta = mk('textarea');
    ta.placeholder = 'Reply…';
    ta.value = replyDraft[id] || '';
    ta.addEventListener('input', function() { replyDraft[id] = ta.value; });
    ta.addEventListener('keydown', function(e) {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); sendReply(id); }
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeReply(id); }
    });
    box.appendChild(ta);
    autoGrow(ta);
    var btns = mk('div', 'btns');
    var cancel = mk('button', 'cmt-btn', 'Cancel');
    cancel.addEventListener('click', function() { closeReply(id); });
    var send = mk('button', 'cmt-btn primary', 'Reply');
    send.addEventListener('click', function() { sendReply(id); });
    btns.appendChild(cancel); btns.appendChild(send);
    box.appendChild(btns);
    return box;
  }
  function focusReply(scope) {
    if (!replyFocus) return;
    var ta = scope.querySelector('.cmt-replybox textarea');
    if (ta) {
      ta.focus({ preventScroll: true });
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
    replyFocus = null;
  }

  function makeCard(c, kind) {
    var cls = 'cmt-card' + (kind === 'orphan' ? ' orphan' : kind === 'resolved' ? ' resolved' : '');
    var card = mk('div', cls);
    card.dataset.commentId = c.id;

    if (kind === 'orphan') card.appendChild(mk('span', 'cmt-tag', 'anchor no longer in file'));
    card.appendChild(whoRow(c, kind === 'resolved' ? mk('span', 'cmt-check', 'resolved') : null));
    card.appendChild(mk('div', 'body', c.comment || ''));

    if (kind === 'orphan' && c.anchor_text) {
      card.appendChild(mk('div', 'quote', quoted(c.anchor_text)));
    }
    var thread = threadEl(c);
    if (thread) card.appendChild(thread);
    var replying = kind !== 'resolved' && (c.id in replyDraft);
    if (replying) card.appendChild(replyBox(c.id));

    var foot = mk('div', 'foot');
    if (kind === 'resolved') {
      foot.appendChild(link('Reopen', null, function() { postComment('unresolve', { id: c.id }); }));
    } else {
      if (!replying) foot.appendChild(link('Reply', null, function() { openReply(c.id); }));
      foot.appendChild(link('Resolve', null, function() { postComment('resolve', { id: c.id }); }));
    }
    foot.appendChild(link('Delete', 'danger', function() { postComment('delete', { id: c.id }); }));
    card.appendChild(foot);

    if (kind === 'anchored') {
      card.addEventListener('mouseenter', function() { warm(c.id, true); });
      card.addEventListener('mouseleave', function() { warm(c.id, false); });
    }
    return card;
  }

  function makeComposer(pendingValue) {
    var card = mk('div', 'cmt-card composer');
    var author = getAuthor();

    if (!author) {
      var pick = mk('div', 'cmt-who-pick');
      pick.appendChild(mk('span', null, 'Commenting as'));
      AUTHORS.forEach(function(name) {
        var b = mk('button', 'cmt-btn', name);
        b.addEventListener('click', function() { setAuthor(name); render(); });
        pick.appendChild(b);
      });
      card.appendChild(pick);
    } else {
      var who = mk('div', 'who');
      who.appendChild(mk('span', null, author));
      who.appendChild(mk('span', 'when', 'now'));
      card.appendChild(who);
    }

    var ta = mk('textarea');
    ta.placeholder = 'Comment on the selected text…';
    if (pendingValue) ta.value = pendingValue;
    if (composer && composer.anchorText) ta.title = composer.anchorText;
    card.appendChild(ta);
    autoGrow(ta);

    var btns = mk('div', 'btns');
    var cancel = mk('button', 'cmt-btn', 'Cancel');
    cancel.addEventListener('click', cancelComposer);
    var save = mk('button', 'cmt-btn primary', 'Save');
    save.addEventListener('click', saveComposer);
    btns.appendChild(cancel); btns.appendChild(save);
    card.appendChild(btns);

    ta.addEventListener('keydown', function(e) {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); saveComposer(); }
      if (e.key === 'Escape') { e.preventDefault(); cancelComposer(); }
    });
    return card;
  }

  function warm(id, on) {
    var card = cards[id];
    if (card) {
      card.classList.toggle('warm', on);
      card.classList.toggle('active', on);
    }
    Array.prototype.slice.call(document.querySelectorAll(
      '#markdown-rendered mark.comment-highlight[data-comment-id="' + id + '"], ' +
      '#cm-editor .comment-highlight[data-comment-id="' + id + '"]'
    )).forEach(function(m) { m.classList.toggle('warm', on); });
  }

  // ---------- composer lifecycle ----------
  // d is what captureSelection() returned when the add mark was shown.
  function composerFrom(d) {
    return { anchorText: d.text, start: d.start, end: d.end, before: d.before, after: d.after,
             occurrence: d.occurrence, paragraphPrefix: d.prefix, keepTop: d.top,
             src: d.src || null, mark: null, cmMark: null, el: null, focus: true, draft: null };
  }
  function openComposer(d) {
    composer = composerFrom(d);
    render();
  }
  function cancelComposer() {
    composer = null;
    hideSheet();
    render();
  }
  function saveComposer() {
    if (!composer) return;
    var ta = composer.el ? composer.el.querySelector('textarea')
                         : (sheet ? sheet.querySelector('textarea') : null);
    var text = ta ? ta.value.trim() : '';
    if (!text) { cancelComposer(); return; }
    var saved = composer;
    var payload = {
      anchor_text: saved.anchorText,
      paragraph_prefix: saved.paragraphPrefix || '',
      context_before: saved.before || '',
      context_after: saved.after || '',
      occurrence: saved.occurrence,
      comment: text
    };
    var author = getAuthor();
    if (author) payload.author = author;
    composer = null;
    hideSheet();
    // A failed save must not eat what was typed: reopen with the text in it.
    function failed(why) {
      window.alert('Comment not saved (' + (why || 'server error') + '). Your text is back in the box.');
      saved.draft = text; saved.focus = true; saved.keepTop = null;
      composer = saved;
      if (isMobile()) openMobileComposer(saved, text); else render();
    }
    postComment('add', payload).then(function(res) {
      if (!res || !res.ok) failed(res && res.error);
    }, function() { failed('network error'); });
  }
  // ---------- mobile ----------
  function renderMarkers(anchoredIds) {
    anchoredIds.forEach(function(id, i) {
      var hit = placed[id];
      if (!hit || !hit.last || !hit.last.parentNode) return;
      var m = mk('span', 'cmt-marker', String(i + 1));
      m.dataset.commentId = id;
      hit.last.parentNode.insertBefore(m, hit.last.nextSibling);
    });
  }

  function ensureStack() {
    if (stack) return;
    stack = mk('div', 'cmt-bottomstack');
    chip = mk('div', 'cmt-chip');
    chip.addEventListener('click', function() {
      if (orphans.length) openSheet(orphans[0].id);
    });
    sheet = mk('div', 'cmt-sheet');
    stack.appendChild(chip);
    stack.appendChild(sheet);
    document.body.appendChild(stack);
  }

  function renderMobileChrome() {
    ensureStack();
    if (orphans.length) {
      chip.innerHTML = '';
      chip.appendChild(mk('span', 'n', String(orphans.length)));
      chip.appendChild(mk('span', null,
        'comment' + (orphans.length === 1 ? '' : 's') + ' · text changed'));
      chip.style.display = '';
    } else {
      chip.style.display = 'none';
    }
    if (sheetId && byId(sheetId)) openSheet(sheetId);
    else if (!composer) hideSheet();
  }

  function hideSheet() {
    sheetId = null;
    if (!stack) return;
    // With no sheet up the chip is the only way to reach orphans, so keep it.
    if (isMobile() && orphans.length) {
      sheet.innerHTML = '';
      sheet.style.display = 'none';
      if (chip) chip.style.display = '';
      stack.style.display = 'block';
    } else {
      stack.style.display = 'none';
    }
  }

  function openSheet(id) {
    ensureStack();
    var c = byId(id);
    if (!c) { hideSheet(); return; }
    sheetId = id;
    sheet.innerHTML = '';
    sheet.style.display = '';
    sheet.appendChild(mk('div', 'grip'));
    sheet.appendChild(whoRow(c, null));
    if (c.anchor_text) sheet.appendChild(mk('div', 'quote', quoted(c.anchor_text)));
    if (!placed[id] && c.anchor_text) sheet.appendChild(mk('span', 'cmt-tag', 'anchor no longer in file'));
    sheet.appendChild(mk('div', 'body', c.comment || ''));
    var thread = threadEl(c);
    if (thread) sheet.appendChild(thread);
    var replying = !c.resolved && (id in replyDraft);
    if (replying) sheet.appendChild(replyBox(id));

    var acts = mk('div', 'acts');
    if (c.resolved) acts.appendChild(link('Reopen', null, function() { postComment('unresolve', { id: id }); }));
    else {
      if (!replying) acts.appendChild(link('Reply', null, function() { openReply(id); }));
      acts.appendChild(link('Resolve', null, function() { postComment('resolve', { id: id }); }));
    }
    acts.appendChild(link('Delete', null, function() { sheetId = null; postComment('delete', { id: id }); }));
    acts.appendChild(link('Close', null, hideSheet));

    var pos = order.indexOf(id);
    if (order.length > 1 && pos !== -1) {
      var nav = mk('div', 'nav');
      nav.appendChild(link('‹', null, function() {
        openSheet(order[(pos - 1 + order.length) % order.length]);
      }));
      nav.appendChild(mk('span', null, (pos + 1) + ' of ' + order.length));
      nav.appendChild(link('›', null, function() {
        openSheet(order[(pos + 1) % order.length]);
      }));
      acts.appendChild(nav);
    }
    sheet.appendChild(acts);
    stack.style.display = 'block';
    focusReply(sheet);
  }

  // d: a captureSelection() result, or a composer being restored after a failed save.
  function openMobileComposer(d, draft) {
    ensureStack();
    composer = d.anchorText !== undefined ? d : composerFrom(d);
    composer.keepTop = null;
    var text = composer.anchorText;
    sheetId = null;
    sheet.innerHTML = '';
    sheet.style.display = '';
    sheet.appendChild(mk('div', 'grip'));

    var author = getAuthor();
    if (!author) {
      var pick = mk('div', 'cmt-who-pick');
      pick.appendChild(mk('span', null, 'Commenting as'));
      AUTHORS.forEach(function(name) {
        var b = mk('button', 'cmt-btn', name);
        b.addEventListener('click', function() {
          var t = sheet.querySelector('textarea');
          setAuthor(name); openMobileComposer(composer, t ? t.value : draft);
        });
        pick.appendChild(b);
      });
      sheet.appendChild(pick);
    } else {
      var who = mk('div', 'who');
      who.appendChild(mk('span', null, author));
      who.appendChild(mk('span', 'when', 'now'));
      sheet.appendChild(who);
    }

    sheet.appendChild(mk('div', 'quote', quoted(text)));
    var ta = mk('textarea');
    ta.placeholder = 'Comment on the selected text…';
    if (draft) ta.value = draft;
    sheet.appendChild(ta);
    autoGrow(ta);
    var btns = mk('div', 'btns');
    var cancel = mk('button', 'cmt-btn', 'Cancel');
    cancel.addEventListener('click', cancelComposer);
    var save = mk('button', 'cmt-btn primary', 'Comment');
    save.addEventListener('click', saveComposer);
    btns.appendChild(cancel); btns.appendChild(save);
    sheet.appendChild(btns);
    ta.addEventListener('keydown', function(e) {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); saveComposer(); }
    });
    if (chip) chip.style.display = 'none';
    stack.style.display = 'block';
    ta.focus({ preventScroll: true });
  }

  // ---------- selection -> add flow ----------
  // Hand-drawn margin mark: a small speech bubble, stroke-only, currentColor.
  var ADD_MARK_SVG = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" ' +
    'stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M4.2 4.4c-1 .1-1.6.6-1.6 1.6v5.8c0 1 .5 1.5 1.5 1.6h1.1l.1 2.4 2.9-2.4 5.6-.1c1 0 1.6-.5 1.6-1.5V6c0-1-.6-1.6-1.6-1.6z"/>' +
    '<path d="M6.6 8.9h.01M9.8 8.9h.01M13 8.9h.01"/></svg>';

  function ensureAddMark() {
    if (addMark) return;
    // A real <button>: iOS only reliably dispatches activation on natively
    // clickable elements, and it gets keyboard focus for free.
    addMark = mk('button', 'cmt-addmark');
    addMark.type = 'button';
    addMark.innerHTML = ADD_MARK_SVG;
    addMark.title = 'Comment on this selection';
    addMark.setAttribute('aria-label', 'Comment on this selection');
    // Act on press, not click: pointerdown lands BEFORE the tap collapses the
    // selection, so the affordance can never be dismissed by its own activation.
    // The text was captured when the mark was shown, so losing the live
    // selection here costs nothing.
    addMark.addEventListener('pointerdown', activateAddMark);
    addMark.addEventListener('click', function(e) {
      if (!window.PointerEvent) activateAddMark(e);   // fallback only
      else { e.preventDefault(); e.stopPropagation(); }
    });
    document.body.appendChild(addMark);
  }
  function activateAddMark(e) {
    e.preventDefault();
    e.stopPropagation();
    var d = addMark && addMark._data;
    hideAddMark();
    if (!d) return;
    var s = window.getSelection();
    if (s) s.removeAllRanges();
    if (isMobile()) openMobileComposer(d);
    else openComposer(d);
  }
  function hideAddMark() {
    if (addMark) { addMark.style.display = 'none'; addMark._data = null; }
  }

  // One affordance, both platforms. Always either shows or hides — it is the
  // single source of truth for whether a selection is offering a comment, so a
  // selection made for reading or copying can't leave anything behind.
  function checkSelection() {
    var sel = window.getSelection();
    if (isEditing() || !sel || sel.isCollapsed || sel.rangeCount === 0) { hideAddMark(); return; }
    var range = sel.getRangeAt(0);
    // A drag that overshoots the prose (into the rail, past the last line) still
    // counts; captureSelection clips it to the prose. One that starts in the
    // rail is someone copying a comment.
    if (!range.intersectsNode(mdRendered) || rail.contains(range.startContainer)) { hideAddMark(); return; }
    var d = captureSelection(range);
    if (!d) { hideAddMark(); return; }

    // Park the mark by the end of the selection, where the pointer let go. A
    // multi-paragraph selection's bounding box is mostly off screen, so its
    // middle is the wrong place.
    var prose = mdRendered.getBoundingClientRect();
    var rects = Array.prototype.filter.call(range.getClientRects(), function(r) {
      return r.width > 0 && r.height > 0 && r.left < prose.right && r.right > prose.left;
    });
    if (!rects.length) { hideAddMark(); return; }
    var firstR = rects[0], lastR = rects[rects.length - 1];
    d.top = firstR.top;   // the composer keeps this line where it is on screen

    ensureAddMark();
    var touch = isMobile();
    addMark.classList.toggle('touch', touch);
    addMark._data = d;
    addMark.style.display = 'block';

    var mw = addMark.offsetWidth || (touch ? 44 : 26);
    var mh = addMark.offsetHeight || (touch ? 44 : 26);
    var left, top;
    if (touch) {
      // iOS paints its own Copy/Look Up callout directly ABOVE the selection,
      // so sit below it, centred. Fall back above only if there's no room.
      left = lastR.left + lastR.width / 2 - mw / 2;
      top = lastR.bottom + 12;
      if (top + mh > window.innerHeight - 8) top = firstR.top - mh - 12;
    } else {
      // Desktop: just right of the last line, so it never covers the next one.
      left = Math.min(lastR.right, prose.right) + 8;
      top = lastR.top + lastR.height / 2 - mh / 2;
    }
    addMark.style.left = Math.max(8, Math.min(left, window.innerWidth - mw - 8)) + 'px';
    addMark.style.top = Math.max(8, Math.min(top, window.innerHeight - mh - 8)) + 'px';
  }

  // ---------- wiring ----------
  mdRendered.addEventListener('mouseover', function(e) {
    if (isMobile()) return;
    var m = e.target.closest && e.target.closest('mark.comment-highlight');
    if (m && m.dataset.commentId && cards[m.dataset.commentId]) warm(m.dataset.commentId, true);
  });
  mdRendered.addEventListener('mouseout', function(e) {
    if (isMobile()) return;
    var m = e.target.closest && e.target.closest('mark.comment-highlight');
    if (m && m.dataset.commentId) warm(m.dataset.commentId, false);
  });
  mdRendered.addEventListener('click', function(e) {
    var marker = e.target.closest && e.target.closest('.cmt-marker');
    var m = marker || (e.target.closest && e.target.closest('mark.comment-highlight'));
    if (!m || !m.dataset.commentId) return;
    var id = m.dataset.commentId;
    if (id === '__pending') return;
    e.preventDefault();
    if (isMobile()) { openSheet(id); return; }
    var card = cards[id];
    if (!card) return;
    card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    warm(id, true);
    setTimeout(function() { warm(id, false); }, 1400);
  });

  // selectionchange is the ONLY driver. iOS Safari does not deliver mouseup for
  // a long-press selection gesture, so a mouseup-driven affordance simply never
  // appears on a phone — that was the bug. selectionchange fires on every
  // platform, and again on each drag-handle adjustment, so the mark follows a
  // selection being resized instead of going stale. Debounced because it fires
  // continuously while dragging.
  var selTimer = null;
  LJ.on(document, 'selectionchange', function() {
    if (isEditing()) return;   // the editor drives its own (cursorActivity)
    clearTimeout(selTimer);
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) { hideAddMark(); return; }
    selTimer = LJ.after(180, checkSelection);
  });

  // Esc: close the composer, else drop the affordance, else cool any warm card.
  // (Markdown rail only — the .html element-comment overlay has its own handler.)
  LJ.on(document, 'keydown', function(e) {
    if (e.key !== 'Escape') return;
    if (composer) { cancelComposer(); return; }
    if (addMark && addMark.style.display === 'block') {
      hideAddMark();
      var s = window.getSelection();
      if (s) s.removeAllRanges();
      return;
    }
    if (sheetId) { hideSheet(); return; }
    Object.keys(cards).forEach(function(id) { warm(id, false); });
  });

  if (badge) {
    badge.addEventListener('click', function() {
      var first = mdRendered.querySelector('mark.comment-highlight:not(.pending)');
      if (first) first.scrollIntoView({ behavior: 'smooth', block: 'center' });
      else if (orphans.length && rail) rail.scrollIntoView({ behavior: 'smooth', block: 'end' });
    });
  }

  // Phones fire resize whenever the keyboard or the URL bar slides. Nothing
  // moved sideways, so there is nothing to re-park, and re-rendering then used
  // to close the composer sheet mid-typing.
  var resizeTimer = null, lastWidth = window.innerWidth;
  LJ.on(window, 'resize', function() {
    if (isMobile() && window.innerWidth === lastWidth) return;
    lastWidth = window.innerWidth;
    clearTimeout(resizeTimer);
    resizeTimer = LJ.after(150, render);
  });

  // Edit mode hides the prose; the rail and any open sheet must follow it.
  var rendered = document.getElementById('markdown-rendered');
  if (rendered && window.MutationObserver) {
    // Entering or leaving the editor re-renders into whichever view is showing
    // (the editor boots ~10ms after the prose hides, hence the wait).
    LJ.watch(new MutationObserver(function() {
      hideAddMark();
      if (!composer) hideSheet();
      LJ.after(60, render);
    })).observe(rendered, { attributes: true, attributeFilter: ['style'] });
  }

  // --- initialize ---
  LJ.after(100, fetchComments);
  LJ.after(700, function() { if (!isMobile() && !composer) render(); });  // after webfonts settle
})();

// --- Directory listing: filter + sort ---
(function() {
  var controls = document.querySelector('.listing-controls');
  var table = document.querySelector('.listing table');
  if (!controls || !table) return;

  var tbody = table.querySelector('tbody');
  var input = controls.querySelector('.listing-filter');
  var countEl = controls.querySelector('.listing-count');
  var sortBtns = controls.querySelectorAll('.sort-btn');
  var dirKey = controls.getAttribute('data-dirkey') || '';
  var storeKey = 'fe-sort:' + dirKey;

  var ARROW_UP = '↑', ARROW_DOWN = '↓';
  var sortKey = 'name', sortDir = 1;  // 1 = asc, -1 = desc; default name ascending

  function rows() { return Array.prototype.slice.call(tbody.querySelectorAll('tr')); }

  function valFor(tr, key) {
    if (key === 'size') return parseFloat(tr.getAttribute('data-size')) || 0;
    if (key === 'modified') return parseFloat(tr.getAttribute('data-mtime')) || 0;
    return (tr.getAttribute('data-name') || '').toLowerCase();
  }

  function applySort() {
    var rs = rows();
    rs.sort(function(a, b) {
      // Dirs always grouped first
      var ad = a.getAttribute('data-isdir') === '1' ? 0 : 1;
      var bd = b.getAttribute('data-isdir') === '1' ? 0 : 1;
      if (ad !== bd) return ad - bd;
      var av = valFor(a, sortKey), bv = valFor(b, sortKey);
      if (av < bv) return -1 * sortDir;
      if (av > bv) return 1 * sortDir;
      return 0;
    });
    rs.forEach(function(tr) { tbody.appendChild(tr); });
    sortBtns.forEach(function(btn) {
      var k = btn.getAttribute('data-key');
      if (k === sortKey) {
        btn.classList.add('active');
        btn.textContent = k + ' ' + (sortDir === 1 ? ARROW_UP : ARROW_DOWN);
      } else {
        btn.classList.remove('active');
        btn.textContent = k;
      }
    });
  }

  function applyFilter() {
    var q = input.value.trim().toLowerCase();
    var rs = rows(), shown = 0;
    rs.forEach(function(tr) {
      var name = (tr.getAttribute('data-name') || '').toLowerCase();
      var match = !q || name.indexOf(q) !== -1;
      tr.style.display = match ? '' : 'none';
      if (match) shown++;
    });
    countEl.textContent = q ? (shown + ' of ' + rs.length) : '';
  }

  sortBtns.forEach(function(btn) {
    btn.addEventListener('click', function() {
      var k = btn.getAttribute('data-key');
      if (k === sortKey) { sortDir = -sortDir; }
      else { sortKey = k; sortDir = 1; }
      try { localStorage.setItem(storeKey, JSON.stringify({ key: sortKey, dir: sortDir })); } catch (e) {}
      applySort();
    });
  });

  input.addEventListener('input', applyFilter);
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') { input.value = ''; applyFilter(); input.blur(); }
  });

  // Restore last sort for this directory
  try {
    var saved = JSON.parse(localStorage.getItem(storeKey) || 'null');
    if (saved && saved.key) { sortKey = saved.key; sortDir = saved.dir === -1 ? -1 : 1; }
  } catch (e) {}

  applySort();
  // Folder dates corrected after load (below) can change a modified-sort.
  table.addEventListener('lj:resort', function() { if (sortKey === 'modified') applySort(); });
})();

// --- Directory listing: activity-refresh ---
// The server draws folder dates from memory and re-reads the folders after the
// page has gone out. When it says so (data-activity-refresh), ask again shortly
// and correct any date that moved, without a reload.
(function() {
  var listing = document.querySelector('.listing[data-activity-refresh]');
  if (!listing) return;
  var tries = 0;
  function check() {
    fetch(location.pathname + location.search, { headers: { 'Accept': 'text/html' } })
      .then(function(r) { return r.text(); }).then(function(html) {
        if (!listing.isConnected) return;
        var doc = new DOMParser().parseFromString(html, 'text/html');
        var moved = 0;
        doc.querySelectorAll('.listing tr[data-isdir="1"][data-path]').forEach(function(fresh) {
          var tr = listing.querySelector('tr[data-path="' + fresh.getAttribute('data-path').replace(/["\\\\]/g, '\\\\$&') + '"]');
          if (!tr || tr.getAttribute('data-mtime') === fresh.getAttribute('data-mtime')) return;
          tr.setAttribute('data-mtime', fresh.getAttribute('data-mtime'));
          var cell = tr.querySelector('td.date'), freshCell = fresh.querySelector('td.date');
          if (cell && freshCell) cell.replaceWith(document.importNode(freshCell, true));
          moved++;
        });
        var note = listing.querySelector('.listing-note'), freshNote = doc.querySelector('.listing-note');
        if (note && !freshNote) note.remove();
        else if (note && freshNote) note.replaceWith(document.importNode(freshNote, true));
        if (moved) {
          var table = listing.querySelector('table');
          if (table) table.dispatchEvent(new Event('lj:resort'));
        }
        if (doc.querySelector('.listing[data-activity-refresh]') && ++tries < 3) LJ.after(1500, check);
      }).catch(function() {});
  }
  LJ.after(600, check);
})();

// --- Tooltips for anything with data-tip (git strip, badges) ---
(function() {
  var tip = null, showTimer = null, cur = null;
  function el() {
    if (!tip) { tip = document.createElement('div'); tip.className = 'lj-tip'; document.body.appendChild(tip); }
    return tip;
  }
  function place(target) {
    var t = el(), r = target.getBoundingClientRect();
    t.style.left = '0px'; t.style.top = '0px';
    var w = t.offsetWidth, h = t.offsetHeight;
    var left = Math.max(8, Math.min(window.innerWidth - w - 8, r.left + r.width / 2 - w / 2));
    var top = r.bottom + 8;
    if (top + h > window.innerHeight - 8) top = r.top - h - 8;
    t.style.left = left + 'px'; t.style.top = top + 'px';
  }
  function show(target) {
    cur = target;
    var t = el();
    t.textContent = target.getAttribute('data-tip');
    place(target);
    t.classList.add('open');
  }
  function hideTip() { if (showTimer) { clearTimeout(showTimer); showTimer = null; } cur = null; if (tip) tip.classList.remove('open'); }
  document.addEventListener('mouseover', function(e) {
    var target = e.target.closest && e.target.closest('[data-tip]');
    if (!target || target === cur) return;
    hideTip();
    showTimer = setTimeout(function() { show(target); }, 180);
  });
  document.addEventListener('mouseout', function(e) {
    var target = e.target.closest && e.target.closest('[data-tip]');
    if (!target) return;
    if (e.relatedTarget && target.contains(e.relatedTarget)) return;
    hideTip();
  });
  document.addEventListener('mousedown', hideTip, true);
  document.addEventListener('scroll', hideTip, true);
})();

// --- Git strip: actions and the branch menu ---
(function() {
  var listing = document.querySelector('.listing[data-dir]');
  if (!listing || !listing.querySelector('.git-strip')) return;
  var here = listing.getAttribute('data-dir');
  var out = document.getElementById('git-out');
  var menu = null;

  function esc(s) { return String(s).replace(/[&<>"]/g, function(c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function strip() { return listing.querySelector('.git-strip'); }

  function showOut(res) {
    // Only branch switching still uses the raw-command panel.
    out = document.getElementById('git-out');
    out.className = 'git-out';
    out.innerHTML = '<div class="cmd"><span>$ ' + esc(res.command || '') + '</span>' +
      '<span class="rc' + (res.ok ? '' : ' bad') + '">' + (res.ok ? 'ok' : 'exit ' + esc(res.code)) + '</span>' +
      '<button type="button" class="close" title="Dismiss">✕</button></div>' +
      '<pre>' + esc(res.output || res.error || '') + '</pre>';
    out.hidden = false;
    out.querySelector('.close').addEventListener('click', function() { out.hidden = true; });
  }

  // Re-render strip + badges from a fresh copy of the page. Rows may have
  // appeared or vanished (checkout), so on a branch change reload outright.
  function refresh(full) {
    if (full) { location.reload(); return; }
    fetch(location.pathname, { headers: { 'Accept': 'text/html' } }).then(function(r) { return r.text(); }).then(function(html) {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var fresh = doc.querySelector('.git-strip');
      var old = strip();
      if (fresh && old) old.replaceWith(fresh);
      listing.querySelectorAll('tr[data-path]').forEach(function(tr) {
        var path = tr.getAttribute('data-path');
        var freshRow = doc.querySelector('tr[data-path="' + path.replace(/"/g, '\\"') + '"]');
        var ob = tr.querySelector('.git-badge'), nb = freshRow && freshRow.querySelector('.git-badge');
        if (ob) ob.remove();
        if (nb) tr.querySelector('.name').appendChild(nb);
      });
    }).catch(function() {});
  }

  function run(btn, body, full) {
    if (btn.classList.contains('busy')) return;
    btn.classList.add('busy');
    fetch('/api/git/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function(r) { return r.json(); })
      .then(function(res) {
        showOut(res);
        if (res.ok && full) { setTimeout(function() { refresh(true); }, 600); }
        else refresh(false);
      })
      .catch(function(e) { showOut({ command: body.action, ok: false, error: String(e) }); refresh(false); });
  }

  // ---- intents: a Claude session does the work; we show it happening ----
  var job = null, pollTimer = null, clockTimer = null;

  function mdLite(text) {
    // Enough markdown for an agent's closing note: code spans, links, bare URLs, line breaks.
    var h = esc(text);
    h = h.replace(/`([^`]+)`/g, '<code>$1</code>');
    h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    h = h.replace(/(^|[^"'>])(https?:\/\/[^\s<]+)/g, '$1<a href="$2" target="_blank" rel="noopener">$2</a>');
    h = h.replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');
    return h.replace(/\\n/g, '<br>');
  }

  function fmtSecs(s) { s = Math.round(s); return s < 60 ? s + 's' : Math.floor(s / 60) + 'm ' + (s % 60) + 's'; }

  function renderJob() {
    out = document.getElementById('git-out');
    if (!job) return;
    var running = job.state === 'running' || job.state === 'starting';
    var status = job.state === 'needs_input' ? 'needs_input' : (job.state === 'done' ? (job.status || 'UNKNOWN').toLowerCase() : 'running');
    out.className = 'git-out intent ' + status;
    var elapsed = (job.finished || (Date.now() / 1000)) - job.started;

    var head = '<div class="intent-head">' +
      '<span class="intent-dot"></span>' +
      '<span class="intent-title">' + esc(job.label) + '</span>' +
      '<span class="intent-state">' + (
        running ? 'working' :
        status === 'needs_input' ? 'needs you' :
        status === 'success' ? 'done' :
        status === 'failure' ? 'failed' : 'ended without a status') + '</span>' +
      '<span class="intent-clock">' + fmtSecs(elapsed) + '</span>' +
      (running ? '' : '<button type="button" class="close" title="Dismiss">✕</button>') +
      '</div>';

    var feed = '';
    var evs = job.events || [];
    var shown = evs.filter(function(e) { return e.kind !== 'end'; });
    var start = Math.max(0, shown.length - (running ? 6 : 4));
    if (start > 0) feed += '<div class="ev more" data-more="1">' + start + ' earlier steps…</div>';
    shown.forEach(function(e, i) {
      var cls = 'ev ' + e.kind + (i < start ? ' hidden' : '');
      if (e.kind === 'cmd') feed += '<div class="' + cls + '"><span class="t">' + fmtSecs(e.t) + '</span><span class="k">$</span> <span class="body">' + esc(e.desc || e.text) + '</span></div>';
      else if (e.kind === 'tool') feed += '<div class="' + cls + '"><span class="t">' + fmtSecs(e.t) + '</span><span class="k">' + esc(e.text) + '</span> <span class="body">' + esc(e.desc) + '</span></div>';
      else if (e.kind === 'reply') feed += '<div class="' + cls + '"><span class="t">' + fmtSecs(e.t) + '</span><span class="k">you</span> <span class="body">' + esc(e.text) + '</span></div>';
      else if (e.kind === 'say') {
        var last = (!running && i === shown.length - 1);
        if (!last) feed += '<div class="' + cls + '"><span class="t">' + fmtSecs(e.t) + '</span><span class="body">' + esc(e.text.split('\\n')[0]).slice(0, 160) + '</span></div>';
      }
    });
    if (running && !shown.length) feed += '<div class="ev say"><span class="t">' + fmtSecs(elapsed) + '</span><span class="body">starting a session in this repo…</span></div>';

    var finalHtml = '';
    if (!running && (job.final || job.error)) {
      finalHtml = '<div class="intent-final">' + mdLite(job.final || job.error) + '</div>';
    }
    var replyHtml = '';
    if (status === 'needs_input') {
      replyHtml = '<form class="intent-reply"><input type="text" placeholder="your answer…" spellcheck="false" autocomplete="off">' +
                  '<button type="submit" class="btn-save">Reply</button></form>';
    }
    out.innerHTML = head + '<div class="intent-feed">' + feed + '</div>' + finalHtml + replyHtml;
    out.hidden = false;

    var closeBtn = out.querySelector('.close');
    if (closeBtn) closeBtn.addEventListener('click', function() { out.hidden = true; stopPolling(); job = null; setButtons(false); });
    var more = out.querySelector('[data-more]');
    if (more) more.addEventListener('click', function() { out.querySelectorAll('.ev.hidden').forEach(function(e) { e.classList.remove('hidden'); }); more.remove(); });
    var form = out.querySelector('.intent-reply');
    if (form) {
      var inp = form.querySelector('input');
      inp.focus();
      form.addEventListener('submit', function(e) {
        e.preventDefault();
        var answer = inp.value.trim();
        if (!answer) return;
        inp.disabled = true;
        fetch('/api/git/intent/' + job.id + '/reply', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answer: answer }) })
          .then(function(r) { return r.json(); })
          .then(function(j) { if (j.ok) { job = j.job; renderJob(); setButtons(true); poll(); } else { inp.disabled = false; alert(j.error); } });
      });
    }
    setButtons(running);
  }

  function setButtons(busy) {
    var s = strip();
    if (!s) return;
    s.classList.toggle('agent-busy', !!busy);
    s.querySelectorAll('.git-btn').forEach(function(b) {
      b.disabled = !!busy;
      b.classList.toggle('busy', !!busy && job && b.getAttribute('data-intent') === job.intent);
    });
  }

  function stopPolling() { if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; } if (clockTimer) { clearInterval(clockTimer); clockTimer = null; } }

  function poll() {
    stopPolling();
    if (!job) return;
    clockTimer = setInterval(function() {
      var c = out && out.querySelector('.intent-clock');
      if (c && job && (job.state === 'running' || job.state === 'starting')) c.textContent = fmtSecs(Date.now() / 1000 - job.started);
    }, 1000);
    (function tick() {
      fetch('/api/git/intent/' + job.id).then(function(r) { return r.json(); }).then(function(j) {
        if (!j.ok || !job) return;
        var was = job.state;
        job = j.job;
        renderJob();
        if (job.state === 'running' || job.state === 'starting') { pollTimer = setTimeout(tick, 1200); }
        else { stopPolling(); if (was !== job.state) refresh(false); }
      }).catch(function() { pollTimer = setTimeout(tick, 3000); });
    })();
  }

  var RECENT_KEY = 'fe-custom-intents';
  function recents() { try { return JSON.parse(localStorage.getItem(RECENT_KEY) || '[]'); } catch (e) { return []; } }
  function remember(text) {
    var r = recents().filter(function(x) { return x !== text; });
    r.unshift(text);
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(r.slice(0, 6))); } catch (e) {}
  }

  function openComposer(btn) {
    var s = strip();
    if (s.querySelector('.git-compose')) return;
    var box = document.createElement('form');
    box.className = 'git-compose';
    var rec = recents();
    box.innerHTML = '<input type="text" placeholder="what should it do here? e.g. squash the last 3 commits into one" spellcheck="false" autocomplete="off" maxlength="2000">' +
      '<button type="submit" class="git-btn primary">go</button>' +
      '<button type="button" class="git-btn" data-cancel>cancel</button>' +
      (rec.length ? '<div class="git-compose-recent">' + rec.map(function(t) { return '<button type="button" class="recent" data-text="' + esc(t) + '">' + esc(t) + '</button>'; }).join('') + '</div>' : '');
    s.appendChild(box);
    var input = box.querySelector('input');
    input.focus();
    function close() { box.remove(); }
    box.querySelector('[data-cancel]').addEventListener('click', close);
    box.addEventListener('click', function(e) {
      var r = e.target.closest('.recent');
      if (r) { input.value = r.getAttribute('data-text'); input.focus(); }
    });
    input.addEventListener('keydown', function(e) { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); } });
    box.addEventListener('submit', function(e) {
      e.preventDefault();
      var text = input.value.trim();
      if (!text) return;
      remember(text);
      close();
      startIntent(btn, text);
    });
  }

  function startIntent(btn, instruction) {
    var key = btn.getAttribute('data-intent');
    if (key === 'custom' && !instruction) { openComposer(btn); return; }
    var body = { path: here, intent: key };
    if (instruction) body.instruction = instruction;
    fetch('/api/git/intent', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function(r) { return r.json(); })
      .then(function(j) {
        if (!j.ok) { showOut({ command: key, ok: false, error: j.error }); return; }
        job = j.job; renderJob(); poll();
      });
  }

  // A reload mid-run, or a second tab: pick the panel back up.
  fetch('/api/git/intent/active?path=' + encodeURIComponent(here)).then(function(r) { return r.json(); }).then(function(j) {
    if (j.ok && j.job) { job = j.job; renderJob(); if (job.state === 'running' || job.state === 'starting') poll(); }
  }).catch(function() {});

  function closeMenu() { if (menu) { menu.remove(); menu = null; } }

  // The menu shows a search box, the main branch, and the three most recent
  // others. Everything else (including remote-only branches) is a keystroke away.
  var MAIN_NAMES = ['main', 'master', 'trunk', 'develop'];
  var all = [], current = null, active = -1;

  function openBranches(anchor) {
    closeMenu();
    menu = document.createElement('div');
    menu.className = 'git-menu';
    menu.innerHTML = '<input class="git-menu-search" type="text" placeholder="switch to…" spellcheck="false" autocomplete="off">' +
                     '<ul><li class="empty">…</li></ul>';
    document.body.appendChild(menu);
    var r = anchor.getBoundingClientRect();
    menu.style.left = (r.left + window.scrollX) + 'px';
    menu.style.top = (r.bottom + 6 + window.scrollY) + 'px';
    var search = menu.querySelector('input');
    search.focus();
    search.addEventListener('input', function() { renderMenu(search.value); });
    search.addEventListener('keydown', function(e) {
      var items = menu.querySelectorAll('li[data-branch]:not(.current)');
      if (e.key === 'ArrowDown' || (e.key === 'j' && e.ctrlKey)) { e.preventDefault(); setActive(Math.min(items.length - 1, active + 1)); }
      else if (e.key === 'ArrowUp' || (e.key === 'k' && e.ctrlKey)) { e.preventDefault(); setActive(Math.max(0, active - 1)); }
      else if (e.key === 'Enter') {
        e.preventDefault();
        var pick = items[active >= 0 ? active : 0];
        if (pick) checkout(pick.getAttribute('data-branch'));
      }
    });
    menu.addEventListener('click', function(e) {
      var li = e.target.closest('li[data-branch]');
      if (!li || li.classList.contains('current')) return;
      checkout(li.getAttribute('data-branch'));
    });
    fetch('/api/git/branches?path=' + encodeURIComponent(here)).then(function(x) { return x.json(); }).then(function(j) {
      if (!menu) return;
      if (!j.ok) { menu.querySelector('ul').innerHTML = '<li class="empty">' + esc(j.error) + '</li>'; return; }
      current = j.current;
      all = j.local.map(function(b) { return { name: b.name, label: b.name, when: b.when, remote: false }; })
        .concat(j.remote.map(function(b) { return { name: b.short, label: b.name, when: b.when, remote: true }; }));
      renderMenu('');
    });
  }

  function setActive(i) {
    active = i;
    var items = menu.querySelectorAll('li[data-branch]:not(.current)');
    items.forEach(function(li, k) { li.classList.toggle('kb', k === i); });
    if (items[i]) items[i].scrollIntoView({ block: 'nearest' });
  }

  function checkout(name) {
    closeMenu();
    run(strip().querySelector('.git-branch'), { path: here, action: 'checkout', branch: name }, true);
  }

  function li(b) {
    var cur = b.name === current && !b.remote;
    return '<li class="' + (cur ? 'current' : '') + (b.remote ? ' remote' : '') + '" data-branch="' + esc(b.name) + '">' +
           esc(b.label) + '<span class="when">' + (cur ? 'current' : esc(b.when)) + '</span></li>';
  }

  function renderMenu(q) {
    active = -1;
    var ul = menu.querySelector('ul');
    q = (q || '').trim().toLowerCase();
    var html = '';
    if (q) {
      var hits = all.filter(function(b) { return b.label.toLowerCase().indexOf(q) !== -1; }).slice(0, 8);
      html = hits.length ? hits.map(li).join('') : '<li class="empty">no branch matches</li>';
      var more = all.filter(function(b) { return b.label.toLowerCase().indexOf(q) !== -1; }).length - hits.length;
      if (more > 0) html += '<li class="empty">' + more + ' more — keep typing</li>';
    } else {
      var locals = all.filter(function(b) { return !b.remote; });
      var main = null;
      for (var i = 0; i < MAIN_NAMES.length && !main; i++) {
        main = locals.filter(function(b) { return b.name === MAIN_NAMES[i]; })[0] || null;
      }
      var recent = locals.filter(function(b) { return b !== main; }).slice(0, 3);   // API sorts by commit date
      if (main) html += li(main);
      html += recent.map(li).join('');
      var hidden = all.length - (main ? 1 : 0) - recent.length;
      if (hidden > 0) html += '<li class="empty">' + hidden + ' more — type to search</li>';
      if (!html) html = '<li class="empty">no other branches</li>';
    }
    ul.innerHTML = html;
    if (q) setActive(0);
  }

  listing.addEventListener('click', function(e) {
    var btn = e.target.closest('[data-git]');
    if (!btn) return;
    e.preventDefault();
    var act = btn.getAttribute('data-git');
    if (act === 'branches') { if (menu) closeMenu(); else openBranches(btn); return; }
  });
  listing.addEventListener('click', function(e) {
    var btn = e.target.closest('[data-intent]');
    if (!btn || btn.disabled) return;
    e.preventDefault();
    startIntent(btn);
  });
  document.addEventListener('click', function(e) {
    if (menu && !menu.contains(e.target) && !e.target.closest('.git-branch')) closeMenu();
  });
  document.addEventListener('keydown', function(e) { if (e.key === 'Escape' && menu) { closeMenu(); } }, true);
})();

// --- Directory listing: select, move, trash ---
(function() {
  var listing = document.querySelector('.listing[data-dir]');
  var bar = document.getElementById('fs-bar');
  var table = listing && listing.querySelector('table');
  if (!listing || !bar || !table) return;

  var tbody = table.querySelector('tbody');
  var here = listing.getAttribute('data-dir');
  var anchor = null;   // last row clicked without shift, for ranges
  var FOLDER_SVG = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M1.5 4.5v8a1 1 0 001 1h11a1 1 0 001-1v-6a1 1 0 00-1-1H8L6.5 3.5h-4a1 1 0 00-1 1z"/></svg>';

  function rows() { return Array.prototype.slice.call(tbody.querySelectorAll('tr[data-path]')); }
  function visibleRows() { return rows().filter(function(tr) { return tr.style.display !== 'none'; }); }
  function selected() { return rows().filter(function(tr) { return tr.classList.contains('selected'); }); }

  function esc(s) { return String(s).replace(/[&<>"]/g, function(c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function baseName(p) { return p.split('/').filter(Boolean).pop() || p; }
  function tildify(p) { var h = '__FE_HOME__'; return (p === h || p.indexOf(h + '/') === 0) ? '~' + p.slice(h.length) : p; }

  // ---- selection ----
  function positionBar() {
    var main = document.querySelector('.main');
    if (!main) return;
    var r = main.getBoundingClientRect();
    bar.style.left = (r.left + r.width / 2) + 'px';
  }

  function sync() {
    var sel = selected();
    listing.classList.toggle('has-selection', sel.length > 0);
    if (sel.length) {
      var dirs = sel.filter(function(tr) { return tr.getAttribute('data-isdir') === '1'; }).length;
      var files = sel.length - dirs;
      var what = [];
      if (dirs) what.push(dirs + (dirs === 1 ? ' folder' : ' folders'));
      if (files) what.push(files + (files === 1 ? ' file' : ' files'));
      document.getElementById('fs-bar-count').innerHTML = '<b>' + sel.length + '</b> selected · ' + what.join(', ');
      positionBar();
      bar.classList.add('open');
      bar.setAttribute('aria-hidden', 'false');
    } else {
      bar.classList.remove('open');
      bar.setAttribute('aria-hidden', 'true');
    }
  }

  function setSel(tr, on) { tr.classList.toggle('selected', on); }
  function clearSel() { selected().forEach(function(tr) { setSel(tr, false); }); anchor = null; sync(); }

  function toggle(tr, shift) {
    var vis = visibleRows();
    if (shift && anchor && anchor !== tr && vis.indexOf(anchor) !== -1) {
      var a = vis.indexOf(anchor), b = vis.indexOf(tr);
      var lo = Math.min(a, b), hi = Math.max(a, b);
      var on = !tr.classList.contains('selected');
      for (var i = lo; i <= hi; i++) setSel(vis[i], on);
    } else {
      setSel(tr, !tr.classList.contains('selected'));
      anchor = tr;
    }
    sync();
  }

  tbody.addEventListener('click', function(e) {
    var chk = e.target.closest('.chk');
    if (!chk) return;
    e.preventDefault();
    var tr = chk.closest('tr');
    if (tr) toggle(tr, e.shiftKey);
  });
  // A shift-click on a row shouldn't also select page text.
  tbody.addEventListener('mousedown', function(e) { if (e.shiftKey && e.target.closest('.chk')) e.preventDefault(); });
  window.addEventListener('resize', positionBar);

  bar.addEventListener('click', function(e) {
    var btn = e.target.closest('[data-act]');
    if (!btn) return;
    var act = btn.getAttribute('data-act');
    if (act === 'clear') clearSel();
    if (act === 'move') openMove();
    if (act === 'trash') openTrash();
  });

  // ---- toast ----
  var toastEl = null, toastTimer = null;
  function toast(html, isErr, ms) {
    if (toastEl) { toastEl.remove(); toastEl = null; }
    if (toastTimer) clearTimeout(toastTimer);
    toastEl = document.createElement('div');
    toastEl.className = 'fs-toast' + (isErr ? ' err' : '');
    toastEl.innerHTML = html;
    document.body.appendChild(toastEl);
    requestAnimationFrame(function() { toastEl.classList.add('open'); });
    toastTimer = setTimeout(function() {
      if (!toastEl) return;
      toastEl.classList.remove('open');
      setTimeout(function() { if (toastEl) { toastEl.remove(); toastEl = null; } }, 220);
    }, ms || 6000);
  }

  function removeRows(paths) {
    var gone = rows().filter(function(tr) { return paths.indexOf(tr.getAttribute('data-path')) !== -1; });
    gone.forEach(function(tr) { tr.classList.add('fs-leaving'); });
    setTimeout(function() { gone.forEach(function(tr) { tr.remove(); }); sync(); refreshGit(); }, 230);
  }

  // The git strip and badges are computed server-side; after a mutation, pull
  // a fresh copy of this page and swap only those bits in.
  function refreshGit() {
    var strip = listing.querySelector('.git-strip');
    if (!strip) return;
    fetch(location.pathname, { headers: { 'Accept': 'text/html' } }).then(function(r) { return r.text(); }).then(function(html) {
      var doc = new DOMParser().parseFromString(html, 'text/html');
      var fresh = doc.querySelector('.git-strip');
      if (fresh) strip.replaceWith(fresh);
      rows().forEach(function(tr) {
        var path = tr.getAttribute('data-path');
        var freshRow = doc.querySelector('tr[data-path="' + path.replace(/"/g, '\\"') + '"]');
        var old = tr.querySelector('.git-badge'), nb = freshRow && freshRow.querySelector('.git-badge');
        if (old) old.remove();
        if (nb) tr.querySelector('.name').appendChild(nb);
      });
    }).catch(function() {});
  }

  function summarize(res, verb, dest) {
    var n = res.done.length;
    var errs = res.errors || [];
    var skipped = res.skipped || [];
    var html = '';
    if (n) {
      html += verb + ' <b>' + n + '</b> ' + (n === 1 ? 'item' : 'items');
      if (dest) html += ' to <a href="/browse' + esc(dest) + '">' + esc(tildify(dest)) + '</a>';
      else if (verb === 'Trashed') html += ' <span class="sub">Recoverable from Finder → Trash.</span>';
    }
    if (skipped.length) html += (html ? '<span class="sub">' : '') + skipped.length + ' already there' + (html ? '</span>' : '');
    if (errs.length) {
      html += (html ? '<span class="sub">' : '') + errs.map(function(x) { return esc(x.error); }).join('<br>') + (html ? '</span>' : '');
    }
    toast(html || 'Nothing happened.', errs.length > 0, errs.length ? 9000 : 6000);
  }

  function post(url, body) {
    return fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function(r) { return r.json().then(function(j) { if (!r.ok && !j.done) throw new Error(j.error || r.statusText); return j; }); });
  }

  // ---- new file ----
  var newBtn = document.getElementById('fs-new-open');
  var newName = document.getElementById('fs-new-name');
  var newStatus = document.getElementById('fs-new-status');
  function openNew() {
    document.getElementById('fs-new-where').textContent = here.split('/').pop() || '/';
    newName.value = '';
    newStatus.textContent = '';
    show('fs-new');
    setTimeout(function() { newName.focus(); }, 30);
  }
  function createNew() {
    var name = newName.value.trim();
    if (!name) { newName.focus(); return; }
    newStatus.textContent = 'creating…';
    post('/api/fs/new', { dir: here, name: name }).then(function(res) {
      if (!res.ok) throw new Error(res.error || 'failed');
      hide();
      LJ.go('/browse' + res.path + (res.existing ? '' : '?edit=1'));
    }).catch(function(err) { newStatus.textContent = err.message; });
  }
  if (newBtn) newBtn.addEventListener('click', openNew);
  var newGo = document.getElementById('fs-new-go');
  if (newGo) newGo.addEventListener('click', createNew);

  // ---- modals ----
  var openModal = null;
  function show(id) { openModal = document.getElementById(id); openModal.classList.add('open'); }
  function hide() { if (openModal) { openModal.classList.remove('open'); openModal = null; } }
  document.querySelectorAll('.fs-modal').forEach(function(m) {
    m.addEventListener('click', function(e) {
      if (e.target === m || e.target.closest('[data-close]')) hide();
    });
  });

  function nameList(sel) {
    var max = 8;
    var html = sel.slice(0, max).map(function(tr) {
      var isDir = tr.getAttribute('data-isdir') === '1';
      var icon = tr.querySelector('.icon');
      return '<li><span class="icon">' + (icon ? icon.innerHTML : '') + '</span>' + esc(tr.getAttribute('data-name')) + (isDir ? '/' : '') + '</li>';
    }).join('');
    if (sel.length > max) html += '<li class="more">and ' + (sel.length - max) + ' more</li>';
    return html;
  }

  // ---- trash ----
  var trashGo = document.getElementById('fs-trash-go');
  function openTrash() {
    var sel = selected();
    if (!sel.length) return;
    document.getElementById('fs-trash-names').innerHTML = nameList(sel);
    document.getElementById('fs-trash-status').textContent = '';
    trashGo.disabled = false;
    trashGo.textContent = 'Move ' + (sel.length === 1 ? 'it' : sel.length + ' items') + ' to Trash';
    show('fs-trash');
    trashGo.focus();
  }
  trashGo.addEventListener('click', function() {
    var paths = selected().map(function(tr) { return tr.getAttribute('data-path'); });
    trashGo.disabled = true;
    document.getElementById('fs-trash-status').textContent = 'moving…';
    post('/api/fs/trash', { paths: paths }).then(function(res) {
      hide();
      removeRows(res.done.map(function(d) { return d.path; }));
      summarize(res, 'Trashed');
    }).catch(function(err) {
      trashGo.disabled = false;
      var st = document.getElementById('fs-trash-status');
      st.textContent = err.message; st.className = 'fs-modal-status err';
    });
  });

  // ---- move ----
  var moveGo = document.getElementById('fs-move-go');
  var pathInput = document.getElementById('fs-move-path');
  var list = document.getElementById('fs-move-list');
  var status = document.getElementById('fs-move-status');
  var pickerPath = here;
  var moving = [];      // paths being moved
  var kbIdx = -1;

  function isOffLimits(dir) {
    // A folder can't receive itself or its own children.
    for (var i = 0; i < moving.length; i++) {
      if (dir === moving[i] || dir.indexOf(moving[i] + '/') === 0) return true;
    }
    return false;
  }

  function setStatus(msg, err) { status.textContent = msg || ''; status.className = 'fs-modal-status' + (err ? ' err' : ''); }

  function judge() {
    var allHere = moving.every(function(p) { return p.substring(0, p.lastIndexOf('/')) === pickerPath; });
    if (isOffLimits(pickerPath)) { moveGo.disabled = true; setStatus("can't move a folder into itself", true); }
    else if (allHere) { moveGo.disabled = true; setStatus('already here'); }
    else { moveGo.disabled = false; setStatus(tildify(pickerPath)); }
  }

  function load(dir) {
    list.innerHTML = '<li class="empty">…</li>';
    return fetch('/api/fs/dirs?path=' + encodeURIComponent(dir)).then(function(r) { return r.json(); }).then(function(j) {
      if (!j.ok) { setStatus(j.error, true); list.innerHTML = '<li class="empty">' + esc(j.error) + '</li>'; return; }
      pickerPath = j.path;
      pathInput.value = tildify(j.path);
      kbIdx = -1;
      var html = '';
      if (j.parent) html += '<li class="up" data-path="' + esc(j.parent) + '"><span class="icon">' + FOLDER_SVG + '</span>..</li>';
      if (!j.dirs.length) html += '<li class="empty">no subfolders</li>';
      j.dirs.forEach(function(d) {
        var off = isOffLimits(d.path);
        html += '<li class="' + (off ? 'disabled' : '') + '" data-path="' + esc(d.path) + '">' +
                '<span class="icon">' + FOLDER_SVG + '</span>' + esc(d.name) +
                (off ? '<span class="why">moving</span>' : '') + '</li>';
      });
      list.innerHTML = html;
      judge();
    }).catch(function(e) { setStatus(String(e), true); });
  }

  function openMove() {
    var sel = selected();
    if (!sel.length) return;
    moving = sel.map(function(tr) { return tr.getAttribute('data-path'); });
    document.getElementById('fs-move-what').textContent =
      sel.length === 1 ? sel[0].getAttribute('data-name') : sel.length + ' items';
    moveGo.disabled = true;
    setStatus('');
    show('fs-move');
    load(here).then(function() { pathInput.focus(); pathInput.select(); });
  }

  list.addEventListener('click', function(e) {
    var li = e.target.closest('li[data-path]');
    if (!li || li.classList.contains('disabled')) return;
    load(li.getAttribute('data-path'));
  });
  list.addEventListener('dblclick', function(e) { e.preventDefault(); });

  pathInput.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') {
      e.preventDefault();
      var v = pathInput.value.trim().replace(/^~(?=\/|$)/, '__FE_HOME__');
      if (v && v !== pickerPath) load(v); else if (!moveGo.disabled) moveGo.click();
    }
  });

  function pickerItems() { return Array.prototype.slice.call(list.querySelectorAll('li[data-path]:not(.disabled)')); }
  function kbMove(delta) {
    var items = pickerItems();
    if (!items.length) return;
    items.forEach(function(li) { li.classList.remove('kb'); });
    kbIdx = Math.max(0, Math.min(items.length - 1, kbIdx + delta));
    items[kbIdx].classList.add('kb');
    items[kbIdx].scrollIntoView({ block: 'nearest' });
  }

  moveGo.addEventListener('click', function() {
    if (moveGo.disabled) return;
    moveGo.disabled = true;
    setStatus('moving…');
    var dest = pickerPath;
    post('/api/fs/move', { paths: moving, dest: dest }).then(function(res) {
      hide();
      removeRows(res.done.map(function(d) { return d.path; }));
      summarize(res, 'Moved', res.dest || dest);
    }).catch(function(err) { moveGo.disabled = false; setStatus(err.message, true); });
  });

  // ---- keys ----
  // Capture phase so the global j/k navigator never sees keys meant for a dialog.
  document.addEventListener('keydown', function(e) {
    if (openModal) {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); hide(); return; }
      var inPath = e.target === pathInput;
      if (openModal.id === 'fs-move') {
        if (e.key === 'ArrowDown' || (!inPath && e.key === 'j')) { e.preventDefault(); e.stopPropagation(); kbMove(1); return; }
        if (e.key === 'ArrowUp' || (!inPath && e.key === 'k')) { e.preventDefault(); e.stopPropagation(); kbMove(-1); return; }
        if (e.key === 'Enter' && !inPath) {
          e.preventDefault(); e.stopPropagation();
          var cur = list.querySelector('li.kb');
          if (cur) load(cur.getAttribute('data-path')); else if (!moveGo.disabled) moveGo.click();
          return;
        }
        if (e.key === 'Backspace' && !inPath) {
          var up = list.querySelector('li.up');
          if (up) { e.preventDefault(); e.stopPropagation(); load(up.getAttribute('data-path')); }
          return;
        }
      } else if (e.key === 'Enter') {
        e.preventDefault(); e.stopPropagation();
        if (openModal.id === 'fs-new') createNew(); else trashGo.click();
        return;
      }
      e.stopPropagation();
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var t = e.target, tag = (t.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || t.isContentEditable) return;
    if (document.querySelector('.kb-overlay.open, #search-palette.open')) return;
    if (e.key === 'x') {
      var focused = tbody.querySelector('tr.kb-focus[data-path]');
      if (focused) { e.preventDefault(); toggle(focused, e.shiftKey); }
      return;
    }
    if (e.key === 'Escape' && selected().length) { e.preventDefault(); clearSel(); return; }
    if (e.key === 'n' && newBtn) { e.preventDefault(); openNew(); return; }
    if (selected().length) {
      if (e.key === 'm') { e.preventDefault(); openMove(); return; }
      if (e.key === '#' || e.key === 'Delete') { e.preventDefault(); openTrash(); return; }
    }
  }, true);
})();

// --- Global keyboard navigation ---
(function() {
  var OVERLAY_ID = 'kb-shortcuts-overlay';
  var HOME = '/browse__FE_HOME__';

  function isTyping(t) {
    if (!t) return false;
    var tag = (t.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
    if (t.isContentEditable) return true;
    if (t.closest && t.closest('.CodeMirror')) return true;
    return false;
  }

  function rows() {
    return Array.prototype.slice.call(
      document.querySelectorAll('.listing tr, .conv-row, .task-card')
    );
  }

  var idx = -1;

  function clearFocus() {
    var cur = document.querySelectorAll('.kb-focus');
    for (var i = 0; i < cur.length; i++) cur[i].classList.remove('kb-focus');
  }

  function focusRow(i) {
    var r = rows();
    if (!r.length) return;
    if (i < 0) i = 0;
    if (i >= r.length) i = r.length - 1;
    idx = i;
    clearFocus();
    var el = r[idx];
    el.classList.add('kb-focus');
    el.scrollIntoView({ block: 'nearest' });
  }

  function move(delta) {
    var r = rows();
    if (!r.length) return;
    if (idx < 0) { focusRow(delta > 0 ? 0 : r.length - 1); return; }
    focusRow(idx + delta);
  }

  function openFocused() {
    var r = rows();
    if (idx < 0 || idx >= r.length) return;
    var el = r[idx];
    if (el.classList.contains('conv-row')) {
      if (typeof el.onclick === 'function') el.onclick();
      return;
    }
    if (el.classList.contains('task-card')) {
      var a = el.closest('a');
      if (a && a.href) LJ.go(a.href);
      return;
    }
    var link = el.querySelector('.name a');
    if (link && link.href) LJ.go(link.href);
  }

  function goUp() {
    var p = location.pathname;
    if (p.indexOf('/conversations/') === 0) { LJ.go('/conversations'); return; }
    if (p.indexOf('/tasks/') === 0) { LJ.go('/tasks'); return; }
    if (p.indexOf('/browse') === 0) {
      var parts = p.replace(/\/+$/, '').split('/');
      parts.pop();
      var up = parts.join('/');
      if (up.length < HOME.length) up = HOME;
      LJ.go(up);
    }
  }

  function overlay() { return document.getElementById(OVERLAY_ID); }

  function buildOverlay() {
    var el = overlay();
    if (el) return el;
    var binds = [
      ['j / k', 'Move focus down / up'],
      ['Enter', 'Open focused row'],
      ['h / Backspace', 'Up a directory / back'],
      ['g h', 'Go home'],
      ['g t', 'Go to tasks'],
      ['g c', 'Go to conversations'],
      ['g d', 'Go to diary'],
      ['x', 'Select focused row (shift for range)'],
      ['m / #', 'Move / trash the selection'],
      ['?', 'Toggle this help'],
      ['Esc', 'Close this help']
    ];
    var grid = '';
    for (var i = 0; i < binds.length; i++) {
      grid += '<div class="kb-overlay-key">' + binds[i][0] +
              '</div><div class="kb-overlay-desc">' + binds[i][1] + '</div>';
    }
    el = document.createElement('div');
    el.id = OVERLAY_ID;
    el.className = 'kb-overlay';
    el.innerHTML = '<div class="kb-overlay-panel">' +
      '<p class="kb-overlay-title">Keyboard shortcuts</p>' +
      '<div class="kb-overlay-grid">' + grid + '</div></div>';
    el.addEventListener('click', function(e) { if (e.target === el) closeOverlay(); });
    document.body.appendChild(el);
    return el;
  }

  function toggleOverlay() { buildOverlay().classList.toggle('open'); }
  function closeOverlay() { var el = overlay(); if (el) el.classList.remove('open'); }
  function overlayOpen() { var el = overlay(); return !!(el && el.classList.contains('open')); }

  var gPending = false, gTimer = null;
  function clearG() { gPending = false; if (gTimer) { clearTimeout(gTimer); gTimer = null; } }

  LJ.on(document, 'keydown', function(e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (isTyping(e.target)) return;

    var k = e.key;

    if (k === 'Escape') {
      if (overlayOpen()) { e.preventDefault(); closeOverlay(); }
      clearG();
      return;
    }

    if (overlayOpen()) {
      if (k === '?') { e.preventDefault(); closeOverlay(); }
      return;
    }

    if (gPending) {
      clearG();
      if (k === 'h') { e.preventDefault(); LJ.go(HOME); return; }
      if (k === 't') { e.preventDefault(); LJ.go('/tasks'); return; }
      if (k === 'c') { e.preventDefault(); LJ.go('/conversations'); return; }
      if (k === 'd') { e.preventDefault(); LJ.go(HOME + '/diary'); return; }
      return;
    }

    if (k === 'g') { gPending = true; gTimer = setTimeout(clearG, 600); return; }
    if (k === 'j') { e.preventDefault(); move(1); return; }
    if (k === 'k') { e.preventDefault(); move(-1); return; }
    if (k === 'Enter') { if (idx >= 0) { e.preventDefault(); openFocused(); } return; }
    if (k === 'h' || k === 'Backspace') { e.preventDefault(); goUp(); return; }
    if (k === '?') { e.preventDefault(); toggleOverlay(); return; }
  });
})();

// --- Cmd+K search palette ---
// Files and conversations by name, in one list; the last row searches inside files.
(function() {
  var palette = document.getElementById('search-palette');
  var input = document.getElementById('search-input');
  var resultsEl = document.getElementById('search-results');
  if (!palette || !input || !resultsEl) return;
  var HOMEDIR = '__FE_HOME__';
  var items = [];
  var active = -1;
  var debounceTimer = null;
  var seq = 0;

  function isTypingContext(el) {
    if (!el) return false;
    var tag = el.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA') return true;
    if (el.isContentEditable) return true;
    if (el.closest && el.closest('.CodeMirror')) return true;
    return false;
  }

  function openPalette() {
    palette.classList.add('open');
    input.value = '';
    items = [];
    active = -1;
    resultsEl.innerHTML = '';
    input.focus();
  }

  function closePalette() {
    palette.classList.remove('open');
    if (debounceTimer) { clearTimeout(debounceTimer); debounceTimer = null; }
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function folderOf(path) {
    var i = path.lastIndexOf('/');
    var p = i > 0 ? path.slice(0, i) : '/';
    return p.indexOf(HOMEDIR) === 0 ? '~' + p.slice(HOMEDIR.length) : p;
  }
  function when(mtime) {
    if (!mtime) return '';
    var d = new Date(mtime * 1000), now = new Date();
    var sameDay = d.toDateString() === now.toDateString();
    return sameDay ? d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
                   : d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
  }
  function head(frag, text) { frag.appendChild(el('li', 'search-head', text)); }
  function note(frag, text) { frag.appendChild(el('li', 'search-note', text)); }

  function row(frag, item) {
    var i = items.length;
    items.push(item);
    var li = el('li', 'search-result' + (item.type === 'inside' ? ' sr-inside' : ''));
    if (item.type === 'file') {
      li.appendChild(el('div', 'sr-name', item.name + (item.is_dir ? '/' : '')));
      li.appendChild(el('div', 'sr-path', folderOf(item.path)));
      if (item.snippet) li.appendChild(el('div', 'sr-snip', item.snippet));
    } else if (item.type === 'conversation') {
      li.appendChild(el('div', 'sr-name', item.title));
      li.appendChild(el('div', 'sr-path', [item.source, when(item.mtime)].filter(Boolean).join(' · ')));
      if (item.snippet) li.appendChild(el('div', 'sr-snip', item.snippet));
    } else {
      li.appendChild(el('div', 'sr-name', item.label));
    }
    li.addEventListener('mouseenter', function() { active = i; updateActive(); });
    li.addEventListener('click', function() { go(item); });
    frag.appendChild(li);
  }

  function paint(frag) {
    resultsEl.innerHTML = '';
    resultsEl.appendChild(frag);
    active = items.length ? 0 : -1;
    updateActive();
  }

  function renderNames(data, q) {
    items = [];
    var frag = document.createDocumentFragment();
    var files = data.files || [], convs = data.conversations || [];
    if (!data.ready) note(frag, 'Still indexing this Mac. Results may be incomplete for a few seconds.');
    if (files.length) { head(frag, 'Files'); files.forEach(function(f) { f.type = 'file'; row(frag, f); }); }
    if (convs.length) { head(frag, 'Conversations'); convs.forEach(function(c) { c.type = 'conversation'; row(frag, c); }); }
    if (!files.length && !convs.length) note(frag, 'Nothing is named like this.');
    if (data.partial) note(frag, 'The index is partial: this Mac has more files than the index holds.');
    row(frag, { type: 'inside', q: q, label: 'Search inside files for "' + q + '"' });
    paint(frag);
  }

  function renderInside(data, q) {
    items = [];
    var frag = document.createDocumentFragment();
    var files = data.files || [], convs = data.conversations || [];
    if (files.length) { head(frag, 'Inside files'); files.forEach(function(f) { f.type = 'file'; row(frag, f); }); }
    if (convs.length) { head(frag, 'Inside conversations'); convs.forEach(function(c) { c.type = 'conversation'; row(frag, c); }); }
    if (!files.length && !convs.length) note(frag, 'No file or conversation contains "' + q + '".');
    (data.notes || []).forEach(function(t) { note(frag, t); });
    paint(frag);
  }

  function updateActive() {
    var rows = resultsEl.querySelectorAll('.search-result');
    rows.forEach(function(r, i) {
      r.classList.toggle('active', i === active);
      if (i === active) r.scrollIntoView({ block: 'nearest' });
    });
  }

  function go(item) {
    if (!item) return;
    if (item.type === 'file') { closePalette(); LJ.go('/browse' + item.path); }
    else if (item.type === 'conversation') { closePalette(); LJ.go('/conversations/' + item.id); }
    else searchInside(item.q);
  }

  function searchNames(q) {
    var mine = ++seq;
    if (!q) { items = []; active = -1; resultsEl.innerHTML = ''; return; }
    if (!resultsEl.children.length) resultsEl.appendChild(el('li', 'search-note', 'Searching…'));
    fetch('/api/search?q=' + encodeURIComponent(q))
      .then(function(r) { return r.json(); })
      .then(function(data) { if (mine === seq) renderNames(data, q); })
      .catch(function() { if (mine === seq) { items = []; resultsEl.innerHTML = ''; resultsEl.appendChild(el('li', 'search-note', 'Search did not answer. Try again.')); } });
  }

  function searchInside(q) {
    var mine = ++seq;
    items = []; active = -1;
    resultsEl.innerHTML = '';
    resultsEl.appendChild(el('li', 'search-note', 'Searching inside files…'));
    fetch('/api/search/inside?q=' + encodeURIComponent(q))
      .then(function(r) { return r.json(); })
      .then(function(data) { if (mine === seq) renderInside(data, q); })
      .catch(function() { if (mine === seq) { resultsEl.innerHTML = ''; resultsEl.appendChild(el('li', 'search-note', 'Search did not answer. Try again.')); } });
  }

  input.addEventListener('input', function() {
    var q = input.value.trim();
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(function() { searchNames(q); }, 150);
  });

  input.addEventListener('keydown', function(e) {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (items.length) { active = (active + 1) % items.length; updateActive(); }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (items.length) { active = (active - 1 + items.length) % items.length; updateActive(); }
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (active >= 0 && items[active]) go(items[active]);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      closePalette();
    }
  });

  palette.addEventListener('mousedown', function(e) {
    if (e.target === palette) closePalette();
  });

  LJ.on(document, 'keydown', function(e) {
    if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
      if (palette.classList.contains('open')) { closePalette(); return; }
      if (isTypingContext(document.activeElement)) return;
      e.preventDefault();
      openPalette();
    }
  });
  window.LJSearch = { open: openPalette };
})();

// --- Navigation rail: conversation minimap (right side, desktop) ---
// Lists every real USER turn; scroll-spy highlights the topmost in view.
// Built from the DOM and observes the container so late-appended turns join the rail.
(function() {
  var container = document.querySelector('.conv-detail');
  if (!container) return;
  var rail = null;
  var entries = [];

  function ensureRail() {
    if (rail) return;
    rail = document.createElement('nav');
    rail.className = 'nav-rail';
    rail.setAttribute('aria-label', 'Conversation minimap');
    document.body.appendChild(rail);
  }

  function addEntry(msgEl) {
    if (msgEl._railAdded) return;
    if (msgEl.classList.contains('conv-meta-msg')) return;
    var md = msgEl.querySelector('.conv-markdown');
    var txt = md ? (md.textContent || '').trim() : '';
    if (!txt) return; // skip tool-result-only turns
    msgEl._railAdded = true;
    if (!msgEl.id) msgEl.id = 'conv-turn-' + entries.length;
    ensureRail();
    var a = document.createElement('a');
    a.className = 'nav-rail-item';
    a.href = '#' + msgEl.id;
    a.textContent = txt.length > 50 ? txt.slice(0, 50) + '…' : txt;
    a.title = txt.slice(0, 200);
    a.addEventListener('click', function(e) {
      e.preventDefault();
      msgEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    rail.appendChild(a);
    entries.push({ a: a, msgEl: msgEl });
  }

  function scan() {
    var turns = document.querySelectorAll('.conv-message.role-user:not(.conv-meta-msg)');
    for (var i = 0; i < turns.length; i++) addEntry(turns[i]);
    if (rail) rail.style.display = entries.length < 3 ? 'none' : '';
  }

  function onScroll() {
    if (!rail || entries.length < 3) return;
    var best = 0, bestTop = -Infinity;
    for (var i = 0; i < entries.length; i++) {
      var top = entries[i].msgEl.getBoundingClientRect().top;
      if (top <= 120 && top > bestTop) { bestTop = top; best = i; }
    }
    for (var j = 0; j < entries.length; j++) {
      entries[j].a.classList.toggle('active', j === best);
    }
  }

  scan();
  var obs = LJ.watch(new MutationObserver(function() { scan(); }));
  obs.observe(container, { childList: true, subtree: true });
  LJ.on(window, 'scroll', onScroll, { passive: true });
  onScroll();
})();

// --- Conversation jump buttons: first message / latest message ---
// The transcript scrolls inside .main. Long sessions lazy-load 100 messages at
// a time at the bottom, so "latest" keeps following the loads until the last
// page lands, and stops the moment the reader scrolls themselves.
(function() {
  var container = document.querySelector('.conv-detail');
  var scroller = document.querySelector('.main');
  if (!container || !scroller) return;
  var up = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7l4-4 4 4"/><path d="M4 12l4-4 4 4"/></svg>';
  var down = '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4l4 4 4-4"/><path d="M4 9l4 4 4-4"/></svg>';
  // A Turbo snapshot carries the old pair back on restore; start clean.
  container.querySelectorAll('.conv-jump').forEach(function(n) { n.remove(); });
  var box = document.createElement('div');
  box.className = 'conv-jump';
  box.innerHTML = '<button type="button" class="conv-jump-top" title="Jump to first message" aria-label="Jump to first message">' + up + '</button>' +
                  '<button type="button" class="conv-jump-bottom" title="Jump to latest message" aria-label="Jump to latest message">' + down + '</button>';
  container.appendChild(box);
  var topBtn = box.firstChild, bottomBtn = box.lastChild;
  var following = false;

  function more() { return !!document.getElementById('conv-sentinel'); }
  function refresh() {
    var h = scroller.clientHeight, y = scroller.scrollTop;
    topBtn.classList.toggle('off', y < h * 0.5);
    bottomBtn.classList.toggle('off', !more() && scroller.scrollHeight - y - h < h * 0.5);
  }
  function stopFollowing() { following = false; bottomBtn.classList.remove('following'); }

  LJ.on(topBtn, 'click', function() {
    stopFollowing();
    scroller.scrollTo({ top: 0, behavior: 'smooth' });
  });
  LJ.on(bottomBtn, 'click', function() {
    following = more();
    bottomBtn.classList.toggle('following', following);
    scroller.scrollTo({ top: scroller.scrollHeight, behavior: following ? 'auto' : 'smooth' });
  });
  ['wheel', 'touchstart', 'keydown'].forEach(function(t) {
    LJ.on(t === 'keydown' ? window : scroller, t, stopFollowing, { passive: true });
  });
  LJ.watch(new MutationObserver(function() {
    // Pin a beat later, not now: the loader's observer has to see the sentinel
    // leave the viewport before it will fire again when we bring it back.
    if (following) LJ.after(80, function() {
      if (!following) return;
      scroller.scrollTop = scroller.scrollHeight;
      if (!more()) stopFollowing();
    });
    refresh();
  })).observe(container, { childList: true });
  LJ.on(scroller, 'scroll', refresh, { passive: true });
  refresh();
})();

// --- Navigation rail: markdown table of contents (right side, desktop) ---
// Built from h1/h2/h3 after marked.parse; only for long, heading-rich docs.
(function() {
  var el = document.getElementById('markdown-rendered');
  if (!el) return;
  // The page scrolls inside .main, not the window. Spy on the real scroller.
  var scroller = document.querySelector('.main');

  function build() {
  if (document.querySelector('.nav-rail')) return true;
  var headings = el.querySelectorAll('h1, h2, h3');
  if (headings.length < 4) return false;
  if (el.scrollHeight < window.innerHeight * 1.5) return false;
  // A 300-heading outline is a wall, not a map. Coarsen it.
  if (headings.length > 150) headings = el.querySelectorAll('h1, h2');

  var rail = document.createElement('nav');
  rail.className = 'nav-rail';
  rail.setAttribute('aria-label', 'Table of contents');
  var items = [];

  Array.prototype.forEach.call(headings, function(h, idx) {
    if (!h.id) {
      var slug = (h.textContent || '').trim().toLowerCase()
        .replace(/[^a-z0-9\s-]/g, '').replace(/\s+/g, '-').slice(0, 60);
      h.id = 'toc-' + (slug || 'h') + '-' + idx;
    }
    var level = parseInt(h.tagName.charAt(1), 10);
    var a = document.createElement('a');
    a.className = 'nav-rail-item';
    a.href = '#' + h.id;
    a.textContent = (h.textContent || '').trim();
    a.title = a.textContent;
    a.style.paddingLeft = (8 + (level - 1) * 10) + 'px';
    a.addEventListener('click', function(e) {
      e.preventDefault();
      h.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    rail.appendChild(a);
    items.push({ a: a, h: h });
  });

  document.body.appendChild(rail);
  // Tells the CSS to reserve this outline's gutter so the comment rail stops
  // short of it, and nudges the rail to re-park its cards at the new width.
  document.body.classList.add('has-outline');
  window.dispatchEvent(new Event('resize'));

  function onScroll() {
    var best = 0, bestTop = -Infinity;
    for (var i = 0; i < items.length; i++) {
      var top = items[i].h.getBoundingClientRect().top;
      if (top <= 120 && top > bestTop) { bestTop = top; best = i; }
    }
    for (var j = 0; j < items.length; j++) {
      items[j].a.classList.toggle('active', j === best);
    }
  }
  if (scroller) LJ.on(scroller, 'scroll', onScroll, { passive: true });
  LJ.on(window, 'scroll', onScroll, { passive: true });
  onScroll();
  return true;
  }

  // Images have no height until they load, so the "is this doc long enough"
  // gate can fail on an image-heavy page that is in fact very long. Re-run the
  // check as pictures arrive.
  if (!build()) {
    var recheck = function() { build(); };
    el.querySelectorAll('img').forEach(function(img) {
      if (!img.complete) LJ.on(img, 'load', recheck);
    });
    LJ.on(window, 'load', recheck, { once: true });
  }
})();

</script>
</body>
</html>"""


# ============================================================
# STATIC ASSETS — what every page shares, sent once
# ============================================================
# Every page used to carry the explorer's whole stylesheet (121 KB) and script
# (107 KB) inline and uncompressed, and pull 24 more files from public CDNs.
# Inline code cannot be cached, so each click downloaded all of it again.
#
# The source still lives in HTML_TEMPLATE, in this one file. At startup the
# stylesheet and the page script are lifted out of it and served from /_s/ under
# a name that carries a hash of the content: the browser keeps them for good,
# and an edited template is a new URL. Third-party code comes from ./vendor
# (fetch_vendor.py downloads it), bundled the same way.
VENDOR_DIR = Path(__file__).resolve().parent / 'vendor'
_VENDOR_CSS = ('fonts.css', 'atom-one-dark.min.css', 'codemirror.min.css', 'codemirror-dialog.min.css')
_VENDOR_JS = ('highlight.min.js', 'marked.min.js', 'turbo.min.js')
# Fetched on the first edit (LJ.editor in the template head). Core, modes, addons.
_EDITOR_JS = tuple('codemirror/' + n + '.min.js' for n in (
    'codemirror', 'markdown', 'python', 'javascript', 'xml', 'css', 'htmlmixed', 'yaml',
    'yaml-frontmatter', 'shell', 'continuelist', 'search', 'searchcursor', 'jump-to-line', 'dialog'))
# What the head loaded before ./vendor existed. Used only if ./vendor is missing.
_CDN_HEAD = """<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Literata:ital,opsz,wght@0,7..72,400;0,7..72,500;0,7..72,600;0,7..72,700;1,7..72,400;1,7..72,500&family=Caveat:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500;9..144,600&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/atom-one-dark.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/12.0.1/marked.min.js"></script>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/codemirror.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/codemirror.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/markdown/markdown.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/python/python.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/javascript/javascript.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/xml/xml.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/css/css.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/htmlmixed/htmlmixed.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/yaml/yaml.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/yaml-frontmatter/yaml-frontmatter.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/mode/shell/shell.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/edit/continuelist.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/search/search.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/search/searchcursor.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/search/jump-to-line.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/dialog/dialog.min.js"></script>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/codemirror/5.65.18/addon/dialog/dialog.min.css">
<script src="https://cdn.jsdelivr.net/npm/@hotwired/turbo@8/dist/turbo.es2017-umd.min.js"></script>"""
# The page script opens with this line; _externalize_assets finds it by it.
_APP_JS_OPENS = '<script>\n// Sidebar toggle for mobile\n'

_ASSETS = {}   # name -> (bytes, gzipped bytes, mimetype)


def _asset(stem, ext, data):
    """Register `data` under a content-hashed name and return its URL."""
    if isinstance(data, str):
        data = data.encode('utf-8')
    name = f'{stem}.{hashlib.sha1(data).hexdigest()[:10]}.{ext}'
    _ASSETS[name] = (data, gzip.compress(data, 9), 'text/css' if ext == 'css' else 'text/javascript')
    return '/_s/' + name


def _vendor_bundle(names, sep):
    return sep.join((VENDOR_DIR / n).read_bytes() for n in names)


def _externalize_assets(page):
    """HTML_TEMPLATE with its shared CSS and JS replaced by links to /_s/ files.

    Each half falls back to what the page did before (CDN tags, inline code) and
    says so on stderr: a heavier page beats a launchd crash loop.
    """
    try:
        css_url = _asset('vendor', 'css', _vendor_bundle(_VENDOR_CSS, b'\n'))
        js_url = _asset('vendor', 'js', _vendor_bundle(_VENDOR_JS, b'\n;\n'))
        editor_url = _asset('editor', 'js', _vendor_bundle(_EDITOR_JS, b'\n;\n'))
        vendor_head = f'<link rel="stylesheet" href="{css_url}">\n<script src="{js_url}"></script>'
    except OSError as e:
        print(f'[assets] ./vendor is incomplete ({e}); using CDN tags. Run fetch_vendor.py.',
              file=sys.stderr, flush=True)
        vendor_head, editor_url = _CDN_HEAD, ''
    page = page.replace('VENDOR_HEAD', vendor_head).replace('EDITOR_JS_URL', editor_url)

    try:
        head, body = page.split('</head>', 1)
        if head.count('<style>') != 1 or head.count('</style>') != 1:
            raise ValueError('expected exactly one <style> block in the head')
        css_a, css_b = head.index('<style>'), head.index('</style>')
        js_a, js_b = body.index(_APP_JS_OPENS), body.rindex('</script>')
        if body.count(_APP_JS_OPENS) != 1 or body[js_b:].split() != ['</script>', '</body>', '</html>']:
            raise ValueError('expected the page script to be the last thing in the body')
        css_url = _asset('app', 'css', head[css_a + len('<style>'):css_b])
        # The page script has to run on every Turbo visit, in place, as a global
        # script, the way the inline block did. A <script src> in the body would
        # run late on a visit, after the new page is already on screen. So the
        # file only carries the source, and a one-line stub in the body runs it.
        source = body[js_a + len('<script>'):js_b] + '\n//# sourceURL=explorer-app.js'
        js_url = _asset('app', 'js', (
            'window.__ljApp = function () {\n'
            '  var s = document.createElement("script");\n'
            '  s.textContent = ' + json.dumps(source) + ';\n'
            '  document.body.appendChild(s);\n'
            '  s.remove();  // or a Turbo snapshot would keep it and run it twice\n'
            '};\n'))
        # data-turbo-track: a tab that outlives a restart reloads instead of
        # running the old script against a new page.
        head = (head[:css_a]
                + f'<link rel="stylesheet" href="{css_url}" data-turbo-track="reload">\n'
                + f'<script src="{js_url}" data-turbo-track="reload"></script>'
                + head[css_b + len('</style>'):])
        body = body[:js_a] + '<script>__ljApp();</script>' + body[js_b + len('</script>'):]
        page = head + '</head>' + body
    except ValueError as e:
        print(f'[assets] template shape changed ({e}); serving CSS and JS inline.',
              file=sys.stderr, flush=True)
    return page


# Per-install values the page script needs. They are fixed for the life of the
# process, so they are written in before the script is lifted into /_s/.
HTML_TEMPLATE = (HTML_TEMPLATE
                 .replace('__FE_NOTES__', str(BASE_DIR / 'notes'))
                 .replace('__FE_HOME__', str(BASE_DIR))
                 .replace('__FE_COMMENT_AUTHORS__', json.dumps(COMMENT_AUTHORS)))
HTML_TEMPLATE = _externalize_assets(HTML_TEMPLATE)


@app.route('/_s/<path:name>')
def serve_static_asset(name):
    hit = _ASSETS.get(name)
    if hit:
        data, gz, mime = hit
        if 'gzip' in request.headers.get('Accept-Encoding', ''):
            resp = Response(gz, mimetype=mime)
            resp.headers['Content-Encoding'] = 'gzip'
        else:
            resp = Response(data, mimetype=mime)
        resp.headers['Vary'] = 'Accept-Encoding'
    elif (name.startswith('fonts/') and name.endswith('.woff2') and '/' not in name[len('fonts/'):]
          and (VENDOR_DIR / name).is_file()):
        resp = send_file(str(VENDOR_DIR / name), mimetype='font/woff2')
    else:
        return Response('Not found\n', status=404, mimetype='text/plain')
    # The name changes when the content does, so the browser never has to ask again.
    resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    return resp


@app.after_request
def _gzip_text(resp):
    """Compress pages and JSON. Files sent with send_file and streams pass through."""
    if (resp.status_code != 200 or resp.direct_passthrough or resp.is_streamed
            or 'Content-Encoding' in resp.headers
            or 'gzip' not in request.headers.get('Accept-Encoding', '')
            or not (resp.mimetype or '').startswith(('text/', 'application/json', 'image/svg+xml'))):
        return resp
    data = resp.get_data()
    if len(data) < 1024:
        return resp
    resp.set_data(gzip.compress(data, 5))
    resp.headers['Content-Encoding'] = 'gzip'
    resp.vary.add('Accept-Encoding')
    return resp


def human_size(size):
    for unit in ['B', 'KB', 'MB', 'GB']:
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == 'B' else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def human_date(ts):
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("%b %d, %Y %H:%M")


# ---- Sidebar ----
# Collapsed, the same markup becomes a rail of icons, so every icon
# keeps its position (the CSS only hides the words).
_SB_ICONS = {
    'Tasks': '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.2"/><path d="M8 4.6V8l2.4 1.5"/></svg>',
    'Conversations': '<svg viewBox="0 0 16 16"><path d="M2.4 4.3c0-1 .8-1.8 1.8-1.8h7.6c1 0 1.8.8 1.8 1.8v4.9c0 1-.8 1.8-1.8 1.8H7.3l-3.1 2.4V11h0c-1 0-1.8-.8-1.8-1.8z"/></svg>',
    'Health': '<svg viewBox="0 0 16 16"><path d="M1.5 8.6h3l1.7-4.2 2.6 7.2 1.7-3h4"/></svg>',
    'Models': '<svg viewBox="0 0 16 16"><path d="M8 2.2l5.8 3L8 8.2l-5.8-3zM2.2 8.3L8 11.3l5.8-3M2.2 11.1L8 14.1l5.8-3"/></svg>',
    'folder': '<svg viewBox="0 0 16 16"><path d="M1.8 4.2c0-.7.5-1.2 1.2-1.2h3l1.4 1.6h5.6c.7 0 1.2.5 1.2 1.2v6c0 .7-.5 1.2-1.2 1.2H3c-.7 0-1.2-.5-1.2-1.2z"/></svg>',
    'desk': '<svg viewBox="0 0 16 16"><path d="M3 13.5h6M6 13.5V9.2M6 9.2L3.4 4.4M3.4 4.4l5-2.2M8.4 2.2l4.8 2.6-2.3 3.4-3.6-2z"/></svg>',
    'search': '<svg viewBox="0 0 16 16"><circle cx="7" cy="7" r="4.6"/><path d="M10.6 10.6L14 14"/></svg>',
}
def _desk_name():
    """The name over the sidebar and the desk: "<name>'s Mac"."""
    return f"{DISPLAY_NAME}'s Mac"


_SB_TOOLS = [('Tasks', '/tasks'), ('Conversations', '/conversations'), ('Health', '/health'), ('Models', '/models')]

_STOPPED = {'n': 0, 'at': 0.0, 'busy': False}


def _stopped_refresh():
    try:
        jobs = [j for j in get_launchd_jobs() if not j.get('retired')]
        matched = match_job_sessions(jobs)
        n = 0
        for j in jobs:
            if j['kind'] == 'oneshot':
                continue
            state, _note = job_health(j, matched.get(j['label'], []))
            if state in ('silent', 'down'):
                n += 1
        _STOPPED['n'] = n
    except Exception as ex:
        print(f'[sidebar] stopped-jobs check failed: {ex}', file=sys.stderr)
    finally:
        _STOPPED['at'] = time.time(); _STOPPED['busy'] = False


def _stopped_jobs():
    """How many recurring jobs have stopped. Never blocks a render: a stale number is served
    while a thread refreshes it (at most every two minutes)."""
    if time.time() - _STOPPED['at'] > 120 and not _STOPPED['busy']:
        _STOPPED['busy'] = True
        threading.Thread(target=_stopped_refresh, name='stopped-jobs', daemon=True).start()
    return _STOPPED['n']


def make_sidebar(current_path='', visitor=None):
    visitor = visitor or get_visitor()
    ring = visitor["ring"]
    esc = html_mod.escape
    on_desk = current_path == 'Desk'
    name = _desk_name()
    out = [f'''<div class="sb-who">
    <a class="sb-name{' active' if on_desk else ''}" href="/" title="Go to the desk">{esc(name)}</a>
    <a class="sb-deskicon{' active' if on_desk else ''}" href="/" title="{esc(name)}: the desk" aria-label="The desk">{_SB_ICONS['desk']}</a>
  </div>
  <button type="button" class="sb-search" id="sb-search" title="Search files and conversations (&#8984;K)">{_SB_ICONS['search']}<span>Search files and conversations</span><kbd>&#8984;K</kbd></button>''']

    page_tool = {'Scheduled Tasks': 'Tasks', 'Conversations': 'Conversations', 'Health': 'Health', 'Models': 'Models'}.get(current_path)
    if current_path.startswith('Task:'):
        page_tool = 'Tasks'
    elif current_path.startswith('Conversation:'):
        page_tool = 'Conversations'
    # Tasks, Conversations, Health and Models are system internals: ring 1 only.
    tools = []
    if ring <= 1:
        stopped = _stopped_jobs()
        for tool, href in _SB_TOOLS:
            if tool == 'Tasks' and not TASK_PREFIXES:
                continue
            cls = 'active' if page_tool == tool else ''
            tip = tool
            if tool == 'Tasks' and stopped:
                cls += ' stopped'
                tip = f'Tasks: {stopped} job{"" if stopped == 1 else "s"} {"has" if stopped == 1 else "have"} stopped'
            ident = ' id="sb-tasks"' if tool == 'Tasks' else ''
            tools.append(f'<a href="{href}"{ident} class="{cls.strip()}" title="{esc(tip)}">{_SB_ICONS[tool]}<span class="lbl">{tool}</span></a>')
    if tools:
        out.append(f'<div class="sb-grp"><h2>{esc(DISPLAY_NAME)}</h2>{"".join(tools)}</div>')

    # Files: highlight only the longest matching path, so Home is not lit on every page under it.
    bookmarks = get_bookmarks_for_ring(ring)
    home = str(BASE_DIR)
    best, best_len = None, -1
    if current_path.startswith('/'):
        for label, pth in bookmarks:
            if (current_path == pth or (pth != home and current_path.startswith(pth + '/'))) and len(pth) > best_len:
                best, best_len = label, len(pth)
    files = []
    for label, pth in bookmarks:
        cls = ('active' if best == label else '') + (' mono' if label == 'CLAUDE.md' else '')
        files.append(f'<a href="/browse{esc(pth)}" class="{cls.strip()}"><span class="lbl">{esc(label)}</span></a>')
    out.append(f'<div class="sb-grp sb-files"><h2>Files</h2>'
               f'<button type="button" class="sb-filesicon" id="sb-filesicon" title="Files: opens the sidebar" aria-label="Files: opens the sidebar">{_SB_ICONS["folder"]}</button>'
               f'<div class="sb-filelinks">{"".join(files)}</div></div>')
    return '\n  '.join(out)


# The voice bridge (voice-bridge/ in this repo). FILE_EXPLORER_VOICE_URL is the
# call page, e.g. https://<your-mac>:9443 — unset, the sidebar has no telephone.
# The bridge's folder holds calls/ (one record per call, shown on /conversations)
# and state.json; the default is the copy that ships beside this file's repo.
VOICE_URL = os.environ.get("FILE_EXPLORER_VOICE_URL", "").rstrip('/')
VOICE_BRIDGE_DIR = Path(os.environ.get("FILE_EXPLORER_VOICE_BRIDGE_DIR",
                                       str(Path(__file__).resolve().parents[2] / 'voice-bridge')))


def make_call_launcher() -> str:
    """The telephone, an object at the foot of the sidebar. A plain external <a>: different
    origin and https (the mic needs a secure page), deliberately outside Turbo. Lit when the
    voice bridge is listening, dimmed when it is not. Absent with no FILE_EXPLORER_VOICE_URL."""
    if not VOICE_URL:
        return ''
    open_ = _voice_line_open()
    # The bridge learns which Tailscale address belongs to whom the first time a caller picks
    # their name on the call page; pass that along so the right DM thread opens without a tap.
    user = ''
    try:
        devices = json.loads((VOICE_BRIDGE_DIR / 'state.json').read_text()).get('devices', {})
        user = devices.get(request.remote_addr, '')
    except Exception:
        pass
    href = html_mod.escape(VOICE_URL + (f'/?user={urllib.parse.quote(str(user))}' if user else ''), quote=True)
    who = html_mod.escape(ASSISTANT_NAME)
    title = f'Call {who}' if open_ else f'Call {who} (the line is closed)'
    return (f'<a id="call-agent" class="sb-phone{" open" if open_ else ""}" href="{href}" target="_blank" rel="noopener" title="{title}">'
            '<svg viewBox="0 0 58 46" aria-hidden="true">'
            '<path d="M9 14h40l5 24a5 5 0 0 1-5 6H9a5 5 0 0 1-5-6z" fill="#2B211B" stroke="#0c0806"/>'
            '<circle cx="29" cy="29" r="12" fill="#17110D" stroke="#8E6C47" stroke-width="1"/>'
            '<g fill="#E8D8B8"><circle cx="33.1" cy="21.8" r="1.5"/><circle cx="36.2" cy="24.9" r="1.5"/><circle cx="37.3" cy="29" r="1.5"/><circle cx="36.2" cy="33.1" r="1.5"/><circle cx="33.1" cy="36.2" r="1.5"/><circle cx="29" cy="37.3" r="1.5"/><circle cx="24.9" cy="36.2" r="1.5"/><circle cx="21.8" cy="33.1" r="1.5"/><circle cx="20.7" cy="29" r="1.5"/><circle cx="21.8" cy="24.9" r="1.5"/></g>'
            '<circle cx="29" cy="29" r="4" fill="#D4A574"/><circle class="pilot" cx="49" cy="39" r="2"/>'
            '<path d="M3 9a7 7 0 0 1 7-7h38a7 7 0 0 1 7 7v2a5 5 0 0 1-5 5h-4a4 4 0 0 1-4-4v-1H16v1a4 4 0 0 1-4 4H8a5 5 0 0 1-5-5z" fill="#EFE3C8" stroke="#8a7a5c" stroke-width=".8"/>'
            '<path d="M8 5.5h42" stroke="#fff" stroke-opacity=".55" stroke-width="1.2" stroke-linecap="round"/></svg>'
            f'<b>Call {who}</b></a>')


def _voice_line_open() -> bool:
    """Is the voice bridge listening? A 150 ms TCP probe; never blocks a render for long."""
    import socket
    try:
        port = urllib.parse.urlparse(VOICE_URL).port or 443
        with socket.create_connection(("127.0.0.1", port), timeout=0.15):
            return True
    except OSError:
        return False


def make_breadcrumb(path):
    parts = Path(path).parts
    crumbs = []
    for i, part in enumerate(parts):
        full = "/".join(parts[:i+1])
        if not full.startswith("/"):
            full = "/" + full
        crumbs.append(f'<a href="/browse{full}">{part}</a>')
    return ' <span class="sep">/</span> '.join(crumbs)


def lang_for_ext(ext):
    mapping = {
        '.py': 'python', '.rb': 'ruby', '.js': 'javascript', '.ts': 'typescript',
        '.jsx': 'javascript', '.tsx': 'typescript', '.json': 'json', '.yml': 'yaml',
        '.yaml': 'yaml', '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
        '.css': 'css', '.html': 'html', '.sql': 'sql', '.rs': 'rust',
        '.go': 'go', '.java': 'java', '.c': 'c', '.cpp': 'cpp', '.swift': 'swift',
        '.toml': 'toml', '.xml': 'xml', '.erb': 'erb',
    }
    return mapping.get(ext, '')


def _file_icon_svg(name):
    """Return an SVG icon for a file based on its extension."""
    ext = Path(name).suffix.lower().lstrip('.')
    return FILE_TYPE_SVGS.get(ext, FILE_TYPE_SVGS['_default'])


def _page_title(path_label):
    """Compute the browser tab title from a _render_page label.

    Filesystem paths -> "<basename> — <parent>" (or "Home" for BASE_DIR).
    Tasks/Conversations labels get friendly names. Everything gets the
    configured DISPLAY_NAME suffix.
    """
    if path_label.startswith('/'):
        p = Path(path_label)
        if str(p) == str(BASE_DIR):
            title = 'Home'
        else:
            parent = p.parent.name or '/'
            title = f'{p.name} — {parent}'
    elif path_label == 'Desk':
        return html_mod.escape(_desk_name())
    elif path_label == 'Scheduled Tasks':
        title = 'Tasks'
    elif path_label.startswith('Task: '):
        title = f'{path_label[len("Task: "):]} — Tasks'
    elif path_label == 'Conversations':
        title = 'Conversations'
    elif path_label == 'Health':
        title = 'Health'
    elif path_label == 'Models':
        title = 'Models'
    elif path_label.startswith('Conversation: '):
        title = f'{path_label[len("Conversation: "):]} — Conversations'
    else:
        title = path_label
    return html_mod.escape(f'{title} · {DISPLAY_NAME}')


import calls as voice_calls   # voice calls on the conversations page (calls.py next to this file)
# Records live in the voice bridge's calls/ folder. With no such folder there are
# no calls, the Calls tab is not drawn and /conversations/call/<ts> is a 404.
voice_calls.configure(calls_dir=VOICE_BRIDGE_DIR / 'calls', sessions_file=BOT_DIR / '.sessions.json',
                      agent_name=ASSISTANT_NAME)


def _page_kind(path_label):
    """file | html | dir | page. Drives the sidebar default: a file
    gets the window, so the sidebar starts hidden there; an .html file goes full-window."""
    if path_label.startswith('/'):
        pth = Path(path_label)
        if pth.is_file():
            return 'html' if pth.suffix.lower() in ('.html', '.htm') else 'file'
        return 'dir'
    return 'desk' if path_label == 'Desk' else 'page'


def _render_page(path_label, content):
    """Wrap content in the full HTML template with sidebar and breadcrumb."""
    page = HTML_TEMPLATE.replace('SIDEBAR_LINKS', make_sidebar(path_label)).replace('CALL_LAUNCHER', make_call_launcher())
    page = page.replace('BREADCRUMB', '' if path_label in ('Desk', 'Trust') else make_breadcrumb(path_label))
    page = page.replace('PAGE_TITLE', _page_title(path_label))
    page = page.replace('PAGE_KIND', _page_kind(path_label))
    page = page.replace('CONTENT', content)
    return Response(page, content_type='text/html; charset=utf-8')


# ============================================================
# TRUST BATTERY — one JSON file per person in TRUST_BATTERY_DIR
# ============================================================
TRUST_BATTERY_DIR = Path(os.environ.get("FILE_EXPLORER_TRUST_BATTERY_DIR",
                                        str(BASE_DIR / "trust-battery")))


def _trust_battery_people():
    """Every <name>.json in the battery directory, sorted. Empty when unused."""
    if not TRUST_BATTERY_DIR.is_dir():
        return []
    return sorted(f.stem for f in TRUST_BATTERY_DIR.glob("*.json"))


def _battery_color(charge):
    """Return a color for the battery charge level."""
    if charge < 25:
        return '#EF4444'
    elif charge < 50:
        return '#F59E0B'
    elif charge < 75:
        return '#84CC16'
    return '#22C55E'


def _battery_tier(charge):
    """Return autonomy tier name for a charge level."""
    if charge < 25:
        return 'PROPOSE AND WAIT'
    elif charge < 50:
        return 'ROUTINE EXECUTION'
    elif charge < 75:
        return 'JUDGMENT CALLS'
    return 'FULL AUTONOMY'


def _sparkline_svg(history, color):
    """Generate an inline SVG sparkline from battery history."""
    if not history:
        return '<svg width="180" height="40" viewBox="0 0 180 40"></svg>'
    entries = history[-30:]
    w, h = 180, 40
    points = []
    for i, entry in enumerate(entries):
        x = (i / max(len(entries) - 1, 1)) * w
        y = h - (entry.get('charge_after', 20) / 100.0) * h
        points.append(f'{x:.1f},{y:.1f}')
    polyline = ' '.join(points)
    # Add a faint area fill
    area_points = f'0,{h} ' + polyline + f' {w},{h}'
    return f'''<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" style="display:block;">
        <polygon points="{area_points}" fill="{color}" opacity="0.08"/>
        <polyline points="{polyline}" fill="none" stroke="{color}"
            stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>'''


def _trust_battery_widget():
    """Return HTML for the trust battery widget on the home page."""
    people = _trust_battery_people()
    if not people:
        return ''
    cards = []
    for name in people:
        fpath = TRUST_BATTERY_DIR / f'{name}.json'
        try:
            data = json.loads(fpath.read_text())
        except Exception:
            data = {'person': name, 'current_charge': 20.0, 'history': []}

        charge = data.get('current_charge', 20.0)
        color = _battery_color(charge)
        tier = _battery_tier(charge)
        history = data.get('history', [])
        sparkline = _sparkline_svg(history, color)

        # Latest delta info
        delta_html = '<span style="color:var(--text-tertiary);">No history yet</span>'
        reasoning_html = ''
        if history:
            last = history[-1]
            d = last.get('delta', 0)
            decay = last.get('decay_applied', False)
            date = last.get('date', '')
            sign = '+' if d >= 0 else ''
            delta_color = '#86EFAC' if d > 0 else '#EF4444' if d < 0 else 'var(--text-tertiary)'
            delta_parts = [f'<span style="color:{delta_color};">{sign}{d}</span>']
            if decay:
                delta_parts.append('<span style="color:#EF4444;">-0.5 decay</span>')
            delta_html = f'{" + ".join(delta_parts)} on {date}'

            # Top 2 reasoning bullets
            reasons = last.get('reasoning', [])[:2]
            if reasons:
                reason_lines = ''.join(
                    f'<div style="margin-top:2px;">{r}</div>' for r in reasons
                )
                reasoning_html = f'''<div style="font-size:11px; color:var(--text-tertiary);
                    margin-top:6px; line-height:1.4; border-top:1px solid var(--border-subtle);
                    padding-top:6px;">{reason_lines}</div>'''

        # Battery fill bar
        fill_width = max(charge, 1)

        cards.append(f'''<div style="flex:1 1 260px; min-width:0; background:var(--bg-surface);
            border-radius:8px; padding:16px; border:1px solid var(--border-subtle);">
            <div style="display:flex; justify-content:space-between; align-items:baseline; margin-bottom:8px;">
                <span style="font-size:13px; color:var(--text-secondary); text-transform:capitalize;">{name}</span>
                <span style="font-size:22px; color:{color}; font-weight:700;">{charge:.1f}%</span>
            </div>
            <div style="height:4px; background:var(--bg-elevated); border-radius:2px; margin-bottom:8px;">
                <div style="height:100%; width:{fill_width:.1f}%; background:{color}; border-radius:2px;
                    transition:width 0.3s ease;"></div>
            </div>
            <div style="font-size:10px; letter-spacing:0.08em; color:var(--text-tertiary); margin-bottom:10px;">{tier}</div>
            {sparkline}
            <div style="font-size:11px; color:var(--text-tertiary); margin-top:8px;">
                {delta_html}
                <span style="float:right;"><a href="/browse{TRUST_BATTERY_DIR}/{name}.json"
                    style="color:var(--accent); text-decoration:none;">history</a></span>
            </div>
            {reasoning_html}
        </div>''')

    return f'''<div style="display:flex; flex-wrap:wrap; gap:16px; padding:16px 0; border-bottom:1px solid var(--border-subtle);
        margin-bottom:8px;">{''.join(cards)}</div>'''


# ============================================================
# CONVERSATION LOG HELPERS
# ============================================================

# Claude Code keeps one folder of session logs per working directory, named
# after the path with every non-alphanumeric character turned into a dash. The
# bot runs from the home directory, so that is the default; set
# FILE_EXPLORER_CONVERSATIONS_DIR if yours runs somewhere else.
CONVERSATIONS_DIR = Path(os.environ.get(
    "FILE_EXPLORER_CONVERSATIONS_DIR",
    str(Path.home() / '.claude' / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(Path.home())))))
if not CONVERSATIONS_DIR.exists():
    for _d in _get_session_dirs():
        CONVERSATIONS_DIR = _d
        break


def _find_session_file(session_id):
    # Composite id "<parent>--agent-<agentId>" → sidechain (subagent) transcript
    # stored at <dir>/<parent>/subagents/agent-<agentId>.jsonl
    if '--agent-' in session_id:
        parent, aid = session_id.split('--agent-', 1)
        return CONVERSATIONS_DIR / parent / 'subagents' / f'agent-{aid}.jsonl'
    return CONVERSATIONS_DIR / f'{session_id}.jsonl'


# --- Slack identity mapping ----------------------------------------------
# Raw Slack user IDs are noise for a human reading a transcript; the IDs named
# in FILE_EXPLORER_SLACK_USERS (SLACK_ID_NAMES, top of file) are shown as names
# everywhere text is rendered. With none configured the patterns match nothing.
_SLACK_IDS_ALT = '|'.join(re.escape(k) for k in SLACK_ID_NAMES) if SLACK_ID_NAMES else r'(?!x)x'
# [label](UID) markdown-style Slack framing → just the name
_SLACK_LINK_RE = re.compile(r'\[([^\]\n]{0,60})\]\((' + _SLACK_IDS_ALT + r')\)')
# <@UID> mention form → @Name
_SLACK_MENTION_RE = re.compile(r'<@(' + _SLACK_IDS_ALT + r')>')
# bare UID
_SLACK_BARE_RE = re.compile(r'\b(' + _SLACK_IDS_ALT + r')\b')


def _subst_slack_ids(text):
    """Replace known Slack user IDs with human names in rendered text."""
    if not text or 'U0' not in text:
        return text
    text = _SLACK_LINK_RE.sub(lambda m: SLACK_ID_NAMES[m.group(2)], text)
    text = _SLACK_MENTION_RE.sub(lambda m: '@' + SLACK_ID_NAMES[m.group(1)], text)
    return _SLACK_BARE_RE.sub(lambda m: SLACK_ID_NAMES[m.group(1)], text)


def _esc(text):
    """html-escape with Slack IDs mapped to names first."""
    return html_mod.escape(_subst_slack_ids(text))


def _agent_links_for(session_id, f):
    """Map Agent tool_use ids → viewer URLs of their sidechain transcripts.

    Subagent runs live at <dir>/<session>/subagents/agent-<id>.jsonl with a
    sibling agent-<id>.meta.json whose toolUseId is the parent transcript's
    Agent tool_use block id — an exact parent→sidechain mapping.
    """
    links = {}
    if '--agent-' in session_id:
        return links
    sub = f.parent / f.stem / 'subagents'
    if not sub.is_dir():
        return links
    try:
        metas = sorted(sub.glob('agent-*.meta.json'))
    except OSError:
        return links
    for meta_f in metas:
        try:
            meta = json.loads(meta_f.read_text())
        except Exception:
            continue
        tid = meta.get('toolUseId')
        aid = meta_f.name[len('agent-'):-len('.meta.json')]
        if tid and aid:
            links[tid] = f'/conversations/{session_id}--agent-{aid}'
    return links


def _conversation_ctx(session_id):
    """Per-session render context: speaker naming, agent links."""
    f = _find_session_file(session_id)
    return {
        'session_id': session_id,
        'assistant_label': ASSISTANT_NAME,
        'agent_links': _agent_links_for(session_id, f),
        # Fork needs the Slack bot's CLI, a Slack thread on record, and a supervisor
        'forkable': ('--agent-' not in session_id and _fork_available()
                     and _visitor_ring() <= 1
                     and bool(_session_slack_channel(session_id))),
    }


def _fmt_tokens(n):
    """Compact token count: 946 → '946', 45_800 → '46k', 2_130_000 → '2.1M'."""
    n = int(n or 0)
    if n >= 10_000_000:
        return f'{n / 1e6:.0f}M'
    if n >= 1_000_000:
        return f'{n / 1e6:.1f}M'
    if n >= 1_000:
        return f'{n / 1e3:.0f}k'
    return str(n)

# --- Session stats (detail-page panel) ----------------------------------
# Totals across a session AND every subagent/workflow agent it spawned.
# One API response is written as several JSONL lines (one per content block)
# that repeat the same usage, so usage is keyed by message id, last line wins.
# Cached per session until any of its files changes (mtime, size).
_STATS_CACHE = {}
_STATS_ACTIVE_GAP = 300   # a gap longer than 5 min of silence isn't active time


def _session_stat_files(session_id):
    f = _find_session_file(session_id)
    if not f.exists():
        return f, []
    subs = []
    if '--agent-' not in session_id:
        sub = f.parent / f.stem / 'subagents'
        if sub.is_dir():
            subs = sorted(sub.rglob('agent-*.jsonl'))
    return f, subs


def _count_lines(path):
    try:
        st = path.stat()
        if st.st_size > 5_000_000:
            return 0
        data = path.read_bytes()
    except OSError:
        return 0
    if b'\0' in data[:8192]:
        return 0
    return data.count(b'\n') + (1 if data and not data.endswith(b'\n') else 0)


def session_stats(session_id):
    main, subs = _session_stat_files(session_id)
    if not main.exists():
        return None
    files = [main] + subs
    try:
        sig = tuple((str(p), p.stat().st_mtime, p.stat().st_size) for p in files)
    except OSError:
        sig = None
    hit = _STATS_CACHE.get(session_id)
    if sig and hit and hit[0] == sig:
        return hit[1]

    fresh = cache_write = cache_read = out = 0
    tool_calls = 0
    written, edited = set(), set()
    stamps = []
    subagent_secs = 0
    for p in files:
        usage = {}
        tool_ids = set()
        first = last = None
        try:
            fh = open(p, errors='replace')
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"timestamp"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                t = obj.get('type')
                if t not in ('user', 'assistant'):
                    continue
                ts = obj.get('timestamp')
                if ts:
                    try:
                        dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                        stamps.append(dt)
                        first = first or dt
                        last = dt
                    except ValueError:
                        pass
                if t != 'assistant':
                    continue
                msg = obj.get('message') or {}
                if msg.get('model') == '<synthetic>':
                    continue
                key = msg.get('id') or obj.get('requestId') or obj.get('uuid')
                usage[key] = msg.get('usage') or {}
                for c in msg.get('content') or []:
                    if not isinstance(c, dict) or c.get('type') != 'tool_use':
                        continue
                    if c.get('id') in tool_ids:
                        continue
                    tool_ids.add(c.get('id'))
                    tool_calls += 1
                    fp = (c.get('input') or {}).get('file_path')
                    if fp and c.get('name') == 'Write':
                        written.add(fp)
                    elif fp and c.get('name') in ('Edit', 'MultiEdit', 'NotebookEdit'):
                        edited.add(fp)
        for u in usage.values():
            try:
                fresh += int(u.get('input_tokens') or 0)
                cache_write += int(u.get('cache_creation_input_tokens') or 0)
                cache_read += int(u.get('cache_read_input_tokens') or 0)
                out += int(u.get('output_tokens') or 0)
            except (TypeError, ValueError):
                pass
        if p is not main and first and last:
            subagent_secs += (last - first).total_seconds()

    stamps.sort()
    active = sum(g for g in ((b - a).total_seconds() for a, b in zip(stamps, stamps[1:]))
                 if g < _STATS_ACTIVE_GAP)
    total_in = fresh + cache_write + cache_read
    result = {
        'tokens_in': total_in,
        'tokens_out': out,
        'cache_read_pct': round(100 * cache_read / total_in, 1) if total_in else 0,
        'cache_write_pct': round(100 * cache_write / total_in, 1) if total_in else 0,
        'active_secs': int(active),
        'subagents': len(subs),
        'subagent_secs': int(subagent_secs),
        'tool_calls': tool_calls,
        'files_written': len(written),
        'files_edited': len(edited),
        'loc': sum(_count_lines(Path(fp)) for fp in written | edited),
    }
    if sig:
        _STATS_CACHE[session_id] = (sig, result)
    return result


# --- Session metadata cache ---------------------------------------------
# Parsing every .jsonl on each /conversations load is slow (1,000+ files,
# some tens of MB). Cache each file's parsed metadata keyed by path, and only
# re-parse files whose (mtime, size) changed or that are new. The cache is
# guarded by a lock (Waitress runs 8 threads) and persisted to ~/.cache so a
# server restart doesn't re-parse everything.
_SESSIONS_CACHE = {}          # path(str) -> {'mtime', 'size', 'meta'}
_SESSIONS_CACHE_LOCK = threading.Lock()
_SESSIONS_CACHE_LOADED = False
SESSIONS_CACHE_FILE = Path.home() / '.cache' / 'file-explorer-sessions.json'

# bot.py keeps its thread -> session map and its audit log beside itself.
SLACK_SESSIONS_FILE = BOT_DIR / '.sessions.json'
SLACK_AUDIT_LOG = BOT_DIR / 'audit.log'


def get_slack_url_for_session(session_id):
    """Deep link back to the Slack thread a session came from, when there is one."""
    if not SLACK_TEAM_DOMAIN:
        return None
    return _slack_url_from(SLACK_SESSIONS_FILE, SLACK_AUDIT_LOG, session_id)


def _slack_url_from(sessions_file, audit_log, session_id):
    try:
        # Load thread_ts -> session_id mapping, reverse it
        with open(sessions_file) as f:
            sessions = json.load(f)
        thread_ts = None
        for ts, sid in sessions.items():
            if sid == session_id:
                thread_ts = ts
                break
        if not thread_ts:
            return None

        # Find channel from audit log
        channel = None
        with open(audit_log) as f:
            for line in f:
                if f'SESSION:{session_id}' in line:
                    for part in line.strip().split(' | '):
                        if part.startswith('CHANNEL:'):
                            channel = part.split(':', 1)[1]
                            break
                    if channel:
                        break
        if not channel:
            return None

        # Construct Slack archive URL
        ts_clean = thread_ts.replace('.', '')
        return f'https://{SLACK_TEAM_DOMAIN}.slack.com/archives/{channel}/p{ts_clean}'
    except Exception:
        return None


def _short_model(model_id):
    """'claude-opus-4-8-20260115' -> 'opus-4-8'; '' stays ''."""
    m = re.sub(r'^claude-', '', model_id or '')
    m = re.sub(r'-\d{8}$', '', m)
    return m


def _parse_session_file(f, stat):
    """Parse one JSONL session file into its metadata dict (no caching)."""
    size = stat.st_size
    mtime = stat.st_mtime

    # Efficient scan: read line by line, extract metadata without loading entire file
    first_user_msg = ''
    first_timestamp = None
    last_timestamp = None
    msg_count = 0
    user_count = 0
    assistant_count = 0
    entrypoint = ''
    tokens_in = 0
    tokens_out = 0
    sidechain = None
    model = ''

    with open(f) as fh:
        for line in fh:
            try:
                obj = json.loads(line)
                t = obj.get('type')
                ts = obj.get('timestamp')

                if t in ('user', 'assistant') and sidechain is None:
                    sidechain = bool(obj.get('isSidechain'))

                if t == 'user':
                    user_count += 1
                    msg_count += 1
                    if ts and not first_timestamp:
                        first_timestamp = ts
                    if ts:
                        last_timestamp = ts
                    if not entrypoint:
                        entrypoint = obj.get('entrypoint', '')
                    if not first_user_msg:
                        msg = obj.get('message', {})
                        content = msg.get('content', '')
                        if isinstance(content, str):
                            first_user_msg = content[:300]
                        elif isinstance(content, list):
                            for c in content:
                                if isinstance(c, dict) and c.get('type') == 'text':
                                    first_user_msg = c.get('text', '')[:300]
                                    break

                elif t == 'assistant':
                    assistant_count += 1
                    msg_count += 1
                    if ts:
                        last_timestamp = ts
                    if not model:
                        model = _short_model((obj.get('message') or {}).get('model') or '')
                    usage = (obj.get('message') or {}).get('usage') or {}
                    try:
                        tokens_in += (int(usage.get('input_tokens') or 0)
                                      + int(usage.get('cache_creation_input_tokens') or 0)
                                      + int(usage.get('cache_read_input_tokens') or 0))
                        tokens_out += int(usage.get('output_tokens') or 0)
                    except (TypeError, ValueError):
                        pass
            except (json.JSONDecodeError, KeyError):
                continue

    # Classify source from the RAW first message, before preview stripping
    kind, source = _classify_session_source(first_user_msg)

    # Clean up the preview - strip Slack forwarding prefix
    preview = first_user_msg
    slack_prefix = re.match(
        r'(?:You received this message .+? respond with exactly: SKIP'
        r'|A new message in (?:public |private )?channel #\S+ .+? in ALL other cases\.)\s*',
        preview, re.DOTALL
    )
    if slack_prefix:
        preview = preview[slack_prefix.end():]
    # Also strip scheduled task boilerplate
    if preview and len(preview) > 300:
        preview = preview[:300]
    preview = preview.strip().replace('\n', ' ')[:100]

    return {
        'id': f.stem,
        'path': str(f),
        'size': size,
        'mtime': mtime,
        'first_timestamp': first_timestamp,
        'last_timestamp': last_timestamp,
        'msg_count': msg_count,
        'user_count': user_count,
        'assistant_count': assistant_count,
        'preview': preview,
        'entrypoint': entrypoint,
        'kind': kind,
        'source': source,
        'tokens_in': tokens_in,
        'tokens_out': tokens_out,
        'model': model,
        'sidechain': bool(sidechain),
    }


def _load_sessions_cache_from_disk():
    """Populate the in-memory cache from the persisted JSON file (best effort).

    Called once, under the cache lock. Corrupt/missing files are ignored so we
    simply fall back to a full parse.
    """
    global _SESSIONS_CACHE_LOADED
    if _SESSIONS_CACHE_LOADED:
        return
    _SESSIONS_CACHE_LOADED = True
    try:
        with open(SESSIONS_CACHE_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for path, entry in data.items():
                if (isinstance(entry, dict)
                        and 'mtime' in entry and 'size' in entry
                        and isinstance(entry.get('meta'), dict)
                        and 'kind' in entry['meta']):
                    _SESSIONS_CACHE[path] = entry
    except Exception:
        # Missing or corrupt cache — start empty, full parse will rebuild it.
        _SESSIONS_CACHE.clear()


def _write_sessions_cache_to_disk(snapshot):
    """Atomically persist a snapshot of the cache (temp file + rename)."""
    try:
        SESSIONS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(SESSIONS_CACHE_FILE.parent),
            prefix='.sessions-cache-', suffix='.tmp',
        )
        try:
            with os.fdopen(fd, 'w') as fh:
                json.dump(snapshot, fh)
            os.replace(tmp, SESSIONS_CACHE_FILE)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception:
        # Persistence is best-effort; a failure here must not break the page.
        pass


_SCHEDULED_PREFIX_CACHE = None


def _scheduled_prompt_prefixes():
    """Leading literal text (pre-variable) of each ~/scripts/*.sh claude prompt.
    Cached at module level; used to flag cron/scheduled sessions cheaply."""
    global _SCHEDULED_PREFIX_CACHE
    if _SCHEDULED_PREFIX_CACHE is not None:
        return _SCHEDULED_PREFIX_CACHE
    prefixes = []
    try:
        prompts = []
        for base in (TASKS_DIR, TASKS_ARCHIVE_DIR):
            for pm in base.glob('*/prompt.md'):
                try:
                    prompts.append(_resolve_prompt_tokens(pm.read_text(), str(pm.parent / 'run.sh')))
                except Exception:
                    pass
        for sh in list((Path.home() / 'scripts').glob('*.sh')) + list((TASKS_ARCHIVE_DIR / 'pre-migration').glob('*.sh')):
            prompts.append(extract_claude_prompt(str(sh)))
        for prompt in prompts:
            if not prompt:
                continue
            lead = re.split(_PROMPT_VAR_RE, prompt)[0]
            lead = lead.replace('\\n', ' ').replace('\n', ' ').strip()[:40]
            if len(lead) >= 25:
                prefixes.append(lead)
    except Exception:
        pass
    _SCHEDULED_PREFIX_CACHE = prefixes
    return prefixes


# Obvious cron/scheduled phrasing not caught by script-prefix matching (wrapper
# scripts that build the prompt in a $VAR, or heredoc prompts).
# Configure with the phrases your own prompts open with
# (FILE_EXPLORER_SCHEDULED_PHRASES); with none set, only prefix matching applies.
_SCHEDULED_PHRASES = [x.strip() for x in
                      os.environ.get("FILE_EXPLORER_SCHEDULED_PHRASES", "").split(",") if x.strip()]
_SCHEDULED_PHRASE_RE = (re.compile("|".join(re.escape(x) for x in _SCHEDULED_PHRASES),
                                   re.IGNORECASE)
                        if _SCHEDULED_PHRASES else None)
_SLACK_DM_RE = re.compile(r'^\[[^\]]+\]\(U[A-Z0-9]+\):')
_SLACK_CHANNEL_RE = re.compile(r'(?:public |private )?channel #([A-Za-z0-9_-]+)')


def _classify_session_source(first_user_msg):
    """Classify a session by its RAW first user message (before preview stripping).
    Returns (kind, source) where kind is channel|dm|scheduled|terminal."""
    if not first_user_msg:
        return 'terminal', 'Terminal'
    m = first_user_msg.lstrip()
    ch = _SLACK_CHANNEL_RE.search(m[:120])
    if ch:
        return 'channel', '#' + ch.group(1)
    if (m.startswith('You received this message')
            or _SLACK_DM_RE.match(m)
            or m.startswith(f'[You ({ASSISTANT_NAME})]:')):
        return 'dm', 'DM'
    norm = m.replace('\n', ' ')[:50]
    for key in _scheduled_prompt_prefixes():
        if norm.startswith(key) or key.startswith(norm[:40]):
            return 'scheduled', 'Scheduled'
    if _SCHEDULED_PHRASE_RE and _SCHEDULED_PHRASE_RE.search(m[:200]):
        return 'scheduled', 'Scheduled'
    return 'terminal', 'Terminal'


def list_conversation_sessions():
    """List all JSONL conversation sessions with metadata.

    Backed by an in-memory (and disk-persisted) cache keyed by file path. Only
    files that are new or whose (mtime, size) changed are re-parsed; deleted
    files are evicted. Return contract is unchanged: same keys, sorted by mtime
    descending.
    """
    sessions = []

    # Stat every file (cheap) outside the lock, and figure out which files
    # actually need a (slow) re-parse.
    current = {}   # path(str) -> (file, mtime, size)
    for d in (CONVERSATIONS_DIR,):
        if not d.exists():
            continue
        for f in d.glob('*.jsonl'):
            try:
                stat = f.stat()
            except OSError:
                continue
            current[str(f)] = (f, stat.st_mtime, stat.st_size)
    if not current:
        return sessions

    with _SESSIONS_CACHE_LOCK:
        _load_sessions_cache_from_disk()
        # Decide what needs parsing while holding the lock (cheap comparisons).
        to_parse = []
        for path, (f, mtime, size) in current.items():
            entry = _SESSIONS_CACHE.get(path)
            # 'tokens_in'/'model' missing = entry persisted before that field
            # landed — re-parse once so rows never show blanks.
            if (entry is None or entry['mtime'] != mtime or entry['size'] != size
                    or 'tokens_in' not in entry['meta']
                    or 'model' not in entry['meta']):
                to_parse.append((path, f, mtime, size))

    # Parse the stale/new files OUTSIDE the lock (the expensive part).
    parsed = {}
    for path, f, mtime, size in to_parse:
        try:
            stat_holder = type('S', (), {'st_size': size, 'st_mtime': mtime})()
            meta = _parse_session_file(f, stat_holder)
            parsed[path] = {'mtime': mtime, 'size': size, 'meta': meta}
        except Exception:
            continue

    changed = False
    with _SESSIONS_CACHE_LOCK:
        # Apply freshly parsed entries.
        for path, entry in parsed.items():
            _SESSIONS_CACHE[path] = entry
            changed = True
        # Evict entries for files that no longer exist.
        for path in list(_SESSIONS_CACHE.keys()):
            if path not in current:
                del _SESSIONS_CACHE[path]
                changed = True
        # Build the result from the cache (only for currently-present files).
        for path in current:
            entry = _SESSIONS_CACHE.get(path)
            # Sidechain (subagent) sessions are noise on the index — they're
            # reachable from their parent transcript instead.
            if entry and not entry['meta'].get('sidechain'):
                sessions.append(dict(entry['meta']))
        snapshot = dict(_SESSIONS_CACHE) if changed else None

    if snapshot is not None:
        _write_sessions_cache_to_disk(snapshot)

    sessions.sort(key=lambda s: s['mtime'], reverse=True)
    return sessions


def parse_conversation(session_id):
    """Parse a JSONL conversation file into structured messages for rendering."""
    f = _find_session_file(session_id)
    if not f.exists():
        return None

    messages = []
    with open(f) as fh:
        for line in fh:
            try:
                obj = json.loads(line)
                t = obj.get('type')

                if t == 'user':
                    msg = obj.get('message', {})
                    content = msg.get('content', '')
                    timestamp = obj.get('timestamp', '')
                    is_meta = obj.get('isMeta', False)
                    source_tool_id = obj.get('sourceToolUseID', '')

                    # Content can be a string (user text) or list (tool results)
                    blocks = []
                    if isinstance(content, str):
                        blocks.append({'type': 'text', 'text': content})
                    elif isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict):
                                blocks.append(c)

                    messages.append({
                        'role': 'user',
                        'timestamp': timestamp,
                        'blocks': blocks,
                        'is_meta': is_meta,
                        'source_tool_id': source_tool_id,
                        'index': len(messages),
                    })

                elif t == 'assistant':
                    msg = obj.get('message', {})
                    content = msg.get('content', [])
                    timestamp = obj.get('timestamp', '')

                    blocks = []
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict):
                                blocks.append(c)
                    elif isinstance(content, str):
                        blocks.append({'type': 'text', 'text': content})

                    messages.append({
                        'role': 'assistant',
                        'timestamp': timestamp,
                        'blocks': blocks,
                        'model': msg.get('model', ''),
                        'index': len(messages),
                    })

            except (json.JSONDecodeError, KeyError):
                continue

    return messages


def _full_block_details(ctx, msg_index, block_idx, label):
    """Expandable, lazily-fetched full I/O for a tool block (default collapsed).

    The <pre> starts empty; a delegated toggle handler fetches the full
    pretty-printed content from /api/conversations/<sid>/block/<msg>/<block>
    on first open, so big sessions don't bloat the page HTML.
    """
    if not ctx or msg_index is None:
        return ''
    sid = html_mod.escape(str(ctx.get('session_id', '')), quote=True)
    return (f'<details class="tool-full" data-session="{sid}" '
            f'data-msg="{msg_index}" data-block="{block_idx}">'
            f'<summary>{label}</summary>'
            f'<pre class="tool-full-pre" data-state="empty"></pre></details>')


def _render_conversation_block(block, block_idx, ctx=None, msg_index=None):
    """Render a single content block (text, thinking, tool_use, tool_result) as HTML."""
    btype = block.get('type', '')

    if btype == 'text':
        text = _subst_slack_ids(block.get('text', ''))
        escaped = html_mod.escape(text)
        return f'<div class="conv-text"><div class="conv-markdown" data-raw="{html_mod.escape(text, quote=True)}">{escaped}</div></div>'

    elif btype == 'thinking':
        thinking = block.get('thinking', '')
        if not thinking.strip():
            # Frontier models persist only an encrypted signature — no
            # expandable UI promising content that isn't there.
            return '<div class="conv-thinking-empty">reasoning (encrypted by model)</div>'
        escaped = _esc(thinking)
        return f'''<details class="conv-thinking">
            <summary><span class="thinking-icon">
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"><circle cx="7" cy="7" r="5.5"/><path d="M5.5 5.5c0-1.1.7-1.8 1.5-1.8s1.5.7 1.5 1.8c0 .8-.6 1.2-1.5 1.5v.8"/><circle cx="7" cy="9.5" r=".4" fill="currentColor"/></svg>
            </span>Thinking</summary>
            <div class="thinking-body"><pre>{escaped}</pre></div>
        </details>'''

    elif btype == 'tool_use':
        name = block.get('name', 'Unknown tool')
        inp = block.get('input', {})
        tool_id = block.get('id', '')

        # Build a human-readable summary line
        summary = _tool_use_summary(name, inp)

        # Build the detail body
        detail_html = _render_tool_input(name, inp)
        detail_html += _full_block_details(ctx, msg_index, block_idx, 'full input')

        # Delegation: link an Agent call to its sidechain transcript when the
        # subagents/*.meta.json toolUseId matches this block's id.
        agent_link = ''
        if ctx and name in ('Agent', 'Task'):
            href = ctx.get('agent_links', {}).get(tool_id)
            if href:
                agent_link = (f' <a class="agent-link" href="{html_mod.escape(href, quote=True)}"'
                              f' onclick="event.stopPropagation()">&rarr; agent transcript</a>')

        return f'''<details class="conv-tool-use" data-tool-id="{html_mod.escape(tool_id)}">
            <summary><span class="tool-icon">
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 2.5l3 3-7.5 7.5H1v-3z"/><path d="M7 4l3 3"/></svg>
            </span><span class="tool-name">{html_mod.escape(name)}</span> <span class="tool-summary">{_esc(summary)}</span>{agent_link}</summary>
            <div class="tool-body">{detail_html}</div>
        </details>'''

    elif btype == 'tool_result':
        tool_use_id = block.get('tool_use_id', '')
        content = block.get('content', '')
        is_error = block.get('is_error', False)

        result_text = ''
        if isinstance(content, str):
            result_text = content
        elif isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict) and c.get('type') == 'text':
                    parts.append(c.get('text', ''))
            result_text = '\n'.join(parts)

        result_text = _subst_slack_ids(result_text)
        truncated = len(result_text) > 5000
        preview_text = result_text[:80].replace(chr(10), ' ')
        if truncated:
            result_text = result_text[:5000] + f'\n\n... ({len(result_text) - 5000} more characters truncated)'

        escaped = html_mod.escape(result_text)
        error_class = ' tool-error' if is_error else ''
        full_details = _full_block_details(ctx, msg_index, block_idx, 'full result')

        return f'''<details class="conv-tool-result{error_class}" data-tool-id="{html_mod.escape(tool_use_id)}">
            <summary><span class="result-icon">
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"><path d="M2.5 7.5l3 3 6-7"/></svg>
            </span>Result{' (error)' if is_error else ''} <span class="result-preview">{html_mod.escape(preview_text)}</span></summary>
            <div class="result-body"><pre>{escaped}</pre>{full_details}</div>
        </details>'''

    return ''


_SPEAKER_LINK_RE = re.compile(r'\[([^\]\n]{1,60})\]\((U[A-Z0-9]{6,})\):')
_SPEAKER_BARE_RE = re.compile(r'^\s*(U[A-Z0-9]{6,}):')
_SPEAKER_BRACKET_RE = re.compile(r'^\s*\[([A-Z][A-Za-z .\'-]{1,40})\]')


def _detect_user_speaker(blocks):
    """Name the human behind a Slack-framed user message, if identifiable."""
    for b in blocks:
        if b.get('type') != 'text':
            continue
        t = b.get('text', '')
        if not isinstance(t, str):
            return None
        m = _SPEAKER_BARE_RE.match(t)
        if m:
            return SLACK_ID_NAMES.get(m.group(1))
        m = _SPEAKER_BRACKET_RE.match(t)
        if m:
            return m.group(1).title()
        m = _SPEAKER_LINK_RE.search(t[:2000])
        if m:
            return SLACK_ID_NAMES.get(m.group(2)) or m.group(1)
        return None
    return None


def _render_message_html(msg, ctx=None):
    """Render one parsed-message dict to HTML, preserving skill/meta-collapse behavior."""
    role = msg['role']
    timestamp = msg.get('timestamp', '')
    is_meta = msg.get('is_meta', False)
    source_tool_id = msg.get('source_tool_id', '')
    msg_index = msg.get('index')
    ts_display = ''
    if timestamp:
        try:
            ts_dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            ts_display = ts_dt.astimezone().strftime('%-H:%M:%S')
        except Exception:
            pass

    assistant_label = (ctx or {}).get('assistant_label', ASSISTANT_NAME)
    extra_class = ''
    fork_btn = ''
    if role == 'user':
        blocks = msg.get('blocks', [])
        if blocks and all(b.get('type') == 'tool_result' for b in blocks):
            # A tool result echoed back is part of the tool exchange, not "YOU"
            role_label = 'Tool Result'
            extra_class = ' role-tool-result'
        else:
            role_label = _detect_user_speaker(blocks) or 'You'
            # Fork = branch a new Slack thread from just before this turn.
            # Only human turns of a Slack-born, non-sidechain session qualify.
            if (not is_meta and msg_index and ctx and ctx.get('forkable')):
                fork_btn = (f'<button type="button" class="conv-fork" data-msg="{msg_index}" '
                            f'title="Fork a new Slack thread from before this message">'
                            f'<svg width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 2.5v7"/><path d="M3 5.5c0 1.6 1.2 2.2 3 2.4s3 .8 3 2"/><circle cx="9" cy="2.5" r="1"/></svg>'
                            f'fork</button>')
    else:
        role_label = assistant_label

    # Detect skill/meta messages: collapse them
    if role == 'user' and is_meta and source_tool_id:
        skill_name = ''
        for block in msg['blocks']:
            text = block.get('text', '')
            if isinstance(text, str) and 'Base directory for this skill' in text:
                match = re.search(r'skills/([^/\n]+)', text)
                if match:
                    skill_name = match.group(1)
                break
        label = f'Skill loaded: {skill_name}' if skill_name else 'Skill prompt loaded'
        total_chars = sum(len(b.get('text', '')) for b in msg['blocks'])
        size_note = f'{total_chars:,} chars'

        return f'''<div class="conv-message role-{role} conv-meta-msg">
                <details class="conv-skill-loaded">
                    <summary>
                        <span class="skill-icon"><svg width="14" height="14" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M7 1.5v11"/><path d="M3.5 5l3.5-3.5L10.5 5"/><path d="M2 8.5h10"/><path d="M4 11h6"/></svg></span>
                        {html_mod.escape(label)} <span class="skill-size">({size_note})</span>
                    </summary>
                    <div class="skill-body">{''.join(_render_conversation_block(b, i, ctx, msg_index) for i, b in enumerate(msg['blocks']))}</div>
                </details>
            </div>'''

    blocks_html = []
    for i, block in enumerate(msg['blocks']):
        blocks_html.append(_render_conversation_block(block, i, ctx, msg_index))

    return f'''<div class="conv-message role-{role}{extra_class}">
            <div class="conv-role-label">{html_mod.escape(role_label)} <span class="conv-ts">{ts_display}</span>{fork_btn}</div>
            {"".join(blocks_html)}
        </div>'''


def _tool_use_summary(name, inp):
    """Return a short human-readable summary of a tool call."""
    if name == 'Read':
        return inp.get('file_path', '')
    elif name == 'Write':
        return inp.get('file_path', '')
    elif name == 'Edit':
        fp = inp.get('file_path', '')
        return fp
    elif name == 'Bash':
        desc = inp.get('description', '')
        cmd = inp.get('command', '')
        return desc if desc else (cmd[:80] if cmd else '')
    elif name == 'Grep':
        pattern = inp.get('pattern', '')
        path = inp.get('path', '')
        return f'/{pattern}/ in {path}' if path else f'/{pattern}/'
    elif name == 'Glob':
        return inp.get('pattern', '')
    elif name == 'Agent':
        return inp.get('description', inp.get('prompt', '')[:80])
    elif name == 'Skill':
        return inp.get('skill', '')
    elif name == 'TodoWrite':
        return ''
    else:
        return ''


def _render_tool_input(name, inp):
    """Render tool input as formatted HTML, with special treatment for Edit diffs."""
    if name == 'Edit':
        fp = html_mod.escape(inp.get('file_path', ''))
        old_s = inp.get('old_string', '')
        new_s = inp.get('new_string', '')
        replace_all = inp.get('replace_all', False)

        # Render as a diff
        old_lines = old_s.splitlines(keepends=True)
        new_lines = new_s.splitlines(keepends=True)

        diff = difflib.unified_diff(old_lines, new_lines, lineterm='')
        diff_lines = list(diff)

        if diff_lines:
            diff_html = []
            for line in diff_lines:
                escaped_line = _esc(line.rstrip('\n'))
                if line.startswith('+') and not line.startswith('+++'):
                    diff_html.append(f'<span class="diff-add">{escaped_line}</span>')
                elif line.startswith('-') and not line.startswith('---'):
                    diff_html.append(f'<span class="diff-del">{escaped_line}</span>')
                elif line.startswith('@@'):
                    diff_html.append(f'<span class="diff-hunk">{escaped_line}</span>')
                else:
                    diff_html.append(f'<span class="diff-ctx">{escaped_line}</span>')
            replace_note = ' <span class="diff-flag">(replace all)</span>' if replace_all else ''
            return f'''<div class="tool-file">{fp}{replace_note}</div>
                <div class="diff-block"><pre>{"<br>".join(diff_html)}</pre></div>'''
        else:
            return f'<div class="tool-file">{fp}</div><div class="tool-note">No visible changes</div>'

    elif name == 'Write':
        fp = html_mod.escape(inp.get('file_path', ''))
        content = inp.get('content', '')
        if len(content) > 3000:
            content = content[:3000] + f'\n... ({len(content) - 3000} more characters)'
        escaped = _esc(content)
        return f'''<div class="tool-file">{fp}</div>
            <div class="code-block"><pre>{escaped}</pre></div>'''

    elif name == 'Bash':
        cmd = _esc(inp.get('command', ''))
        desc = _esc(inp.get('description', ''))
        desc_html = f'<div class="tool-desc">{desc}</div>' if desc else ''
        return f'''{desc_html}<div class="code-block"><pre><code class="language-bash">{cmd}</code></pre></div>'''

    elif name == 'Read':
        fp = html_mod.escape(inp.get('file_path', ''))
        offset = inp.get('offset', '')
        limit = inp.get('limit', '')
        range_str = ''
        if offset or limit:
            if isinstance(offset, int) and isinstance(limit, int):
                range_str = f' (lines {offset}–{offset + limit})'
            elif limit:
                range_str = f' (lines 0–{limit})'
            elif offset:
                range_str = f' (lines {offset}–…)'
        return f'<div class="tool-file">{fp}{range_str}</div>'

    elif name == 'Grep':
        pattern = html_mod.escape(inp.get('pattern', ''))
        path = html_mod.escape(inp.get('path', '.'))
        glob_p = html_mod.escape(inp.get('glob', ''))
        return f'<div class="tool-file">Pattern: <code>{pattern}</code> in {path}{" glob: " + glob_p if glob_p else ""}</div>'

    elif name == 'Glob':
        pattern = html_mod.escape(inp.get('pattern', ''))
        path = html_mod.escape(inp.get('path', '.'))
        return f'<div class="tool-file">Pattern: <code>{pattern}</code> in {path}</div>'

    elif name == 'Agent':
        desc = _esc(inp.get('description', ''))
        prompt = inp.get('prompt', '')
        if len(prompt) > 1000:
            prompt = prompt[:1000] + '...'
        escaped_prompt = _esc(prompt)
        return f'''<div class="tool-desc">{desc}</div>
            <div class="code-block"><pre>{escaped_prompt}</pre></div>'''

    else:
        # Generic: show as JSON
        try:
            formatted = json.dumps(inp, indent=2)
            if len(formatted) > 3000:
                formatted = formatted[:3000] + '\n...'
            return f'<div class="code-block"><pre>{_esc(formatted)}</pre></div>'
        except Exception:
            return f'<div class="code-block"><pre>{_esc(str(inp))}</pre></div>'


# ============================================================
# FLASK ROUTES
# ============================================================



def is_editable_path(p):
    """Every text file the explorer can render, it can also edit.

    The suffix is lowercased first so CLAUDE.MD is as editable as claude.md.
    Extensionless files ('' is in TEXT_EXTENSIONS) count too.
    """
    return p.suffix.lower() in TEXT_EXTENSIONS or p.suffix.lower() == '.md'


def atomic_write(path, content):
    """Write through a temp file in the same directory, then os.replace.

    A crash or a full disk mid-write leaves the original intact instead of a
    truncated file. os.replace only needs the DIRECTORY to be writable, so a
    read-only file would otherwise be silently overwritten — check first.
    """
    if path.exists() and not os.access(str(path), os.W_OK):
        raise PermissionError(13, 'Permission denied', str(path))
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix='.' + path.name + '.', suffix='.tmp')
    try:
        # bytes are written as given (the inline HTML editor: exact line endings and encoding)
        with os.fdopen(fd, 'wb' if isinstance(content, bytes) else 'w') as f:
            f.write(content)
        if path.exists():
            shutil.copystat(str(path), tmp)   # keep the original's mode/times
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@app.route('/save', methods=['POST'])
def save_file():
    try:
        visitor = get_visitor()
        data = request.get_json()
        file_path = Path(data['path']).resolve()

        if not is_editable_path(file_path):
            return jsonify(ok=False, error='This file is not editable'), 403
        if not file_path.is_relative_to(BASE_DIR.resolve()):
            return jsonify(ok=False, error='File is outside the served directory'), 403
        if not is_path_allowed(str(file_path), visitor["ring"]):
            return jsonify(ok=False, error='Access denied'), 403

        # Conflict detection: if the caller tells us the mtime it started from,
        # refuse to clobber a file that changed on disk since (e.g. an agent edit).
        expected_mtime = data.get('expected_mtime')
        if expected_mtime is not None and file_path.exists():
            actual_mtime = file_path.stat().st_mtime
            if abs(actual_mtime - float(expected_mtime)) > 0.001:
                return jsonify(ok=False, conflict=True,
                               error='File changed on disk since you started editing',
                               current_mtime=actual_mtime), 409

        atomic_write(file_path, data['content'])
        return jsonify(ok=True, mtime=file_path.stat().st_mtime)
    except PermissionError:
        return jsonify(ok=False, error="Couldn't save — this file is read-only."), 403
    except OSError as e:
        # Keep it to the reason. The path is already on screen; a traceback isn't help.
        return jsonify(ok=False, error="Couldn't save — " + (e.strerror or 'write failed') + '.'), 500
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


@app.route('/api/trust-battery')
def api_trust_battery():
    """Return current trust battery state as JSON."""
    result = {}
    for name in _trust_battery_people():
        try:
            result[name] = json.loads((TRUST_BATTERY_DIR / f'{name}.json').read_text())
        except Exception:
            result[name] = {'person': name, 'current_charge': 20.0, 'history': []}
    return jsonify(result)


# --- Search: one index over everything under home ---
# The old index stopped at 20,000 entries, which the walk used up inside ~/Projects, so
# nothing in ~/work, ~/notes or ~/diary could be found, and it said "No matches" without
# saying it was partial. Now: a background thread walks all of home every few minutes,
# a request never waits on the walk, and the API says when the index is still building.
_SEARCH_SKIP_DIRS = SKIP_DIRS | {'Library', '.Trash', 'venv', '.venv', 'site-packages', 'worktrees', 'storage',
                                 '.next', 'dist', 'build', 'target', 'Pods', 'DerivedData', '.cache', 'cache',
                                 'coverage', 'snapshots', 'frames'}
_SEARCH_MAX_ENTRIES = 900000        # a ceiling, not a working limit: ~570k entries today
_SEARCH_DIR_FILE_CAP = 1500         # frame dumps and generated artefacts: index the folder, not its files
_SEARCH_REFRESH_SECS = 300
_SEARCH_GREP_ROOTS = ('work', 'notes', 'briefs', 'tasks')      # text the nightly index does not cover
_SEARCH_GREP_FILES = 6000           # the newest text files there get a live scan
_SEARCH = {'dirs': [], 'names': [], 'dir_idx': None, 'mtimes': None, 'is_dir': b'', 'blob': '', 'offsets': None,
           'built_at': 0.0, 'took': 0.0, 'truncated': False, 'ready': False, 'text_files': []}
_SEARCH_NORM_RE = re.compile(r'[\s\-_.]+')


def _search_norm(s):
    """Lowercase, with spaces, dashes, underscores and dots all read as one space, so
    "trust battery" finds trust-battery and "review notes md" finds review-notes.md."""
    return _SEARCH_NORM_RE.sub(' ', s.lower()).strip()


def _search_protected_dirs():
    # macOS privacy-protected folders block opendir() for a process with no grant.
    return {str(BASE_DIR / n) for n in ('Desktop', 'Documents', 'Downloads', 'Pictures', 'Movies', 'Music', 'Public', 'Applications')}


def _build_search_index():
    import array
    t0 = time.time()
    protected = _search_protected_dirs()
    dirs, names = [], []
    dir_idx, mtimes = array.array('I'), array.array('d')
    is_dir = bytearray()
    norm_parts, offsets = [], array.array('I')
    pos = 0
    truncated = False
    for root, subdirs, files in os.walk(str(BASE_DIR)):
        subdirs[:] = sorted(d for d in subdirs if d not in _SEARCH_SKIP_DIRS and (not d.startswith('.') or d == '.claude')
                            and os.path.join(root, d) not in protected)
        if root.count('/') - str(BASE_DIR).count('/') >= 9:
            subdirs[:] = []
        di = len(dirs); dirs.append(root)
        entries = [(d, True) for d in subdirs]
        visible = [f for f in files if not f.startswith('.')]
        if len(visible) <= _SEARCH_DIR_FILE_CAP:
            entries += [(f, False) for f in visible]
        for name, isd in entries:
            try:
                mt = os.lstat(os.path.join(root, name)).st_mtime
            except OSError:
                mt = 0.0
            n = _search_norm(name)
            names.append(name); dir_idx.append(di); mtimes.append(mt); is_dir.append(1 if isd else 0)
            offsets.append(pos); norm_parts.append(n); pos += len(n) + 1
        if len(names) >= _SEARCH_MAX_ENTRIES:
            truncated = True
            break
    blob = '\n'.join(norm_parts) + '\n'
    grep_roots = tuple(str(BASE_DIR / r) + '/' for r in _SEARCH_GREP_ROOTS)
    recent_text = sorted(((mtimes[i], os.path.join(dirs[dir_idx[i]], names[i])) for i in range(len(names))
                          if not is_dir[i] and names[i].lower().endswith(('.md', '.txt', '.html'))
                          and (dirs[dir_idx[i]] + '/').startswith(grep_roots)), reverse=True)[:_SEARCH_GREP_FILES]
    _SEARCH['text_files'] = [pth for _m, pth in recent_text]
    _SEARCH.update(dirs=dirs, names=names, dir_idx=dir_idx, mtimes=mtimes, is_dir=bytes(is_dir), blob=blob,
                   offsets=offsets, built_at=time.time(), took=time.time() - t0, truncated=truncated, ready=True)
    if truncated:
        print(f'[search] index hit the {_SEARCH_MAX_ENTRIES} ceiling; results are partial', file=sys.stderr)


def _search_index_loop():
    while True:
        try:
            _build_search_index()
        except Exception as ex:
            print(f'[search] index build failed: {ex}', file=sys.stderr)
        time.sleep(_SEARCH_REFRESH_SECS)


threading.Thread(target=_search_index_loop, name='search-index', daemon=True).start()


def _search_files(q_norm, limit=30):
    """Rank: 0 name starts with the query, 1 name contains it as typed, 2 name has every
    word, 3 the words are spread over the path. Newest first inside a rank."""
    import bisect
    S = _SEARCH
    blob, offsets = S['blob'], S['offsets']
    tokens = q_norm.split()
    if not tokens or offsets is None:
        return []
    seen, scored = set(), []
    home_len = len(str(BASE_DIR))
    for probe in sorted(set(tokens), key=len, reverse=True):
        start = 0
        while len(seen) < 80000:
            hit = blob.find(probe, start)
            if hit < 0:
                break
            i = bisect.bisect_right(offsets, hit) - 1
            start = (offsets[i + 1] if i + 1 < len(offsets) else len(blob))
            if i in seen:
                continue
            seen.add(i)
            end = (offsets[i + 1] - 1) if i + 1 < len(offsets) else len(blob) - 1
            n = blob[offsets[i]:end]
            d = S['dirs'][S['dir_idx'][i]]
            if n.startswith(q_norm):
                rank = 0
            elif q_norm in n:
                rank = 1
            elif all(t in n for t in tokens):
                rank = 2
            elif len(tokens) > 1 and all(t in (_search_norm(d[home_len:]) + ' ' + n) for t in tokens):
                rank = 3
            else:
                continue
            # Inside a rank: things near the top of home before copies buried in tool folders, then newest.
            rel = d[home_len:]
            buried = 2 if ('/.claude' in rel or rel.count('/') >= 4) else (0 if rel.count('/') <= 1 else 1)
            scored.append((rank, buried, -S['mtimes'][i], i))
        if len(tokens) == 1:
            break
    scored.sort()
    out = []
    for _r, _b, _m, i in scored[:limit]:
        d = S['dirs'][S['dir_idx'][i]]
        out.append({'kind': 'file', 'name': S['names'][i], 'path': os.path.join(d, S['names'][i]),
                    'is_dir': bool(S['is_dir'][i]), 'mtime': S['mtimes'][i]})
    return out


_SEARCH_CONV_LABELS = {'dm': 'DM', 'channel': 'channel', 'scheduled': 'scheduled', 'terminal': 'terminal', 'call': 'call'}


def _search_conversations(q_norm, limit=6):
    tokens = q_norm.split()
    if not tokens:
        return []
    out = []
    try:
        sessions = list_conversation_sessions()
    except Exception:
        return []
    for s in sessions:
        prev = s.get('preview') or ''
        if all(t in _search_norm(prev) for t in tokens):
            out.append({'kind': 'conversation', 'id': s['id'], 'title': _subst_slack_ids(prev)[:140], 'source': s.get('source') or '',
                        'mtime': s.get('mtime') or 0})
    out.sort(key=lambda r: -r['mtime'])
    return out[:limit]


@app.route('/api/search')
def api_search():
    q = _search_norm(request.args.get('q') or '')
    if not q:
        return jsonify({'files': [], 'conversations': [], 'ready': _SEARCH['ready'], 'partial': _SEARCH['truncated']})
    ring = get_visitor()["ring"]
    # Ring enforcement: the index is built with full visibility, so drop any path
    # the visitor may not see. Session logs are supervisors-only.
    files = [f for f in _search_files(q, limit=30 if ring <= 1 else 200) if is_path_allowed(f['path'], ring)][:30]
    return jsonify({'files': files, 'conversations': _search_conversations(q) if ring <= 1 else [],
                    'ready': _SEARCH['ready'], 'partial': _SEARCH['truncated'], 'indexed': len(_SEARCH['names'])})


# The FTS index built by this repo's search/ tool (the `database:` path in its
# config.yaml). Optional: without it, "search inside files" is the live grep only.
_SEARCH_DB = os.environ.get("FILE_EXPLORER_SEARCH_DB", "")


def _search_inside(q_raw, limit=30):
    """Words inside files. Two sources: the nightly search index, when one is configured
    (diary, discoveries, bookmarks, memory, project markdown, conversations), and a live grep over the folders it
    does not cover. Returns (files, conversations, notes)."""
    files, convs, notes, seen = [], [], [], set()
    tokens = [t for t in re.findall(r"[\w']+", q_raw.lower()) if t]
    if not tokens:
        return files, convs, notes
    try:
        if not _SEARCH_DB:
            raise LookupError
        import sqlite3
        con = sqlite3.connect(f'file:{_SEARCH_DB}?mode=ro', uri=True, timeout=1.5)
        match = ' '.join('"' + t.replace('"', '') + '"' for t in tokens)
        rows = con.execute(
            "SELECT d.file_path, d.source, snippet(documents_fts, 1, '', '', ' … ', 14) "
            "FROM documents_fts JOIN documents d ON d.id = documents_fts.rowid "
            "WHERE documents_fts MATCH ? ORDER BY rank LIMIT 200", (match,)).fetchall()
        con.close()
        for fp, source, snip in rows:
            if fp in seen:
                continue
            seen.add(fp)
            snip = ' '.join((snip or '').split())[:220]
            if source == 'conversations':
                if len(convs) < 8:
                    sid = Path(fp).stem
                    convs.append({'kind': 'conversation', 'id': sid, 'title': '', 'snippet': snip, 'mtime': 0})
            elif len(files) < limit and os.path.exists(fp):
                files.append({'kind': 'file', 'name': os.path.basename(fp), 'path': fp, 'is_dir': False, 'snippet': snip})
    except LookupError:
        pass
    except Exception as ex:
        notes.append(f'The nightly text index could not be read ({type(ex).__name__}).')
    out, deadline = '', time.time() + 3.5
    targets = list(_SEARCH.get('text_files') or [])
    if not _SEARCH['ready']:
        notes.append('Still indexing this Mac; work, notes, briefs and tasks were not scanned yet.')
    for k in range(0, len(targets), 1500):
        left = deadline - time.time()
        if left <= 0.2:
            notes.append('The live scan of work, notes, briefs and tasks ran out of time; older files there were not read.')
            break
        cmd = ['/usr/bin/grep', '-IiH', '-F', '-m', '1', '-e', q_raw.strip(), '--'] + targets[k:k + 1500]
        try:
            out += subprocess.run(cmd, capture_output=True, text=True, errors='replace', timeout=left).stdout
        except subprocess.TimeoutExpired:
            notes.append('The live scan of work, notes, briefs and tasks ran out of time; older files there were not read.')
            break
    grep_hits = []
    for line in out.split('\n'):
        fp, sep, text = line.partition(':')
        if not sep or fp in seen or not fp.startswith('/'):
            continue
        seen.add(fp)
        try:
            mt = os.path.getmtime(fp)
        except OSError:
            continue
        grep_hits.append((mt, {'kind': 'file', 'name': os.path.basename(fp), 'path': fp, 'is_dir': False,
                               'snippet': ' '.join(text.split())[:220]}))
    grep_hits.sort(key=lambda x: -x[0])
    files = [h for _m, h in grep_hits[:limit // 2]] + files
    by_id = {s['id']: s for s in list_conversation_sessions()} if convs else {}
    for c in convs:
        s = by_id.get(c['id'])
        if s:
            c['title'] = _subst_slack_ids(s.get('preview') or '')[:140]; c['source'] = s.get('source') or ''; c['mtime'] = s.get('mtime') or 0
    convs = [c for c in convs if c['title']]
    return files[:limit], convs, notes


@app.route('/api/search/inside')
def api_search_inside():
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({'files': [], 'conversations': [], 'notes': []})
    files, convs, notes = _search_inside(q)
    ring = get_visitor()["ring"]
    files = [f for f in files if is_path_allowed(f['path'], ring)]
    if ring > 1:
        convs = []
    return jsonify({'files': files, 'conversations': convs, 'notes': notes})


def _comments_file_for(path_str):
    """(sidecar Path, error string) for a requested file. Error is None when allowed."""
    p = Path(path_str).resolve()
    try:
        p.relative_to(BASE_DIR.resolve())
    except ValueError:
        return None, 'outside the browsable directory'
    if not is_path_allowed(str(p), get_visitor()["ring"]):
        return None, 'not allowed'
    return Path(str(p) + '.comments.json'), None


@app.route('/comments', methods=['GET'])
def get_comments():
    comments_file, err = _comments_file_for(request.args.get('path', ''))
    if err:
        return jsonify([]), 403
    if comments_file.exists():
        try:
            return jsonify(json.loads(comments_file.read_text()))
        except Exception:
            return jsonify([])
    return jsonify([])


# Waitress runs 8 threads: two saves at once used to read the same sidecar and
# the second write dropped the first comment. One lock for all sidecars is plenty.
_COMMENTS_LOCK = threading.Lock()


@app.route('/comments', methods=['POST'])
def save_comment():
    with _COMMENTS_LOCK:
        return _save_comment_locked()


def _save_comment_locked():
    try:
        data = request.get_json() or {}
        comments_file, err = _comments_file_for(data.get('path', ''))
        if err:
            return jsonify(ok=False, error=err), 403
        comments = json.loads(comments_file.read_text()) if comments_file.exists() else []

        action = data.get('action', 'add')

        if action == 'add':
            comment = {
                'id': str(uuid.uuid4())[:8],
                'anchor_text': data.get('anchor_text', ''),
                'paragraph_prefix': data.get('paragraph_prefix', ''),
                'comment': data['comment'],
                'timestamp': datetime.now().isoformat(),
                'resolved': False,
            }
            # Optional fields, stored only when the client sends them:
            #   selector/snippet/tag -> HTML element comments (Figma-style overlay)
            #   author               -> markdown rail comments
            # Neither client sends the other's fields, so each flow's sidecar shape
            # is unchanged.
            for extra in ('selector', 'snippet', 'tag', 'author'):
                if data.get(extra):
                    comment[extra] = data[extra]
            # Markdown rail only (2026-11-19): the text either side of the
            # selection and which instance it was, so a repeated phrase anchors
            # to the one that was picked. occurrence can be 0, hence `is not None`.
            for extra in ('context_before', 'context_after', 'occurrence'):
                if data.get(extra) is not None and data.get(extra) != '':
                    comment[extra] = data[extra]
            comments.append(comment)
        elif action == 'resolve':
            for c in comments:
                if c['id'] == data['id']:
                    c['resolved'] = True
                    break
        elif action == 'unresolve':
            for c in comments:
                if c['id'] == data['id']:
                    c['resolved'] = False
                    break
        elif action == 'delete':
            comments = [c for c in comments if c['id'] != data['id']]
        # Replies, markdown rail only. They live inside the
        # comment as `replies`, a key the HTML overlay never reads or writes.
        elif action == 'reply':
            text = (data.get('comment') or '').strip()
            target = next((c for c in comments if c['id'] == data.get('id')), None)
            if not text:
                return jsonify(ok=False, error='Empty reply'), 400
            if target is None:
                return jsonify(ok=False, error='That comment no longer exists'), 404
            reply = {'id': str(uuid.uuid4())[:8], 'comment': text,
                     'timestamp': datetime.now().isoformat()}
            if data.get('author'):
                reply['author'] = data['author']
            target.setdefault('replies', []).append(reply)
        elif action == 'delete_reply':
            for c in comments:
                if c['id'] == data.get('id') and c.get('replies'):
                    c['replies'] = [r for r in c['replies'] if r.get('id') != data.get('reply_id')]
                    if not c['replies']:
                        del c['replies']
                    break

        if comments:
            # write-then-rename, so a crash mid-write can't leave half a sidecar
            tmp = comments_file.with_name(comments_file.name + '.tmp')
            tmp.write_text(json.dumps(comments, indent=2))
            os.replace(tmp, comments_file)
        elif comments_file.exists():
            comments_file.unlink()  # clean up empty comment files

        return jsonify(ok=True, comments=comments)
    except Exception as e:
        return jsonify(ok=False, error=str(e)), 500


def _job_display_name(label):
    name = _shortname(label)
    # Oneshots carry their fire date in the name: keep it, don't title-case it.
    m = re.match(r'^(\d{4}-\d{2}-\d{2})-(.*)$', name)
    if m:
        return m.group(2).replace('-', ' ').title() + ' · ' + m.group(1)
    return name.replace('-', ' ').title()


# The Orrery dial + Observer's Ledger — client-side renderer.
# Fed by window.ORRERY_DATA (built per-request by orrery_payload). Everything —
# past/future split, ring assignment, label collision — is computed from the
# clock at render time, and the whole sky re-renders every 30s so the now-hand
# and countdowns stay true without a reload.
ORRERY_JS = r"""<script>
(function(){
  const DATA = window.ORRERY_DATA;
  const jobs = DATA.jobs;
  const CX=480, CY=480, DAY=86400000;
  const svg = document.getElementById('orrery');
  const NS='http://www.w3.org/2000/svg';
  let selectedLabel = null;
  let svcPos = {};

  /* ---------- category filter (by com.<cat>.<name> prefix) ---------- */
  function catOf(label){ const m=(label||'').match(/^com\.([^.]+)\./); return m?m[1]:'other'; }
  function isHeldState(h){ return h==='disabled'||h==='retired'||h==='off'; }
  const CAT_KEY = 'orrHiddenCats';
  let hiddenCats = new Set();
  try { (JSON.parse(localStorage.getItem(CAT_KEY))||[]).forEach(c=>hiddenCats.add(c)); } catch(e){}
  function catVisible(j){ return !hiddenCats.has(catOf(j.label)); }
  function renderCats(){
    const host = document.getElementById('orr-cats');
    if(!host) return;
    const cats = Array.from(new Set(jobs.map(j=>catOf(j.label)))).sort();
    if(cats.length<2){ host.innerHTML=''; return; }  /* nothing to filter */
    host.innerHTML = cats.map(c=>
      '<span class="orr-cat'+(hiddenCats.has(c)?' off':'')+'" data-cat="'+esc(c)+'">'+esc(c)+'</span>').join('');
    host.querySelectorAll('.orr-cat').forEach(chip=>chip.addEventListener('click',()=>{
      const c=chip.dataset.cat;
      if(hiddenCats.has(c)) hiddenCats.delete(c); else hiddenCats.add(c);
      try { localStorage.setItem(CAT_KEY, JSON.stringify(Array.from(hiddenCats))); } catch(e){}
      renderCats(); renderDial(); renderLedger();
    }));
  }

  function P(iso){ return iso ? new Date(iso) : null; }
  function frac(d){ return (d.getHours()+d.getMinutes()/60+d.getSeconds()/3600)/24; }
  /* clockwise dial: 00h top, 06h right, 12h bottom, 18h left */
  function pt(f,r){ const a=f*2*Math.PI; return [CX + r*Math.sin(a), CY - r*Math.cos(a)]; }
  function arcPath(f1,f2,r){ const p1=pt(f1,r),p2=pt(f2,r);
    return 'M '+p1[0]+' '+p1[1]+' A '+r+' '+r+' 0 0 '+(f2>f1?1:0)+' '+p2[0]+' '+p2[1]; }
  function pad(n){ return String(n).padStart(2,'0'); }
  function fmtHM(d){ return pad(d.getHours())+':'+pad(d.getMinutes()); }
  function fmtDate(d){ return d.toLocaleDateString('en-GB',{day:'numeric',month:'long',year:'numeric'}); }
  function fmtDayHM(d){ return d.toLocaleDateString('en-GB',{day:'numeric',month:'short'})+' '+fmtHM(d); }
  function rel(ms){ const m=Math.max(0,Math.round(ms/60000));
    if(m<60) return m+'m'; const h=Math.floor(m/60);
    if(h<48){ const mm=m%60; return h+'h'+(mm?' '+mm+'m':''); }
    return Math.round(h/24)+'d'; }
  function esc(s){ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
  function gcd(a,b){ return b?gcd(b,a%b):a; }
  function fmtTok(n){ n=Number(n)||0;
    if(n>=1e7) return Math.round(n/1e6)+'M';
    if(n>=1e6) return (n/1e6).toFixed(1)+'M';
    if(n>=1e3) return Math.round(n/1e3)+'k';
    return String(n); }
  function fmtDur(s){ if(s==null) return ''; s=Math.round(s);
    if(s<90) return s+'s'; var m=Math.round(s/60);
    if(m<90) return m+'m'; return Math.floor(m/60)+'h '+(m%60)+'m'; }
  function statsLine(r){ var b=[];
    if(r.tokens_out) b.push(fmtTok(r.tokens_out)+' out');
    if(r.tokens_in) b.push(fmtTok(r.tokens_in)+' in');
    if(r.model) b.push(esc(r.model));
    var d=fmtDur(r.duration_secs); if(d) b.push(d);
    return b.join(' · '); }
  function steerControls(j){
    if(j.retired) return '<div class="steer-note">retired — folder is under ~/tasks/_archive, move it back to re-enable</div>';
    if(j.label===DATA.self_label) return '<div class="steer-note">this is the page you\'re reading — restart from a terminal</div>';
    var btns=[];
    if(j.kind==='service' && j.is_loaded) btns.push(['restart','restart','Restart '+j.name+' now?']);
    if(j.is_loaded) btns.push(['hold','Pause','Pause '+j.name+'? It will not fire until resumed.']);
    else if(j.disabled) btns.push(['resume','load','Load '+j.name+'? This links its plist into LaunchAgents and registers it with launchd — it will run on its schedule.']);
    else btns.push(['resume','resume','Resume '+j.name+'?']);
    return '<div class="steer-row">'+btns.map(function(b){
      return '<button type="button" class="steer-btn" data-label="'+esc(j.label)+'" data-action="'+b[0]+'" data-confirm="'+esc(b[2])+'">'+b[1]+'</button>';
    }).join('')+'<span class="steer-status"></span></div>';
  }

  const services = jobs.filter(j=>j.kind==='service');
  const orbiters = jobs.filter(j=>j.kind!=='service');
  const jobEls = {};

  /* ---------- shape the sky from the clock ---------- */
  function shape(now){
    const windowStart = new Date(now - DAY);
    for(const j of orbiters){
      j._past = (j.runs||[])
        .map(r=>Object.assign({}, r, {_t:P(r.time)}))
        .filter(r=>r._t>=windowStart && r._t<=now)
        .sort((a,b)=>a._t-b._t);
      j._signalOnly = false;
      if(!j._past.length && j.last_activity && j.health==='ok'){
        const t = P(j.last_activity);
        if(t>=windowStart && t<=now){
          j._past=[{time:j.last_activity,_t:t,tokens_out:null,outcome:null,_signal:true}];
          j._signalOnly=true;
        }
      }
      j._future = null;
      if(j.next_run){ j._future = P(j.next_run); }
      else if(j.cadence_secs && j._past.length && j.health==='ok'){
        const t = new Date(j._past[j._past.length-1]._t.getTime() + j.cadence_secs*1000);
        if(t>now) j._future=t;
      }
      const anchor = j._past.length ? j._past[j._past.length-1]._t
                    : (j._future || P(j.last_activity) || now);
      j._anchorF = frac(anchor);
    }
    orbiters.sort((a,b)=>a._anchorF-b._anchorF);
    /* stride the ring order (coprime with the count) so bodies at similar
       hours land on well-separated radii; robust to any job count */
    const n = orbiters.length;
    let stride = 1;
    if(n>4){ stride=7; while(stride<n && gcd(stride,n)!==1) stride++; if(stride>=n) stride=1; }
    const R0=196, R1=442, step = n>1 ? (R1-R0)/(n-1) : 0;
    orbiters.forEach((j,i)=>{ const k=(i*stride)%Math.max(n,1); j._r=R0+k*step; j._ringIdx=k; });
  }

  function el(name, attrs, parent, text){
    const e=document.createElementNS(NS,name);
    for(const k in attrs){ if(attrs[k]!=null) e.setAttribute(k,attrs[k]); }
    if(text!=null) e.textContent=text;
    (parent||svg).appendChild(e); return e;
  }

  /* greedy label de-collision: slide along own orbit until clear of neighbours */
  let placedLabels=[];
  function tangentLabel(g, f, r, lines, side){
    side = side||1;
    const p=pt(f,r), x=p[0], y=p[1];
    const a=f*2*Math.PI;
    /* tangent of the flipped pt(): d/da = (cos a, sin a) */
    let rot=Math.atan2(Math.sin(a), Math.cos(a))*180/Math.PI;
    let anchor= side>0?'start':'end';
    if(rot>90||rot<-90){ rot+=180; anchor=(anchor==='start'?'end':'start'); }
    const t=el('text',{x:x,y:y,'text-anchor':anchor,'dominant-baseline':'middle','class':'joblab',
      transform:'rotate('+rot.toFixed(1)+' '+x+' '+y+')'},g);
    lines.forEach((ln,i)=>{ el('tspan',{'class':ln.cls||null},t,(i?' ':'')+ln.tx); });
  }
  function placeLabel(g, f, r, lines, side){
    const textLen=lines.map(l=>l.tx).join('  ').length;
    const wpx=textLen*8+12;  /* ~0.6em per glyph at 13px mono, plus halo padding */
    const df=wpx/(2*Math.PI*r);
    let fA=f;
    for(let iter=0; iter<80; iter++){
      const start= side>0 ? fA : fA-df, end= side>0 ? fA+df : fA;
      let hit=false;
      for(const L of placedLabels){
        /* straight-chord text overhangs its ring (sagitta) and silent labels sit at r+15,
           so treat anything within 30px radially as a same-band neighbour */
        if(Math.abs(L.r-r)>=38) continue;
        if(start < L.end+0.008 && end > L.start-0.008){ hit=true; break; }
      }
      if(!hit) break;
      fA += side*0.005;
    }
    placedLabels.push({r:r, start: side>0?fA:fA-df, end: side>0?fA+df:fA});
    tangentLabel(g, fA, r, lines, side);
  }

  function silentNote(j){
    const m=(j.health_note||'').match(/(?:no (?:recorded )?activity(?: for)?|silent) ([\dhm ]+(?:days?|hours?)?)/);
    return 'silent'+(m?' '+m[1].trim().replace(' days','d').replace(' day','d').replace(' hours','h').replace(' hour','h'):'');
  }

  function starPath(x,y,s){
    return 'M '+x+' '+(y-s)+' Q '+(x+s*0.18)+' '+(y-s*0.18)+' '+(x+s)+' '+y+
           ' Q '+(x+s*0.18)+' '+(y+s*0.18)+' '+x+' '+(y+s)+
           ' Q '+(x-s*0.18)+' '+(y+s*0.18)+' '+(x-s)+' '+y+
           ' Q '+(x-s*0.18)+' '+(y-s*0.18)+' '+x+' '+(y-s)+' Z';
  }

  /* ---------- full dial render ---------- */
  function renderDial(){
    const now = new Date();
    shape(now);
    placedLabels=[];
    while(svg.firstChild) svg.removeChild(svg.firstChild);

    const defs=el('defs',{});
    const g2=el('radialGradient',{id:'gNight',cx:'50%',cy:'0%',r:'85%'},defs);
    el('stop',{offset:'0%','stop-color':'rgba(13,10,14,.85)'},g2);
    el('stop',{offset:'100%','stop-color':'rgba(13,10,14,0)'},g2);

    /* night hemisphere: 18:00 through midnight to 06:00 = upper half */
    el('path',{d:'M '+(CX-458)+' '+CY+' A 458 458 0 0 1 '+(CX+458)+' '+CY+' Z', fill:'url(#gNight)'});

    /* seeded starfield (stable between renders) */
    const sky=el('g',{'class':'skyfield'});
    let seed=20260318;
    function rnd(){ seed=(seed*1664525+1013904223)>>>0; return seed/4294967296; }
    for(let i=0;i<170;i++){
      const a=rnd()*2*Math.PI, r=90+rnd()*370;
      const x=CX+Math.cos(a)*r, y=CY+Math.sin(a)*r;
      const s=el('circle',{cx:x,cy:y,r:(rnd()*0.9+0.3).toFixed(2),fill:'#E7E5E4',opacity:(0.05+rnd()*0.2).toFixed(2)},sky);
      if(rnd()>0.87){ s.classList.add('star-pulse'); s.style.animationDelay=(rnd()*4)+'s'; }
    }

    /* bezel + hour ticks */
    el('circle',{cx:CX,cy:CY,r:462,fill:'none',stroke:'#D4A574','stroke-width':.9,opacity:.5});
    el('circle',{cx:CX,cy:CY,r:456,fill:'none',stroke:'#D4A574','stroke-width':.4,opacity:.28});
    el('circle',{cx:CX,cy:CY,r:184,fill:'none',stroke:'#D4A574','stroke-width':.4,opacity:.22});
    for(let h=0; h<24; h++){
      for(let q=0;q<4;q++){
        const f=(h+q*0.25)/24;
        const major = q===0 && h%3===0, hour = q===0;
        const rIn = major?444:(hour?449:453);
        const p1=pt(f,rIn), p2=pt(f,456);
        el('line',{x1:p1[0],y1:p1[1],x2:p2[0],y2:p2[1],stroke:'#D4A574',
          'stroke-width':major?1.1:(hour?.7:.4),opacity:major?.75:(hour?.4:.18)});
      }
      if(h%3===0){
        const lp=pt(h/24,428);
        el('text',{x:lp[0],y:lp[1],'text-anchor':'middle','dominant-baseline':'middle',
          'class':'hourlab'+(h%6===0?' major':'')}, null, pad(h));
      }
    }
    const card=[[0,'MIDNIGHT'],[0.25,'DAWN'],[0.5,'NOON'],[0.75,'DUSK']];
    for(const c of card){
      const p=pt(c[0],477);
      const t=el('text',{x:p[0],y:p[1],'text-anchor':'middle','dominant-baseline':'middle','class':'cardinal'},null,c[1]);
      const rot = c[0]===0.25? 90 : (c[0]===0.75? -90 : 0);  /* DAWN now on the right edge, DUSK on the left */
      t.setAttribute('transform','rotate('+rot+' '+p[0]+' '+p[1]+')');
    }

    /* services: fixed stars (dead-star treatment when down / not loaded) */
    const svcG=el('g',{'class':'services'});
    svcPos={};
    services.forEach((s,i)=>{
      if(!catVisible(s)) return;
      const a=(i/Math.max(services.length,1))*2*Math.PI - Math.PI/2 + 0.35;
      const r=152;
      const x=CX+Math.cos(a)*r, y=CY+Math.sin(a)*r;
      svcPos[s.label]=[x,y];
      const g=el('g',{'class':'svc'},svcG);
      g.style.cursor='pointer';
      const dead = s.health!=='live';
      const st=el('path',{d:starPath(x,y,6.5),'class':'star'+(dead?' dead':' star-pulse')},g);
      if(!dead) st.style.animationDelay=(i*0.83)+'s';
      el('circle',{cx:x,cy:y,r:11,fill:'none',stroke:dead?'#DE7452':'#D4A574','stroke-width':.4,opacity:.3},g);
      const below = y>CY;
      const svcNote = dead ? (s.health==='down'?'dark':'not loaded') : (s.health_note||'live');
      const t=el('text',{x:x,y:y+(below?22:-24),'text-anchor':'middle','class':'svclab'},g);
      el('tspan',{x:x,dy:0},t,s.name);
      el('tspan',{x:x,dy:10,'class':'up'+(dead?' dead':'')},t,
        (s.last_activity ? fmtHM(P(s.last_activity))+' — ' : '') + svcNote);
      el('circle',{cx:x,cy:y,r:16,'class':'hit'},g);
      g.addEventListener('click',()=>select(s.label));
    });

    /* center medallion */
    const anomCount = jobs.filter(j=>j.health==='silent'||j.health==='down').length;
    const heldCount = jobs.filter(j=>isHeldState(j.health)).length;
    el('circle',{cx:CX,cy:CY,r:64,fill:'rgba(18,14,15,.74)',stroke:'#D4A574','stroke-width':.8});
    el('circle',{cx:CX,cy:CY,r:58,fill:'none',stroke:'#D4A574','stroke-width':.35,opacity:.4});
    const dateStr = now.toLocaleDateString('en-GB',{day:'numeric',month:'long',year:'numeric'}).toUpperCase();
    el('text',{x:CX,y:CY-26,'text-anchor':'middle','class':'medal-date'},null,dateStr);
    el('text',{x:CX,y:CY+6,'text-anchor':'middle','class':'medal-time'},null,fmtHM(now));
    el('text',{x:CX,y:CY+26,'text-anchor':'middle','class':'medal-sub'},null,
      orbiters.length+' JOBS · '+services.length+' SERVICES');
    if(anomCount||heldCount){
      const bits=[];
      if(anomCount) bits.push(anomCount+' STOPPED');
      if(heldCount) bits.push(heldCount+' SWITCHED OFF');
      el('text',{x:CX,y:CY+40,'text-anchor':'middle','class':'medal-alert'},null,bits.join(' · '));
    } else {
      el('text',{x:CX,y:CY+40,'text-anchor':'middle','class':'medal-alert calm'},null,'ALL RUNNING');
    }

    /* orbits & bodies */
    const jobsG=el('g',{'class':'jobsg'});
    for(const j of orbiters){
      if(!catVisible(j)) continue;
      const isAnom = j.health==='silent';
      const isHeld = isHeldState(j.health);
      const g=el('g',{'class':'job'+(isAnom?' silent':'')+(isHeld?' held':'')},jobsG);
      g.dataset.label=j.label;
      jobEls[j.label]=g;
      const r=j._r;
      el('circle',{cx:CX,cy:CY,r:r,'class': isAnom?'orbit-silent':'orbit'},g);

      const bodies=[];
      for(const run of j._past){
        const f=frac(run._t);
        const tail=0.7/24;
        el('path',{d:arcPath(f-tail, f-0.008, r),'class':'tail2'},g);
        el('path',{d:arcPath(f-tail*0.45, f-0.006, r),'class':'tail1'},g);
        const p=pt(f,r);
        if(isAnom){
          el('circle',{cx:p[0],cy:p[1],r:4.4,'class':'body-silent'},g);
          el('circle',{cx:p[0],cy:p[1],r:1.4,fill:'#DE7452'},g);
        } else {
          el('circle',{cx:p[0],cy:p[1],r: run._signal?3.2:4.6,'class':'body-past',opacity: run._signal?.75:1},g);
        }
        el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
        bodies.push({f:f,d:run._t,kind:'past'});
      }

      function silentBody(f, atLastKnown){
        const e1=pt(f,r), e2=pt(f,r+15);
        el('line',{x1:e1[0],y1:e1[1],x2:e2[0],y2:e2[1],'class':'silentleader'},g);
        if(!atLastKnown) el('circle',{cx:e1[0],cy:e1[1],r:2,fill:'none',stroke:'#DE7452','stroke-width':.6,opacity:.5},g);
        el('circle',{cx:e2[0],cy:e2[1],r:4.6,'class':'body-silent'},g);
        el('line',{x1:e2[0]-2.4,y1:e2[1]-2.4,x2:e2[0]+2.4,y2:e2[1]+2.4,stroke:'#DE7452','stroke-width':1.1},g);
        el('line',{x1:e2[0]-2.4,y1:e2[1]+2.4,x2:e2[0]+2.4,y2:e2[1]-2.4,stroke:'#DE7452','stroke-width':1.1},g);
        el('circle',{cx:e2[0],cy:e2[1],r:13,'class':'hit'},g);
        bodies.push({f:f,kind:'silent',off:15});
      }

      if(j._future){
        const f=frac(j._future);
        const hoursAway=(j._future-now)/3600000;
        const dup = bodies.some(b=>Math.abs(b.f-f)<0.006 || Math.abs(b.f-f)>0.994);
        if(!dup){
          const p=pt(f,r);
          if(isHeld){
            el('circle',{cx:p[0],cy:p[1],r:4.4,'class':'body-held'},g);
            el('line',{x1:p[0]-3,y1:p[1],x2:p[0]+3,y2:p[1],stroke:'#98938B','stroke-width':1.2},g);
            el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
            bodies.push({f:f,kind:'held'});
          } else if(isAnom){
            silentBody(f,false);
          } else if(hoursAway<=24.5){
            el('circle',{cx:p[0],cy:p[1],r:4.2,'class':'body-future'},g);
            el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
            bodies.push({f:f,kind:'future'});
          } else {
            el('circle',{cx:p[0],cy:p[1],r:4,'class':'body-ghost'},g);
            el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
            bodies.push({f:f,kind:'ghost',tag:'+'+Math.round(hoursAway/24)+'d'});
          }
        }
      }
      if(!bodies.length){
        /* nothing plotted yet: hang the body on its last known hour */
        const f=j._anchorF;
        if(isAnom){ silentBody(f,true); }
        else if(j.health==='watching'){
          /* event-triggered watcher: steady dim body — silence is its work */
          const p=pt(f,r);
          el('circle',{cx:p[0],cy:p[1],r:4,'class':'body-past',opacity:.45},g);
          el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
          bodies.push({f:f,kind:'watching'});
        }
        else {
          const p=pt(f,r);
          el('circle',{cx:p[0],cy:p[1],r:4,'class': isHeld?'body-held':'body-ghost'},g);
          if(isHeld) el('line',{x1:p[0]-3,y1:p[1],x2:p[0]+3,y2:p[1],stroke:'#98938B','stroke-width':1.2},g);
          el('circle',{cx:p[0],cy:p[1],r:13,'class':'hit'},g);
          bodies.push({f:f,kind: isHeld?'held':'ghost'});
        }
      }

      const principal = bodies.filter(b=>b.kind==='past'&&!j._signalOnly).pop() || bodies[bodies.length-1];
      el('path',{d:arcPath(principal.f-2.2/24, principal.f+2.2/24, r+(principal.off||0)),
        'class': isAnom?'orbit-silent':'orbit-near', opacity: isAnom? .3 : null},g);

      const side = (j._ringIdx % 2 === 0) ? 1 : -1;
      const labF = principal.f + side*(15/(2*Math.PI*r));
      let note=null;
      if(isAnom) note=silentNote(j);
      else if(j.health==='disabled') note='disabled';
      else if(j.health==='off') note='paused';
      else if(j.health==='done') note='fired';
      else if(j.health==='watching') note='watching';
      else if(principal.kind==='ghost' && principal.tag) note=principal.tag;
      /* one hover label at a time, so no de-collision slide — sit it by the body.
         Text mirrors the old tooltip exactly: name — time — note. No native title. */
      const tipTime = (principal.kind==='past' && principal.d) ? fmtHM(principal.d)
                    : (j._future ? fmtHM(j._future)
                    : (j.last_activity ? fmtHM(P(j.last_activity)) : null));
      const lbl=[j.name];
      if(tipTime) lbl.push(tipTime);
      if(note) lbl.push(note);
      tangentLabel(g, labF, r+(principal.off||0), [{tx: lbl.join(' — ')}], side);

      g.addEventListener('click',()=>select(j.label));
      j._principal = principal;
    }

    /* now hand */
    const fNow=frac(now);
    const h1=pt(fNow,74), h2=pt(fNow,452);
    el('line',{x1:h1[0],y1:h1[1],x2:h2[0],y2:h2[1],'class':'handglow'});
    el('line',{x1:h1[0],y1:h1[1],x2:h2[0],y2:h2[1],'class':'handline'});
    el('circle',{cx:h1[0],cy:h1[1],r:3,fill:'#D4A574'});
    el('path',{d:'M '+h2[0]+' '+h2[1]+' L '+(h2[0]-4)+' '+(h2[1]+9)+' L '+(h2[0]+4)+' '+(h2[1]+9)+' Z',
      fill:'#D4A574', transform:'rotate('+(180-fNow*360)+' '+h2[0]+' '+h2[1]+')'});
    const lp=pt(fNow+0.012,300);
    const nl=el('text',{x:lp[0],y:lp[1],'class':'nowlab','text-anchor':'middle'},null,'NOW');
    /* radial, kept readable at every hour */
    let nrot=(fNow*360-90)%360; if(nrot>90) nrot-=180; if(nrot<-90) nrot+=180;
    nl.setAttribute('transform','rotate('+nrot.toFixed(1)+' '+lp[0]+' '+lp[1]+')');

    /* reticle (repositioned by applySelection) */
    const ret=el('g',{'class':'reticle',visibility:'hidden',id:'orr-reticle'});
    el('circle',{'class':'r1',r:11},ret);
    const retSpin=el('g',{'class':'spin'},ret);
    el('circle',{'class':'r2',r:17},retSpin);
    for(let k=0;k<4;k++){
      const a=k*Math.PI/2;
      el('line',{x1:Math.cos(a)*11,y1:Math.sin(a)*11,x2:Math.cos(a)*15,y2:Math.sin(a)*15},retSpin);
    }
  }

  /* ---------- observer's ledger ---------- */
  function anomalyList(){
    const vis = jobs.filter(catVisible);
    const downs = vis.filter(j=>j.health==='down');
    const sil = vis.filter(j=>j.health==='silent')
      .sort((a,b)=>(P(a.last_activity)||0)-(P(b.last_activity)||0));
    const offs = vis.filter(j=>j.health==='off');
    const park = vis.filter(j=>j.health==='disabled');
    return {downs:downs, sil:sil, offs:offs, park:park};
  }

  function renderLedger(){
    const now=new Date();
    document.getElementById('orr-date').textContent = fmtDate(now);
    const A=anomalyList();
    let html='';
    if(A.downs.length||A.sil.length){
      html+='<div class="orr-secttl"><span class="em">Needs attention</span></div>';
      A.downs.forEach((j,i)=>{
        html+='<a class="orr-anom'+(i===0?' first':'')+'" data-sel="'+esc(j.label)+'">'+
          '<span class="dot"></span><span class="nm">'+esc(j.name)+'</span>'+
          '<span class="note">down: should be running</span></a>';
      });
      A.sil.forEach((j,i)=>{
        const first = !A.downs.length && i===0;
        const note=(j.health_note||'').replace('no activity for','no run for').replace('no recorded activity','has never run').replace(' — expected','; should run').replace(' — ','; ');
        html+='<a class="orr-anom'+(first?' first':'')+'" data-sel="'+esc(j.label)+'">'+
          '<span class="dot"></span><span class="nm">'+esc(j.name)+'</span>'+
          '<span class="note">'+esc(note)+'</span></a>';
      });
    } else {
      html+='<div class="orr-secttl">Needs attention</div>'+
        '<div class="orr-calm">Nothing. Every job is running on schedule.</div>';
    }
    /* switched-off and paused jobs are not problems: one line here, the full list under List */
    const quietN=A.offs.length+A.park.length;
    if(quietN) html+='<div class="orr-calm" style="margin-top:10px">'+quietN+' switched off or paused. They are listed under List.</div>';
    document.getElementById('orr-anomalies').innerHTML=html;

    const evts=orbiters.filter(j=>j._future && j.health==='ok' && catVisible(j))
      .map(j=>({j:j,t:j._future})).sort((a,b)=>a.t-b.t).slice(0,5);
    let up='<div class="orr-secttl">Next up</div>';
    for(const e of evts){
      up+='<a class="orr-next" data-sel="'+esc(e.j.label)+'">'+
        '<span class="tm">'+fmtHM(e.t)+'</span><span class="nm">'+esc(e.j.name)+'</span>'+
        '<span class="rel" data-until="'+e.t.toISOString()+'">in '+rel(e.t-now)+'</span></a>';
    }
    const ranRecently = jobs.some(j=>
      ((j.runs||[]).some(r=>now-P(r.time)<48*3600e3)) ||
      (j.kind!=='service' && j.last_activity && now-P(j.last_activity)<48*3600e3));
    if(!ranRecently){
      up+='<div class="orr-quiet">Nothing has run in the last two days.</div>';
    }
    document.getElementById('orr-upnext').innerHTML=up;

    document.querySelectorAll('[data-sel]').forEach(n=>
      n.addEventListener('click',()=>select(n.dataset.sel)));
  }

  /* ---------- focal card ---------- */
  function fmtOutcome(s){
    if(!s) return '';
    let t=esc(s);
    t=t.replace(/\*\*([\s\S]+?)\*\*/g,'<strong>$1</strong>');
    t=t.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s.,;:)]|$)/g,'$1<em>$2</em>');
    t=t.replace(/`([^`]+)`/g,'<code>$1</code>');
    t=t.replace(/\[([^\]]+)\]\([^)]+\)/g,'$1');
    const paras=t.split(/\n\n+/).filter(p=>p.trim()).map(p=>{
      if(p.split('\n').every(l=>l.trim().startsWith('|')||l.trim()==='')) return '<div class="obs-table">'+p+'</div>';
      return '<p>'+p.replace(/\n/g,'<br>')+'</p>';
    });
    let out=paras.join('');
    if(out && !/[.!?)…]\s*<\/p>$/.test(out)) out=out.replace(/<\/p>$/,'…</p>');
    return out;
  }

  function healthWord(j){
    return {ok:'running on schedule', live:'running',
      watching:'watching — silence is normal',
      silent:'STOPPED: expected, did not run',
      down:'DOWN: should be running',
      off:'paused — not registered with launchd',
      disabled:'disabled — not linked into LaunchAgents',
      retired:'retired — in the archive',
      done:'fired — awaiting sweep'}[j.health]||j.health;
  }

  function applySelection(){
    if(!selectedLabel) return;
    const j=jobs.find(x=>x.label===selectedLabel);
    if(!j) return;
    svg.classList.add('focused');
    Object.values(jobEls).forEach(n=>n.classList.remove('sel'));
    const ret=document.getElementById('orr-reticle');
    let rx,ry;
    if(j.kind==='service'){
      const p=svcPos[j.label]||[CX,CY]; rx=p[0]; ry=p[1];
    } else {
      const g=jobEls[j.label];
      if(g) g.classList.add('sel');
      const pr=j._principal||{f:j._anchorF};
      const p=pt(pr.f, j._r+(pr.off||0)); rx=p[0]; ry=p[1];
    }
    ret.setAttribute('visibility','visible');
    ret.setAttribute('transform','translate('+rx+' '+ry+')');
    svg.appendChild(ret);
  }

  function select(label, animate){
    const j=jobs.find(x=>x.label===label);
    if(!j) return;
    selectedLabel=label;
    if(animate===undefined) animate=true;
    applySelection();

    const fin=document.getElementById('orr-focalin');
    const now=new Date();
    const hcls = (j.health==='ok'||j.health==='live'||j.health==='watching')?'ok':
                 (j.health==='silent'||j.health==='down')?'em':'';
    let html='<div class="f-eyebrow">'+esc(j.label)+'</div>'+
      '<div class="f-name">'+esc(j.name)+'</div>';
    if(j.description) html+='<div class="f-desc">'+esc(j.description)+'</div>';
    html+='<a class="f-dossier-link" href="/tasks/'+encodeURIComponent(j.label)+'">details →</a>';
    html+=steerControls(j);
    html+='<div class="f-meta">'+
      '<span class="k">Schedule</span><span class="v brass">'+esc(j.schedule)+'</span>'+
      '<span class="k">State</span><span class="v '+hcls+'">'+esc(healthWord(j))+'</span>';
    if(j.next_run){
      const t=P(j.next_run);
      html+='<span class="k">Next</span><span class="v">'+fmtDayHM(t)+
        ' &nbsp;·&nbsp; <span data-until="'+t.toISOString()+'">in '+rel(t-now)+'</span></span>';
    }
    if(j.last_activity) html+='<span class="k">Last ran</span><span class="v">'+fmtDayHM(P(j.last_activity))+'</span>';
    html+='</div>';

    const withText=(j.runs||[]).filter(r=>r.outcome);
    if(withText.length){
      html+='<div class="obs-ttl">Run history</div>';
      for(const r of withText.slice().sort((a,b)=>P(b.time)-P(a.time))){
        const err=/spend limit/i.test(r.outcome);
        var st=statsLine(r);
        html+='<div class="obs"><div class="obs-hd"><span>'+fmtDayHM(P(r.time))+'</span>'+
          (st?'<span class="tok">'+st+'</span>':'')+
          '<a class="transcript" href="/conversations/'+esc(r.session_id)+'">transcript →</a></div>'+
          '<div class="obs-tx'+(err?' err':'')+'">'+fmtOutcome(r.outcome)+'</div></div>';
      }
      const silentRuns=(j.runs||[]).filter(r=>!r.outcome);
      if(silentRuns.length){
        html+='<div class="obs-quiet">'+silentRuns.length+' earlier run'+(silentRuns.length>1?'s':'')+
          ' on record — '+silentRuns.slice(0,4).map(r=>
            '<a href="/conversations/'+esc(r.session_id)+'">'+fmtDayHM(P(r.time))+'</a>').join(', ')+
          (silentRuns.length>4?', …':'')+'. The full feed lives in the dossier.</div>';
      }
    } else if((j.runs||[]).length){
      html+='<div class="obs-ttl">Run history</div>'+
        '<div class="obs-quiet">'+j.runs.length+' run'+(j.runs.length>1?'s':'')+' on record: '+
        j.runs.slice(0,6).map(r=>'<a href="/conversations/'+esc(r.session_id)+'">'+
          fmtDayHM(P(r.time))+'</a>').join(' · ')+
        '. Prose is kept for the freshest passages; the dossier has the rest.</div>';
    } else {
      let q;
      if(j.kind==='service'){
        if(j.health==='live') q='Running: '+esc(j.health_note)+'. A service has no schedule; it stays up all the time.';
        else if(j.health==='down') q='Down. '+esc(j.health_note)+'. This service should be running.';
        else q='Not loaded. This service has been switched off.';
        if(j.last_activity) q+=' Last ran '+fmtDayHM(P(j.last_activity))+'.';
      }
      else if(j.health==='watching') q='An event-triggered watcher — it speaks only when something is wrong, so silence is the healthy state. Last ran '+(j.last_activity?fmtDayHM(P(j.last_activity)):'never')+': that was the last time something was worth saying.';
      else if(j.health==='silent') q='Nothing to read. This job was expected to run ('+esc(j.schedule.toLowerCase())+') and has not run since '+(j.last_activity?fmtDayHM(P(j.last_activity)):'the record began')+' — '+esc(j.health_note)+'.';
      else if(j.health==='disabled') q='Switched off by hand: '+esc(j.health_note)+'. Its folder is in ~/tasks but nothing links it into LaunchAgents; it keeps its schedule ('+esc(j.schedule.toLowerCase())+') but will not run until loaded.';
      else if(j.health==='off') q='Paused. The plist is linked but launchd is not holding it — it will not run on its own.';
      else if(j.health==='done') q='A oneshot that has fired — '+esc(j.health_note)+'. It stays on disk until swept.';
      else q='Runs quietly and leaves no prose behind — last ran '+(j.last_activity?fmtDayHM(P(j.last_activity)):'never')+(j.next_run?', next run '+fmtDayHM(P(j.next_run)):'')+'.';
      html+='<div class="f-quiet">'+q+'</div>';
    }
    fin.innerHTML=html;
    if(animate){ fin.classList.remove('focusing'); void fin.offsetWidth; fin.classList.add('focusing'); }
    fin.scrollTop=0;
    /* Keep history.state: passing null here wiped Turbo's restoration
       identifier for this entry, and a back button landing on it then changed
       the URL without rendering anything. */
    if(history.replaceState) history.replaceState(history.state,'','#'+encodeURIComponent(label));
  }

  function updateCountdowns(){
    const now=new Date();
    document.querySelectorAll('[data-until]').forEach(e=>{
      e.textContent='in '+rel(new Date(e.getAttribute('data-until'))-now);
    });
  }

  /* ---------- boot + live tick ---------- */
  renderCats();
  renderDial();
  renderLedger();
  let want = location.hash && decodeURIComponent(location.hash.slice(1));
  if(!want || !jobs.some(j=>j.label===want)){
    /* default: the freshest run that left prose behind; else the first anomaly; else first job */
    let best=null;
    for(const j of jobs) for(const r of (j.runs||[]))
      if(r.outcome && (!best || P(r.time)>best.t)) best={t:P(r.time), label:j.label};
    const A=anomalyList();
    want = best ? best.label : ((A.downs[0]||A.sil[0]||jobs[0])||{}).label;
  }
  if(want) select(want, true);
  LJ.on(window, 'tasks:day',()=>{ renderCats(); renderDial(); renderLedger(); });
  LJ.on(window, 'hashchange',()=>{
    const l=decodeURIComponent(location.hash.slice(1));
    if(jobs.some(j=>j.label===l)) select(l);
  });
  LJ.every(30000, ()=>{
    renderDial();
    renderLedger();
    applySelection();
    updateCountdowns();
  });
})();
</script>"""


@app.route('/tasks')
def serve_tasks():
    return _orrery_page()


def _tasks_list_html(payload):
    """The default Tasks view: what has stopped, then what runs next,
    in plain words. Everything else sits in closed groups. The dial is the other tab."""
    jobs = payload['jobs']
    now = datetime.now()
    esc = lambda s: html_mod.escape(str(s))

    def when(iso):
        if not iso:
            return 'never'
        d = datetime.fromisoformat(iso)
        if d.date() == now.date():
            return d.strftime('%H:%M')
        if d.date() == (now + timedelta(days=1)).date():
            return 'tomorrow ' + d.strftime('%H:%M')
        return d.strftime('%-d %b, %H:%M')

    def link(j):
        return f'<a class="tl-name" href="/tasks/{urllib.parse.quote(j["label"])}">{esc(j["name"])}</a>'

    def plain(note):
        note = note.replace('no recorded activity — expected', 'has never run · should run')
        note = note.replace('no activity for', 'no run for').replace(' — expected ', ' · should run ')
        return note.replace(' — ', ': ')

    services = [j for j in jobs if j['kind'] == 'service']
    scheduled = [j for j in jobs if j['kind'] != 'service']
    stopped = [j for j in jobs if j['kind'] != 'oneshot' and j['health'] in ('silent', 'down')]
    leftover = [j for j in jobs if j['kind'] == 'oneshot' and j['health'] in ('silent', 'done')]
    off = [j for j in jobs if j['health'] in ('disabled', 'off')]
    fine = [j for j in scheduled if j['health'] in ('ok', 'watching')]
    horizon = (now + timedelta(hours=36)).isoformat()
    upcoming = sorted((j for j in scheduled if j['next_run'] and j['next_run'] <= horizon
                       and j['health'] in ('ok', 'watching') and j['kind'] != 'oneshot'),
                      key=lambda j: j['next_run'])[:6]
    today = now.date().isoformat()
    ran_today = sorted((j for j in scheduled if (j['last_activity'] or '')[:10] == today),
                       key=lambda j: j['last_activity'], reverse=True)

    out = []
    if stopped:
        n = len(stopped)
        verdict = f'<b class="bad">{n} job{"" if n == 1 else "s"} {"has" if n == 1 else "have"} stopped.</b>'
    elif not jobs:
        verdict = '<b>No scheduled tasks here.</b>'
    else:
        verdict = '<b class="good">Every scheduled job is running.</b>'
    up = sum(1 for j in services if j['health'] == 'live')
    bits = [f'{len(fine)} running fine', f'{len(off)} switched off', f'{up} of {len(services)} services up' if up != len(services) else f'{len(services)} services up']
    out.append(f'<p class="tl-verdict">{verdict} <span>{" &middot; ".join(bits)}</span></p>' if jobs else f'<p class="tl-verdict">{verdict}</p>')

    if stopped:
        rows = ''
        for j in stopped:
            note = plain(j['health_note'])
            if j['last_activity']:
                note += ' · last ran ' + when(j['last_activity'])
            rows += f'<div class="tl-row"><span class="tl-dot bad"></span><span>{link(j)}<span class="tl-note">{esc(note)}</span></span></div>'
        out.append(f'<h2 class="tl-h">Needs attention</h2><div class="tl-list">{rows}</div>')

    if leftover:
        rows = ''
        for j in leftover:
            if j['health'] == 'done':
                note = 'one-time job, ' + j['health_note'].replace(' — awaiting sweep', '') + '. It can be removed.'
            elif j['last_activity'] and j['next_run_human']:
                note = f'one-time job, ran {when(j["last_activity"])}. It is still loaded, so it would fire again in {j["next_run_human"]}.'
            else:
                note = 'one-time job: ' + plain(j['health_note'])
            rows += f'<div class="tl-row"><span class="tl-dot"></span><span>{link(j)}<span class="tl-note">{esc(note)}</span></span></div>'
        out.append(f'<h2 class="tl-h">Left over</h2><div class="tl-list">{rows}</div>')

    if upcoming:
        rows = ''.join(f'<div class="tl-row next"><span class="tl-time">{when(j["next_run"])}</span>{link(j)}'
                       f'<span class="tl-in">{"due now" if j["next_run_human"] == "0m" else "in " + esc(j["next_run_human"])}</span></div>' for j in upcoming)
        out.append(f'<h2 class="tl-h">Next up</h2><div class="tl-list">{rows}</div>')

    def group(title, items, row):
        if not items:
            return ''
        return (f'<details class="tl-group"><summary>{title} <span>({len(items)})</span></summary>'
                f'<div class="tl-list">{"".join(row(j) for j in items)}</div></details>')

    def ran_row(j):
        said = ''
        if j['runs'] and j['runs'][0].get('outcome'):
            said = ' '.join(j['runs'][0]['outcome'].split())[:150]
        return (f'<div class="tl-row next"><span class="tl-time">{when(j["last_activity"])}</span>'
                f'<span>{link(j)}<span class="tl-note">{esc(said)}</span></span><span></span></div>')

    def all_row(j):
        nxt = ('next ' + when(j['next_run'])) if j['next_run'] and j['health'] not in ('disabled', 'off') else plain(j['health_note'])
        return (f'<div class="tl-row cols"><span>{link(j)}</span><span class="tl-note">{esc(j["schedule"])}</span>'
                f'<span class="tl-note">{esc(nxt)}</span><span class="tl-note">last ran {when(j["last_activity"])}</span></div>')

    def off_row(j):
        return (f'<div class="tl-row cols"><span>{link(j)}</span><span class="tl-note">{esc(j["schedule"])}</span>'
                f'<span class="tl-note">switched off</span><span class="tl-note">last ran {when(j["last_activity"])}</span></div>')

    def svc_row(j):
        return (f'<div class="tl-row"><span class="tl-dot {"good" if j["health"] == "live" else "bad"}"></span>'
                f'<span>{link(j)}<span class="tl-note">{esc(plain(j["health_note"]))}</span></span></div>')

    by_name = lambda items: sorted(items, key=lambda j: j['name'].lower())
    out.append('<div class="tl-groups">'
               + group('Ran today', ran_today, ran_row)
               + group('All scheduled jobs', by_name([j for j in scheduled if j not in off]), all_row)
               + group('Switched off', by_name(off), off_row)
               + group('Services', by_name(services), svc_row)
               + '</div>')
    return ''.join(out)


def _orrery_page():
    """Tasks: a plain list by default, the 24-hour dial as "Day view"."""
    payload = orrery_payload()
    data_json = json.dumps(payload).replace('</', '<\\/')
    title = 'Scheduled tasks'
    content = (
        '<div class="tasks-page">'
        f'<div class="tasks-head"><h1>{title}</h1>'
        '<div class="tasks-tabs" role="tablist"><button type="button" data-view="list" class="on">List</button>'
        '<button type="button" data-view="day">Day view</button></div></div>'
        f'<div class="tasks-list" id="tasks-list">{_tasks_list_html(payload)}</div>'
        '<div class="tasks-day" id="tasks-day" hidden>'
        '<div class="orrery-stage">'
        '<div class="orrery-dialwrap">'
        '<svg id="orrery" viewBox="0 0 960 960" aria-label="24-hour dial of scheduled jobs"></svg>'
        '</div>'
        '<aside class="orrery-panel">'
        '<header><div class="eyebrow">Day view</div><h2 id="orr-date"></h2></header>'
        '<div class="orr-cats" id="orr-cats"></div>'
        '<section class="orr-anomalies" id="orr-anomalies"></section>'
        '<section class="orr-upnext" id="orr-upnext"></section>'
        '<section class="orr-focal"><div class="orr-focalin" id="orr-focalin"></div></section>'
        '</aside>'
        '</div></div></div>'
        + f'<script>window.ORRERY_DATA = {data_json};</script>'
        + ORRERY_JS + _STEER_JS
        + '''<script>
(function () {
  var list = document.getElementById('tasks-list'), day = document.getElementById('tasks-day');
  var tabs = document.querySelectorAll('.tasks-tabs button');
  function show(view) {
    var isDay = view === 'day';
    list.hidden = isDay; day.hidden = !isDay;
    tabs.forEach(function (b) { b.classList.toggle('on', b.dataset.view === view); });
    if (isDay) window.dispatchEvent(new Event('tasks:day'));
  }
  tabs.forEach(function (b) { b.addEventListener('click', function () {
    show(b.dataset.view);
    try { history.replaceState(null, '', b.dataset.view === 'day' ? '#day' : location.pathname); } catch (e) {}
  }); });
  if (location.hash === '#day') show('day');
})();
</script>'''
    )
    return _render_page('Scheduled Tasks', content)


# ---------------- Steering: prompt / schedule / state ----------------
# Easy-tier controls on the dossier + focal card. Every mutation validates,
# applies, then reports the TRUE resulting state. No backup copies:
# the rewrite is the whole feature. Editing is only offered for
# tasks living in a folder under ~/tasks.


def _link_path(job):
    """The path launchd is bootstrapped from: the LaunchAgents symlink for a
    convention task, the real plist for anything else."""
    if job.get('task_dir'):
        return str(LAUNCH_AGENTS_DIR / f"{job['label']}.plist")
    return job['plist_path']


def _shortname(label):
    """The label without its prefix: a configured task prefix, else any `com.<x>.`."""
    for prefix in sorted(TASK_PREFIXES, key=len, reverse=True):
        if label.startswith(prefix):
            return label[len(prefix):]
    return re.sub(r'^com\.[\w-]+\.', '', label)


def _find_job(label):
    return next((j for j in get_launchd_jobs() if j['label'] == label), None)


def _prompt_edit_info(job):
    """(text, sha) when this job's prompt.md is editable, else None.
    Gate: a prompt.md inside a live folder under ~/tasks."""
    path = job.get('prompt_path')
    if not path or job.get('retired'):
        return None
    try:
        text = Path(path).read_text()
    except Exception:
        return None
    return (text, hashlib.sha256(text.encode()).hexdigest())


def save_task_prompt_file(job, text, expect_sha):
    """Rewrite prompt.md whole (route-independent, directly testable).
    Returns (ok, payload) where payload is the fresh edit state or an error."""
    info = _prompt_edit_info(job)
    if not info:
        return False, {'error': 'not editable here — only prompt.md inside a live ~/tasks folder'}
    current, sha = info
    if sha != expect_sha:
        return False, {'error': 'prompt.md changed since you opened this — reload.'}
    if not text.strip():
        return False, {'error': 'an empty prompt would fire claude with nothing to do'}
    if not text.endswith('\n'):
        text += '\n'
    notes = []
    lost = set(re.findall(r'\{\{(\w+)\}\}', current)) - set(re.findall(r'\{\{(\w+)\}\}', text))
    if lost:
        notes.append('dropped placeholder(s) run.sh still fills: '
                     + ', '.join(sorted('{{' + t + '}}' for t in lost)))

    # prompt.md may be a symlink to a hand-edited file; write the target,
    # never replace the link. No backup copy: just the rewrite.
    path = Path(job['prompt_path'])
    real = path.resolve()
    fd, tmp = tempfile.mkstemp(dir=str(real.parent), prefix='.prompt-edit-')
    try:
        with os.fdopen(fd, 'w') as fh:
            fh.write(text)
        os.chmod(tmp, real.stat().st_mode)
        os.replace(tmp, real)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, {'error': 'failed to write prompt.md'}
    return True, {
        'prompt': text,
        'sha': hashlib.sha256(text.encode()).hexdigest(),
        'notes': notes,
    }


@app.route('/tasks/<path:label>/prompt', methods=['POST'])
def save_task_prompt(label):
    job = _find_job(label)
    if not job:
        return jsonify({'error': 'task not found'}), 404
    data = request.get_json(silent=True) or {}
    ok, payload = save_task_prompt_file(job, data.get('text', ''), data.get('sha', ''))
    if not ok:
        return jsonify(payload), 400
    payload['prompt_html'] = _highlight_prompt(payload['prompt'])
    return jsonify(payload)


def _highlight_prompt(prompt):
    escaped = html_mod.escape(prompt)
    return re.sub(_PROMPT_VAR_RE,
                  lambda m: f'<span class="bash-var">{m.group()}</span>', escaped)


def _schedule_struct(job):
    """Structured schedule for the dossier editor, straight from the plist.
    {'kind': 'calendar', 'times': [{'h':..|None,'m':..|None,'w':..|None}]}
    (None = launchd wildcard: every hour / every minute / every day) or
    {'kind': 'interval', 'seconds': N} or None when not editable. Only
    tasks in a live ~/tasks folder are editable; oneshots are not (their
    date is the label)."""
    if job.get('retired') or job['kind'] in ('service', 'oneshot') or not job.get('task_dir'):
        return None
    try:
        with open(job['plist_path'], 'rb') as f:
            plist = plistlib.load(f)
    except Exception:
        return None
    if job['kind'] == 'interval':
        if 'StartInterval' not in plist:
            return None
        return {'kind': 'interval', 'seconds': int(plist['StartInterval'])}
    if 'StartCalendarInterval' not in plist:
        return None
    times = []
    for i in _calendar_entries(plist):
        times.append({'h': int(i['Hour']) if 'Hour' in i else None,
                      'm': int(i['Minute']) if 'Minute' in i else None,
                      'w': int(i['Weekday']) if 'Weekday' in i else None})
    if not times:
        times = [{'h': None, 'm': None, 'w': None}]
    return {'kind': 'calendar', 'times': times}


def _launchctl_apply(label, plist_path, bootstrap=True):
    """bootout (tolerated) then optionally bootstrap; returns (loaded, pid, notes)."""
    uid = os.getuid()
    notes = []
    out = subprocess.run(['launchctl', 'bootout', f'gui/{uid}/{label}'],
                         capture_output=True, text=True)
    if out.returncode != 0 and 'No such process' not in (out.stderr or ''):
        msg = (out.stderr or out.stdout).strip()
        if msg:
            notes.append(f'bootout: {msg}')
    if bootstrap:
        out = subprocess.run(['launchctl', 'bootstrap', f'gui/{uid}', plist_path],
                             capture_output=True, text=True)
        if out.returncode != 0:
            notes.append(f'bootstrap: {(out.stderr or out.stdout).strip()}')
    state = _launchctl_state().get(label)
    loaded = state is not None
    pid = state[0] if state else None
    return loaded, pid, notes


@app.route('/tasks/<path:label>/schedule', methods=['POST'])
def save_task_schedule(label):
    job = _find_job(label)
    if not job:
        return jsonify({'error': 'task not found'}), 404
    if job.get('retired'):
        return jsonify({'error': 'retired — move the folder out of ~/tasks/_archive first'}), 400
    if job['kind'] == 'service':
        return jsonify({'error': 'services have no schedule to edit'}), 400
    if job['kind'] == 'oneshot':
        return jsonify({'error': 'a oneshot carries its date in its label — make a new one instead'}), 400
    plist_path = job['plist_path']
    if not job.get('task_dir'):
        return jsonify({'error': 'plist is not in a ~/tasks folder — not editable here'}), 400

    data = request.get_json(silent=True) or {}
    if data.get('kind') != job['kind']:
        return jsonify({'error': 'schedule kind mismatch — reload the page'}), 400

    try:
        with open(plist_path, 'rb') as f:
            plist = plistlib.load(f)
    except Exception:
        return jsonify({'error': 'could not read the plist'}), 400

    # Validate + build the ONE key we rewrite. Times are LOCAL — written
    # exactly as typed, zero timezone conversion (see CLAUDE.md warning).
    if job['kind'] == 'interval':
        try:
            secs = int(data.get('seconds'))
        except (TypeError, ValueError):
            return jsonify({'error': 'interval must be a number of seconds'}), 400
        if secs < 60:
            return jsonify({'error': 'interval must be at least 60 seconds'}), 400
        plist['StartInterval'] = secs
    else:
        times = data.get('times') or []
        if not times:
            return jsonify({'error': 'at least one time row is required'}), 400
        entries = []
        for t in times:
            # Blank hour = every hour, blank minute = every minute (launchd
            # wildcards), which is how the watchdogs and check-email run.
            entry = {}
            try:
                if t.get('h') not in (None, ''):
                    entry['Hour'] = int(t.get('h'))
                if t.get('m') not in (None, ''):
                    entry['Minute'] = int(t.get('m'))
            except (TypeError, ValueError):
                return jsonify({'error': 'hours and minutes must be numbers'}), 400
            h, m = entry.get('Hour', 0), entry.get('Minute', 0)
            if not (0 <= h <= 23 and 0 <= m <= 59):
                return jsonify({'error': f'invalid time {t.get("h")}:{t.get("m")} — hour 0-23, minute 0-59'}), 400
            w = t.get('w')
            if w is not None and w != '':
                try:
                    w = int(w)
                except (TypeError, ValueError):
                    return jsonify({'error': 'weekday must be 0 (Sun) to 6 (Sat)'}), 400
                if not (0 <= w <= 6):
                    return jsonify({'error': 'weekday must be 0 (Sun) to 6 (Sat)'}), 400
                entry['Weekday'] = w
            entries.append(entry)
        plist['StartCalendarInterval'] = entries[0] if len(entries) == 1 else entries

    # Atomic rewrite of task.plist (the real file; the LaunchAgents symlink
    # keeps pointing at it). No backup copy, same as the prompt.
    fd, tmp = tempfile.mkstemp(dir=str(Path(plist_path).parent), prefix='.plist-edit-')
    try:
        with os.fdopen(fd, 'wb') as fh:
            plistlib.dump(plist, fh, fmt=plistlib.FMT_XML)
        os.replace(tmp, plist_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return jsonify({'error': 'failed to write the plist'}), 500

    # Apply via launchd reload (only if it was loaded; a held job stays held).
    if job['is_loaded']:
        loaded, pid, notes = _launchctl_apply(label, _link_path(job), bootstrap=True)
    elif job.get('disabled'):
        loaded, pid, notes = False, None, ['task is disabled — schedule saved, not loaded']
    else:
        loaded, pid, notes = False, None, ['job was paused — schedule saved, not reloaded']
    return jsonify({
        'schedule': _parse_schedule(plist),
        'loaded': loaded,
        'pid': pid,
        'notes': notes,
    })


@app.route('/tasks/<path:label>/state', methods=['POST'])
def set_task_state(label):
    job = _find_job(label)
    if not job:
        return jsonify({'error': 'task not found'}), 404
    if job.get('retired'):
        return jsonify({'error': 'retired — folder is under ~/tasks/_archive; move it back to re-enable'}), 400
    if label == SELF_LABEL:
        return jsonify({'error': "this is the page you're reading — restart from a terminal"}), 400

    action = (request.get_json(silent=True) or {}).get('action')
    uid = os.getuid()
    notes = []
    link_path = _link_path(job)
    if action == 'hold':
        loaded, pid, notes = _launchctl_apply(label, link_path, bootstrap=False)
        if loaded:
            return jsonify({'error': 'launchd still reports the job loaded after bootout',
                            'notes': notes}), 500
    elif action == 'resume':
        if job.get('disabled'):
            # Loading a disabled task = the convention's "load" recipe:
            # syntax-check the wrapper, link the plist, bootstrap.
            script = job.get('script') or ''
            if script.endswith('.sh') and Path(script).exists():
                check = subprocess.run(['bash', '-n', script], capture_output=True, text=True)
                if check.returncode != 0:
                    return jsonify({'error': 'bash -n rejects run.sh — not loading a broken wrapper: '
                                             + (check.stderr or check.stdout).strip()}), 400
            if not os.path.lexists(link_path):
                try:
                    os.symlink(f'../../tasks/{label}/task.plist', link_path)
                except OSError as e:
                    return jsonify({'error': f'could not link the plist into LaunchAgents: {e}'}), 500
                notes.append('linked task.plist into LaunchAgents')
        loaded, pid, more = _launchctl_apply(label, link_path, bootstrap=True)
        notes += more
        if not loaded:
            return jsonify({'error': 'bootstrap did not stick — see notes', 'notes': notes}), 500
    elif action == 'restart':
        if job['kind'] != 'service':
            return jsonify({'error': 'only services restart; scheduled jobs run on their schedule'}), 400
        out = subprocess.run(['launchctl', 'kickstart', '-k', f'gui/{uid}/{label}'],
                             capture_output=True, text=True)
        if out.returncode != 0:
            return jsonify({'error': 'kickstart failed: ' + (out.stderr or out.stdout).strip()}), 500
        state = _launchctl_state().get(label)
        loaded = state is not None
        pid = state[0] if state else None
    else:
        return jsonify({'error': f'unknown action {action!r}'}), 400

    return jsonify({'loaded': loaded, 'pid': pid, 'notes': notes})


def _fmt_duration(secs):
    if secs is None:
        return ''
    secs = int(secs)
    if secs < 90:
        return f'{secs}s'
    m = secs // 60
    if m < 90:
        return f'{m}m'
    return f'{m // 60}h {m % 60}m'


def _stats_line(meta):
    """Compact per-run AI stats: '17.1k out · 1.6M in · opus-4-8 · 12m'.
    Shows what exists, omits gracefully what doesn't."""
    bits = []
    if meta.get('tokens_out'):
        bits.append(f"{_fmt_tokens(meta['tokens_out'])} out")
    if meta.get('tokens_in'):
        bits.append(f"{_fmt_tokens(meta['tokens_in'])} in")
    if meta.get('model'):
        bits.append(html_mod.escape(meta['model']))
    dur = _fmt_duration(meta.get('duration_secs'))
    if dur:
        bits.append(dur)
    return ' &middot; '.join(bits)


def _steer_controls_html(job):
    """Hold/resume/restart controls (or the honest reason there are none)."""
    label = job['label']
    if job.get('retired'):
        return ('<div class="steer-note">retired — folder is under ~/tasks/_archive, '
                'move it back to re-enable</div>')
    if label == SELF_LABEL:
        return ("<div class=\"steer-note\">this is the page you're reading — "
                'restart from a terminal</div>')
    name = html_mod.escape(_job_display_name(label))
    btns = []
    if job['kind'] == 'service' and job['is_loaded']:
        btns.append(('restart', 'restart', f'Restart {name} now?'))
    if job['is_loaded']:
        btns.append(('hold', 'Pause', f'Pause {name}? It will not fire until resumed.'))
    elif job.get('disabled'):
        btns.append(('resume', 'load', f'Load {name}? This links its plist into LaunchAgents '
                     'and registers it with launchd — it will run on its schedule.'))
    else:
        btns.append(('resume', 'resume', f'Resume {name}?'))
    html = ''.join(
        f'<button class="steer-btn" data-label="{html_mod.escape(label)}" '
        f'data-action="{a}" data-confirm="{html_mod.escape(c)}">{t}</button>'
        for a, t, c in btns)
    return f'<div class="steer-row">{html}<span class="steer-status"></span></div>'


_STEER_JS = """<script>
(function(){
  LJ.on(document, 'click', function(ev){
    var b = ev.target.closest('.steer-btn');
    if(!b) return;
    if(!confirm(b.dataset.confirm)) return;
    var row = b.closest('.steer-row');
    var status = row ? row.querySelector('.steer-status') : null;
    if(status) status.textContent = 'applying…';
    fetch('/tasks/' + encodeURIComponent(b.dataset.label) + '/state', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({action: b.dataset.action})
    }).then(function(r){ return r.json().then(function(j){ return {ok:r.ok, j:j}; }); })
      .then(function(res){
        if(res.ok){ LJ.reload(); }
        else if(status){ status.textContent = res.j.error || 'failed'; }
      })
      .catch(function(){ if(status) status.textContent = 'request failed'; });
  });
})();
</script>"""


_HEALTH_WORDS = {
    'ok': 'running on schedule',
    'live': 'running',
    'watching': 'watching',
    'silent': 'STOPPED: expected, did not run',
    'down': 'DOWN: should be running',
    'off': 'paused — not registered with launchd',
    'disabled': 'disabled — not linked into LaunchAgents',
    'retired': 'retired — in the archive',
    'done': 'fired — awaiting sweep',
}


def _observation_record_html(job, matched_runs):
    """14-day observation record in the Orrery's visual language: one body
    per day on a small orbit line. Filled = observed; hollow = expected and
    not observed (only for daily calendar jobs with a session match — a weekly
    or mechanical job's missing day is not a missed day); faint = no
    judgment."""
    today = datetime.now().date()
    run_dates = {r['time'].date() for r in matched_runs} if matched_runs else set()
    log_date = job['last_run'].date() if job.get('last_run') else None
    daily = (job.get('cadence_secs') or 86400) <= 86400 and job['kind'] == 'calendar'
    judged = bool(matched_runs) and daily

    w, h = 14 * 24 + 8, 36
    parts = [f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" xmlns="http://www.w3.org/2000/svg">']
    parts.append(f'<line x1="4" y1="14" x2="{w - 4}" y2="14" stroke="#3D3835" stroke-width="1"/>')
    for i in range(14):
        d = today - timedelta(days=13 - i)
        cx = 16 + i * 24
        title = d.strftime('%b %-d')
        observed = d in run_dates or (log_date and d == log_date)
        if observed:
            parts.append(f'<circle class="obsday" data-date="{d.isoformat()}" '
                         f'cx="{cx}" cy="14" r="4.5" fill="#D4A574" style="cursor:pointer">'
                         f'<title>{title} — observed (click to read the run)</title></circle>')
        elif judged and d < today:
            parts.append(f'<circle cx="{cx}" cy="14" r="4" fill="none" stroke="#96604F" '
                         f'stroke-width="1.1"><title>{title} — expected, not observed</title></circle>')
        else:
            parts.append(f'<circle cx="{cx}" cy="14" r="1.6" fill="#57504B">'
                         f'<title>{title}</title></circle>')
        if d == today:
            parts.append(f'<circle cx="{cx}" cy="14" r="7.5" fill="none" stroke="#D4A574" '
                         f'stroke-width="0.6" opacity="0.5"/>')
        if i == 0 or i == 13:
            parts.append(f'<text x="{cx}" y="31" text-anchor="middle" fill="#78716C" '
                         f'font-family="JetBrains Mono, monospace" font-size="8">{title}</text>')
    parts.append('</svg>')
    cap = ('&#9679; observed &nbsp; &#9675; missed' if judged else '&#9679; observed')
    return f'<div class="obsrecord">{"".join(parts)}<span class="cap">{cap}</span></div>'


_DOSSIER_EDIT_JS = r"""<script>
(function(){
  var D = window.DOSSIER || {};

  /* ---- orbit (schedule) editor ---- */
  var orbitBtn = document.getElementById('orbit-edit-btn');
  if(orbitBtn && D.schedule_struct){
    var meta = document.querySelector('.dossier-meta');
    var ed = document.createElement('div');
    ed.className = 'orbit-editor';
    ed.style.display = 'none';
    meta.parentNode.insertBefore(ed, meta.nextSibling);

    var DAYS = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
    function rowHtml(t){
      var opts = '<option value="">every day</option>';
      for(var i=0;i<7;i++) opts += '<option value="'+i+'"'+(t && t.w===i?' selected':'')+'>'+DAYS[i]+'</option>';
      /* blank hour = every hour, blank minute = every minute (launchd wildcards) */
      var hv = t ? (t.h==null ? '' : String(t.h).padStart(2,'0')) : '09';
      var mv = t ? (t.m==null ? '' : String(t.m).padStart(2,'0')) : '00';
      return '<div class="orbit-row">'
        + '<input class="orbit-h" type="number" min="0" max="23" placeholder="**" title="blank = every hour" value="'+hv+'">'
        + '<span class="orbit-colon">:</span>'
        + '<input class="orbit-m" type="number" min="0" max="59" placeholder="**" title="blank = every minute" value="'+mv+'">'
        + '<select class="orbit-w">'+opts+'</select>'
        + '<button type="button" class="steer-link orbit-del">remove</button>'
        + '</div>';
    }
    function build(){
      var s = D.schedule_struct, inner = '';
      if(s.kind === 'calendar'){
        inner = s.times.map(rowHtml).join('')
          + '<button type="button" class="steer-link" id="orbit-add">+ add time</button>';
      } else {
        var v = s.seconds, unit = 's';
        if(v % 3600 === 0){ v = v/3600; unit='h'; }
        else if(v % 60 === 0){ v = v/60; unit='m'; }
        inner = '<div class="orbit-row">every '
          + '<input class="orbit-iv" type="number" min="1" value="'+v+'">'
          + '<select class="orbit-unit">'
          + ['s','m','h'].map(function(u){ return '<option value="'+u+'"'+(u===unit?' selected':'')+'>'+u+'</option>'; }).join('')
          + '</select></div>';
      }
      ed.innerHTML = inner
        + '<div class="orbit-note">Times are local (IST); blank hour or minute = every. Applies immediately via launchd reload.</div>'
        + '<div class="orbit-actions"><button type="button" class="steer-btn" id="orbit-save">save schedule</button>'
        + '<button type="button" class="steer-link" id="orbit-cancel">cancel</button>'
        + '<span class="steer-status" id="orbit-status"></span></div>';
    }
    orbitBtn.addEventListener('click', function(){
      if(ed.style.display === 'none'){ build(); ed.style.display = 'block'; }
      else ed.style.display = 'none';
    });
    ed.addEventListener('click', function(ev){
      var t = ev.target;
      if(t.id === 'orbit-cancel'){ ed.style.display = 'none'; return; }
      if(t.id === 'orbit-add'){
        t.insertAdjacentHTML('beforebegin', rowHtml(null)); return;
      }
      if(t.classList.contains('orbit-del')){
        var rows = ed.querySelectorAll('.orbit-row');
        if(rows.length > 1) t.closest('.orbit-row').remove();
        return;
      }
      if(t.id === 'orbit-save'){
        var status = document.getElementById('orbit-status');
        var body;
        if(D.schedule_struct.kind === 'calendar'){
          var times = [];
          ed.querySelectorAll('.orbit-row').forEach(function(r){
            times.push({h: r.querySelector('.orbit-h').value,
                        m: r.querySelector('.orbit-m').value,
                        w: r.querySelector('.orbit-w').value || null});
          });
          body = {kind:'calendar', times: times};
        } else {
          var mult = {s:1, m:60, h:3600}[ed.querySelector('.orbit-unit').value];
          body = {kind:'interval', seconds: Number(ed.querySelector('.orbit-iv').value) * mult};
        }
        status.textContent = 'applying…';
        fetch('/tasks/' + encodeURIComponent(D.label) + '/schedule', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify(body)
        }).then(function(r){ return r.json().then(function(j){ return {ok:r.ok, j:j}; }); })
          .then(function(res){
            if(res.ok) LJ.reload();
            else status.textContent = res.j.error || 'failed';
          })
          .catch(function(){ status.textContent = 'request failed'; });
      }
    });
  }

  /* ---- prompt editor ---- */
  var pBtn = document.getElementById('prompt-edit-btn');
  if(pBtn && D.prompt != null){
    var box = document.getElementById('prompt-box');
    var host = document.getElementById('prompt-editor');
    pBtn.addEventListener('click', function(){
      box.style.display = 'none';
      pBtn.style.display = 'none';
      host.innerHTML = '<textarea class="prompt-editarea"></textarea>'
        + '<div class="orbit-note">Rewrites prompt.md whole; {{TOKEN}} placeholders are filled by run.sh at fire time. '
        + 'No copy of the old version is kept. Takes effect on the next fire.</div>'
        + '<div class="orbit-actions"><button type="button" class="steer-btn" id="prompt-save">save prompt</button>'
        + '<button type="button" class="steer-link" id="prompt-cancel">cancel</button>'
        + '<span class="steer-status" id="prompt-status"></span></div>';
      var ta = host.querySelector('textarea');
      ta.value = D.prompt;
      ta.style.height = Math.min(Math.max(ta.scrollHeight + 8, 160), 560) + 'px';
    });
    host && host.addEventListener('click', function(ev){
      if(ev.target.id === 'prompt-cancel'){
        host.innerHTML = ''; box.style.display = ''; pBtn.style.display = '';
      }
      if(ev.target.id === 'prompt-save'){
        var status = document.getElementById('prompt-status');
        status.textContent = 'saving…';
        fetch('/tasks/' + encodeURIComponent(D.label) + '/prompt', {
          method:'POST', headers:{'Content-Type':'application/json'},
          body: JSON.stringify({text: host.querySelector('textarea').value, sha: D.prompt_sha})
        }).then(function(r){ return r.json().then(function(j){ return {ok:r.ok, j:j}; }); })
          .then(function(res){
            if(res.ok){
              D.prompt = res.j.prompt; D.prompt_sha = res.j.sha;
              box.innerHTML = res.j.prompt_html;
              host.innerHTML = ''; box.style.display = ''; pBtn.style.display = '';
              if(res.j.notes && res.j.notes.length) alert('Saved, but note: ' + res.j.notes.join('; '));
            } else {
              status.textContent = res.j.error || 'failed';
            }
          })
          .catch(function(){ status.textContent = 'request failed'; });
      }
    });
  }
})();
</script>"""


_DOSSIER_TICK_JS = """<script>
(function(){
  function rel(ms){ var m=Math.max(0,Math.round(ms/60000));
    if(m<60) return m+'m'; var h=Math.floor(m/60);
    if(h<48){ var mm=m%60; return h+'h'+(mm?' '+mm+'m':''); }
    return Math.round(h/24)+'d'; }
  function tick(){
    document.querySelectorAll('[data-until]').forEach(function(e){
      e.textContent='in '+rel(new Date(e.getAttribute('data-until'))-new Date());
    });
  }
  tick(); LJ.every(30000, tick);
})();
</script>"""


# Clicking a filled body in the 14-day record opens the Observations dropdown,
# scrolls to that day's run(s), and flashes them.
_DOSSIER_OBS_JS = """<script>
(function(){
  var toggle = document.querySelector('#obs-section .instrument-toggle');
  var body = document.getElementById('obs-body');
  function openObs(){
    if(toggle && !toggle.classList.contains('open')){
      toggle.classList.add('open'); body.classList.add('open');
    }
  }
  document.querySelectorAll('circle.obsday').forEach(function(c){
    c.addEventListener('click', function(){
      openObs();
      var date = c.getAttribute('data-date');
      var targets = body ? body.querySelectorAll('.obs[data-date="'+date+'"]') : [];
      if(targets.length){
        /* .main is the real scroller (see CLAUDE.md); scroll it directly so the
           run's header lands just under the top edge. Runs are usually taller
           than the viewport, so centring would push the header out of view. */
        var main = document.querySelector('.main');
        var r = targets[0].getBoundingClientRect();
        if(main && main.scrollHeight > main.clientHeight){
          main.scrollTo({top: main.scrollTop + r.top - 28, behavior:'smooth'});
        } else {
          targets[0].scrollIntoView({behavior:'smooth', block:'start'});
        }
        targets.forEach(function(t){
          t.classList.remove('obs-flash');
          void t.offsetWidth;               /* restart the flash if already flashed */
          t.classList.add('obs-flash');
        });
      } else {
        body.scrollIntoView({behavior:'smooth', block:'start'});
      }
    });
  });
})();
</script>"""


def _log_tail_html(path, lines=100):
    if not path or not Path(path).exists():
        return '<span class="log-empty">No log file</span>'
    try:
        content = Path(path).read_text(errors='replace').strip().splitlines()
        return (html_mod.escape('\n'.join(content[-lines:]))
                if content else '<span class="log-empty">Empty</span>')
    except Exception:
        return '<span class="log-empty">Could not read</span>'


@app.route('/tasks/<path:label>')
def serve_task_detail(label):
    jobs = get_launchd_jobs()
    job = next((j for j in jobs if j['label'] == label), None)
    if not job:
        return Response(f'Task not found: {label}', status=404)

    matched = match_job_sessions(jobs).get(label, [])
    state, note = job_health(job, matched)
    name = _job_display_name(label)
    # `prompt` has {{TOKEN}}s resolved (what sessions actually opened with —
    # used for run matching); the page shows prompt.md as written.
    prompt = task_prompt(job)
    prompt_display = prompt
    if job.get('prompt_path'):
        try:
            prompt_display = Path(job['prompt_path']).read_text()
        except Exception:
            pass
    meta_by_sid = {r['session_id']: r for r in matched}

    # ---------- identity ----------
    desc_html = (f'<div class="dossier-desc">{html_mod.escape(job["description"])}</div>'
                 if job['description'] else '')
    sky_href = '/tasks'
    header_html = (
        f'<a href="{sky_href}#{label}" class="dossier-back">&larr; Tasks</a>'
        f'<div class="dossier-eyebrow">{html_mod.escape(label)}</div>'
        f'<h1>{html_mod.escape(name)}</h1>'
        f'{desc_html}'
        f'{_steer_controls_html(job)}')

    # ---------- observation summary ----------
    ember = state in ('silent', 'down')
    state_cls = 'em' if ember else ('ok' if state in ('ok', 'live', 'watching') else '')
    state_txt = _HEALTH_WORDS.get(state, state)
    if state in ('disabled', 'retired', 'done'):
        state_txt = note
    elif note and not note.startswith('next in'):
        state_txt += f' — {note}'
    sched_struct = _schedule_struct(job)
    orbit_edit = ('<button type="button" class="steer-link" id="orbit-edit-btn">edit</button>'
                  if sched_struct else '')
    meta_rows = [
        ('Schedule', f'<span class="v brass">{html_mod.escape(job["schedule"])}{orbit_edit}</span>'),
        ('State', f'<span class="v {state_cls}">{html_mod.escape(state_txt)}</span>'),
    ]
    next_info = job_next_run(job)
    if next_info:
            nxt, human = next_info
            meta_rows.append(('Next run',
                f'<span class="v">{nxt.strftime("%-d %b %H:%M")} &nbsp;&middot;&nbsp; '
                f'<span data-until="{nxt.isoformat()}">in {human}</span></span>'))
    if job['kind'] == 'service' and job.get('pid'):
        up = _pid_uptime(job['pid']) or '?'
        meta_rows.append(('Running',
            f'<span class="v ok">up {up} &nbsp;&middot;&nbsp; pid {job["pid"]}</span>'))
    last = _job_last_activity(job, matched)
    last_str = last.strftime('%-d %b %H:%M') if last else '&mdash;'
    meta_rows.append(('Last ran', f'<span class="v">{last_str}</span>'))
    if job['kind'] != 'service':
        meta_rows.append(('14 days', _observation_record_html(job, matched)))
    meta_html = '<div class="dossier-meta">' + ''.join(
        f'<span class="k">{k}</span>{v}' for k, v in meta_rows) + '</div>'

    # ---------- observations: the runs ARE the page ----------
    obs_parts = []
    if job.get('retired'):
        obs_parts.append(
            '<div class="obs-quiet">Retired — the whole folder was moved to ~/tasks/_archive, '
            'logs and all. Nothing links it into LaunchAgents. Re-enabling means moving it '
            'back and loading it.</div>')
    elif job.get('disabled'):
        obs_parts.append(
            '<div class="obs-quiet">Switched off by hand: its folder is in ~/tasks but '
            'nothing links it into LaunchAgents. It keeps its schedule '
            f'({html_mod.escape(job["schedule"].lower())}) but will not run until loaded.</div>')
    elif job['kind'] == 'oneshot':
        fa = job.get('fire_at')
        when = fa.strftime('%-d %b %Y %H:%M') if fa else 'an incomplete date'
        obs_parts.append(
            f'<div class="obs-quiet">A oneshot: its plist names one minute in history ({when}) '
            'and nothing after it. It stays on disk after firing until swept.</div>')
    if job['kind'] == 'service':
        if state == 'down':
            obs_parts.append('<div class="obs-quiet" style="border-left-color:#96604F; color:#D08770;">'
                             'This service is down: loaded, but no process is running. '
                             'The log below is the last thing it wrote.</div>')
        elif state == 'off':
            obs_parts.append('<div class="obs-quiet">This service is not loaded: it has been '
                             'switched off. The log below is the last thing it wrote.</div>')
        else:
            obs_parts.append('<div class="obs-quiet">A service: it has no schedule, it stays up. '
                             'Its log is below.</div>')
        obs_parts.append(f'<div class="log-section"><h3>Log (stdout)</h3>'
                         f'<div class="log-box">{_log_tail_html(job["stdout_log"], 60)}</div></div>')
    else:
        # The same 90-char prompt-prefix matching the sky uses — one
        # implementation, so the dossier never shows a sibling's runs (the
        # old 50-char key collided across a fleet of templated jobs). Times
        # are session start, which is also what the 14-day record plots.
        runs = [{'time': r['time'], 'session_id': r['session_id'],
                 'output': _session_output_cached(r['session_id'])}
                for r in matched[:20]] if prompt else []
        if runs:
            obs_parts.append(f'<div class="obs-ttl"><span style="opacity:.6;">'
                             f'{len(runs)} run{"s" if len(runs) != 1 else ""} in the last 14 days</span></div>')
            for run in runs:
                time_str = run['time'].strftime('%-d %b %H:%M')
                run_date = run['time'].date().isoformat()
                stats = _stats_line(meta_by_sid.get(run['session_id'], {}))
                tok_html = f'<span class="tok">{stats}</span>' if stats else ''
                body = run.get('output')
                if body:
                    err = 'spend limit' in body.lower()
                    tx = f'<div class="obs-tx{" err" if err else ""}">{_md_lite(body)}</div>'
                else:
                    tx = '<div class="obs-quiet">Session recorded; it left no prose behind.</div>'
                obs_parts.append(
                    f'<div class="obs" data-date="{run_date}" id="obs-{run["session_id"]}">'
                    f'<div class="obs-hd"><span>{time_str}</span>{tok_html}'
                    f'<a class="transcript" href="/conversations/{run["session_id"]}">transcript &rarr;</a></div>'
                    f'{tx}</div>')
        elif matched:
            links = ' &middot; '.join(
                f'<a href="/conversations/{r["session_id"]}">{r["time"].strftime("%-d %b %H:%M")}</a>'
                for r in matched[:8])
            obs_parts.append(f'<div class="obs-quiet">{len(matched)} matched session'
                             f'{"s" if len(matched) != 1 else ""} on record: {links}.</div>')
        elif prompt:
            obs_parts.append('<div class="obs-quiet">No session has ever been matched to this '
                             'job. Either it has not run since the record began, or its '
                             'runs could not be matched. Check the log under Files &amp; logs below.</div>')
        else:
            obs_parts.append('<div class="obs-quiet">A plain script with no AI session. '
                             'It leaves no written summary, only its log. The latest run time is '
                             'above; the log is under Files &amp; logs below.</div>')
    obs_html = ''.join(obs_parts)

    # ---------- the instrument (collapsed forensics) ----------
    script_link = (f'<a href="/browse{job["script"]}">{html_mod.escape(job["script"])}</a>'
                   if job['script'] else '&mdash;')
    plist_link = (f'<a href="/browse{job["plist_path"]}">'
                  f'{html_mod.escape(Path(job["plist_path"]).name)}</a>')
    grid_rows = [('Label', html_mod.escape(label))]
    if job.get('task_dir'):
        td = job['task_dir']
        grid_rows.append(('Folder', f'<a href="/browse{td}">{html_mod.escape(td)}</a>'))
        link = LAUNCH_AGENTS_DIR / f'{label}.plist'
        if job.get('retired'):
            link_txt = 'none — retired'
        elif job.get('linked'):
            link_txt = f'<a href="/browse{link}">{html_mod.escape(link.name)}</a> &rarr; task.plist'
        else:
            link_txt = 'none — disabled'
        grid_rows.append(('LaunchAgents', link_txt))
    grid_rows += [
        ('Script', script_link),
        ('Plist', plist_link),
    ]
    if job.get('prompt_path'):
        pp = Path(job['prompt_path'])
        target = ''
        if pp.is_symlink():
            target = f' &rarr; {html_mod.escape(str(pp.resolve()))}'
        grid_rows.append(('Prompt', f'<a href="/browse{pp}">prompt.md</a>{target}'))
    if job.get('pid'):
        grid_rows.append(('PID', str(job['pid'])))
    if job.get('last_exit') not in (None, 0):
        grid_rows.append(('Last exit', str(job['last_exit'])))
    grid_html = '<div class="instrument-grid">' + ''.join(
        f'<span class="k">{k}</span><span class="v">{v}</span>' for k, v in grid_rows) + '</div>'

    # ---------- prompt: its own section, above the observations, open by default ----------
    prompt_section_html = ''
    edit_info = _prompt_edit_info(job)
    if prompt:
        edit_btn = ('<button type="button" class="steer-link" id="prompt-edit-btn">edit prompt</button>'
                    if edit_info else '')
        edit_row = f'<div style="margin-bottom:8px;">{edit_btn}</div>' if edit_btn else ''
        prompt_section_html = f'''<div class="instrument">
        <button class="instrument-toggle open" onclick="
            this.classList.toggle('open');
            this.nextElementSibling.classList.toggle('open');
        "><span class="chev">&#9654;</span>Prompt — what it's told to do</button>
        <div class="instrument-body open">
            {edit_row}
            <div class="prompt-box" id="prompt-box">{_highlight_prompt(prompt_display)}</div>
            <div id="prompt-editor"></div>
        </div>
    </div>'''

    # ---------- observations: collapsed by default; a 14-day bullet click opens & scrolls here ----------
    obs_section_html = f'''<div class="instrument" id="obs-section">
        <button class="instrument-toggle" onclick="
            this.classList.toggle('open');
            this.nextElementSibling.classList.toggle('open');
        "><span class="chev">&#9654;</span>Run history</button>
        <div class="instrument-body" id="obs-body">
            {obs_html}
        </div>
    </div>'''

    logs_html = ''
    if job.get('run_log'):
        # Convention: the wrapper's own log is the real record; launchd's two
        # capture whatever escaped it.
        logs_html += (f'<div class="log-section"><h3>logs/run.log — the wrapper&rsquo;s own log</h3>'
                      f'<div class="log-box">{_log_tail_html(job["run_log"])}</div></div>')
        logs_html += (f'<div class="log-section"><h3>logs/launchd.out</h3>'
                      f'<div class="log-box">{_log_tail_html(job["stdout_log"], 40)}</div></div>')
        logs_html += (f'<div class="log-section"><h3>logs/launchd.err</h3>'
                      f'<div class="log-box">{_log_tail_html(job["stderr_log"], 40)}</div></div>')
    else:
        if job['kind'] != 'service':
            logs_html = (f'<div class="log-section"><h3>stdout</h3>'
                         f'<div class="log-box">{_log_tail_html(job["stdout_log"])}</div></div>')
        logs_html += (f'<div class="log-section"><h3>stderr</h3>'
                      f'<div class="log-box">{_log_tail_html(job["stderr_log"])}</div></div>')

    instrument_html = f'''<div class="instrument">
        <button class="instrument-toggle" onclick="
            this.classList.toggle('open');
            this.nextElementSibling.classList.toggle('open');
        "><span class="chev">&#9654;</span>Files &amp; logs</button>
        <div class="instrument-body">
            {grid_html}
            {logs_html}
        </div>
    </div>'''

    dossier_data = {'label': label, 'schedule_struct': sched_struct,
                    'script_name': Path(job['script']).name if job.get('script') else ''}
    if edit_info:
        dossier_data['prompt'], dossier_data['prompt_sha'] = edit_info
    else:
        dossier_data['prompt'] = None
        dossier_data['prompt_sha'] = None
    dossier_json = json.dumps(dossier_data).replace('</', '<\\/')
    content = (f'<div class="dossier">{header_html}{meta_html}'
               f'{prompt_section_html}{obs_section_html}{instrument_html}</div>'
               + f'<script>window.DOSSIER = {dossier_json};</script>'
               + _DOSSIER_EDIT_JS + _STEER_JS + _DOSSIER_TICK_JS + _DOSSIER_OBS_JS)
    page_label = f'Task: {name}'
    return _render_page(page_label, content)


# ============================================================
# CONVERSATIONS ROUTES
# ============================================================

_SESSION_JOB_TAG_RE = re.compile(r"^\[Scheduled job '([\w-]+)'")
# (compiled regex, job name) pairs for prompts no prefix can match. Yours to fill.
_SESSION_JOB_FALLBACKS = []
_SESSION_JOB_CACHE = {'at': 0.0, 'rows': []}


def _session_job_prefixes():
    """(prompt prefix, display name) for every scheduled job, live or retired, longest prefix
    first. Lets the conversations list call an automated run by its job's name instead of
    by the first line of its prompt."""
    if time.time() - _SESSION_JOB_CACHE['at'] < 120:
        return _SESSION_JOB_CACHE['rows']
    rows, seen = [], set()
    try:
        for job in get_launchd_jobs():
            pfx = _job_prompt_prefix(job)
            if pfx and pfx not in seen:
                seen.add(pfx); rows.append((pfx, _job_display_name(job['label'])))
    except Exception:
        pass
    try:
        for pm in TASKS_ARCHIVE_DIR.glob('*/prompt.md'):
            lead = _norm_prompt_text(re.split(_PROMPT_VAR_RE, pm.read_text())[0])[:90]
            if len(lead) >= 25 and lead not in seen:
                seen.add(lead); rows.append((lead, _job_display_name(pm.parent.name) + ' (retired)'))
    except Exception:
        pass
    rows.sort(key=lambda r: -len(r[0]))
    _SESSION_JOB_CACHE.update(at=time.time(), rows=rows)
    return rows


def _session_job_name(preview, prefixes):
    pv = _norm_prompt_text(preview or '')
    if not pv:
        return None
    for pfx, name in prefixes:
        if pv.startswith(pfx) or (len(pv) >= 60 and pfx.startswith(pv)):
            return name
    # Prompts get reworded over the months, so older runs miss the prefix match. These
    # openings are unambiguous about which job wrote them.
    m = _SESSION_JOB_TAG_RE.match(pv)
    if m:
        return m.group(1).replace('-', ' ').title()
    for rx, name in _SESSION_JOB_FALLBACKS:
        if rx.search(pv[:160]):
            return name
    return None


# The index used to render every session at once: 5,700 rows, 4.5 MB of HTML,
# 46,000 DOM nodes. It now renders one page of rows and fetches the next as the
# reader scrolls. That moves the filter chips from the
# browser to the server: with most rows not on the page, hiding rows cannot find
# the 80 calls among 5,700 sessions. _conv_matches is the whole filter.
CONV_PAGE = 200

_CONV_SESSIONS_KEPT = (0.0, None)


def _conv_sessions():
    """Every session and voice call, newest first.

    Building the list takes about 90 ms (a stat per transcript), and a reader
    scrolling asks for it again with every page. Kept for three seconds.
    """
    global _CONV_SESSIONS_KEPT
    at, kept = _CONV_SESSIONS_KEPT
    if kept is not None and time.time() - at < 3:
        return kept
    sessions = list_conversation_sessions()
    try:
        for c in voice_calls.list_calls():
            asks = c['delegations']
            sessions.append({'id': c['id'], 'mtime': c['mtime'], 'kind': 'call', 'source': 'Call',
                             'preview': f"{c['caller']} · {c['minutes']:.0f} min · {asks} request{'s' if asks != 1 else ''} · {c['preview']}",
                             'tokens_in': 0, 'tokens_out': 0, 'model': c.get('model', '')})
        sessions.sort(key=lambda x: x['mtime'], reverse=True)
    except Exception as e:
        app.logger.warning('voice calls index: %s', e)
    _CONV_SESSIONS_KEPT = (time.time(), sessions)
    return sessions


_CONV_KIND_MODES = ('people', 'automated', 'calls', 'all')
_CONV_AGENT_MODES = ('all',)   # one agent here; the page script still carries the setting


def _conv_group(s):
    """people | automated | calls. People first: threads with a
    person are one group, runs nobody typed are another."""
    kind = s.get('kind', 'terminal')
    if kind == 'call':
        return 'calls'
    if kind in ('scheduled', 'terminal'):
        if (s.get('preview') or '').lstrip().startswith('A new message in'):
            return 'people'      # a Slack thread the classifier filed as Terminal
        return 'automated'
    return 'people'


def _conv_matches(s, kind_mode, agent_mode):
    if kind_mode != 'all' and _conv_group(s) != kind_mode:
        return False
    return True


def _conv_count_text(shown, total, kind_mode, agent_mode):
    """The line under the title: how many match, out of how many."""
    if kind_mode == 'all' and agent_mode == 'all':
        return f'{total:,} sessions'
    who = ''
    noun = {'people': 'with people', 'automated': 'automated', 'calls': 'calls'}.get(kind_mode, 'sessions')
    return f'{shown:,}{who} {noun} · {total:,} in all'


def _conv_group_label(mtime, today):
    d = datetime.fromtimestamp(mtime).date()
    if d == today:
        return 'Today'
    if d == today - timedelta(days=1):
        return 'Yesterday'
    if d >= today - timedelta(days=today.weekday()):
        return 'This Week'
    return d.strftime('%B %Y')


def _conv_group_id(label):
    return 'grp-' + re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')


def _conv_row_html(s, label, job_prefixes, now_ts):
    """One line per conversation. The marker is drawn by CSS (.conv-row::before);
    a session still running carries a green dot instead."""
    dt = datetime.fromtimestamp(s['mtime'])
    if label in ('Today', 'Yesterday'):
        time_str = dt.strftime('%-H:%M')
    else:
        time_str = dt.strftime('%-d %b')
    raw_preview = s['preview']
    preview = (_esc(raw_preview) if raw_preview
               else '<span style="color:var(--text-tertiary);font-style:italic">Scheduled task</span>')
    tokens_in = s.get('tokens_in', 0)
    tokens_out = s.get('tokens_out', 0)
    if tokens_in or tokens_out:
        tokens_str = f'{_fmt_tokens(tokens_in)} in &middot; {_fmt_tokens(tokens_out)} out'
    else:
        tokens_str = '&mdash;'
    kind = s.get('kind', 'terminal')
    source = s.get('source', 'Terminal')
    badge = f'<span class="conv-badge kind-{kind}">{html_mod.escape(source)}</span>'
    # Runs nobody typed are named after their job.
    group = _conv_group(s)
    if group == 'automated' and raw_preview:
        job_name = _session_job_name(raw_preview, job_prefixes)
        if job_name:
            preview = f'<span class="conv-job">{html_mod.escape(job_name)}</span><span class="conv-jobraw">{preview}</span>'
    live = kind != 'call' and (now_ts - s['mtime']) < 120
    marker = '<span class="conv-live" title="Still running"></span>' if live else ''
    return f"""<div class="conv-row{' live' if live else ''}" data-kind="{kind}" data-group="{group}" onclick="LJ.go('/conversations/{s['id']}')">
                {marker}
                <span class="conv-time">{time_str}</span>
                {badge}
                <span class="conv-info"><span class="conv-preview">{preview}</span></span>
                <span class="conv-size">{tokens_str}</span>
            </div>"""


def _conv_page(kind_mode, agent_mode, start_id=None):
    """One page of the index, starting at session `start_id` (or the newest).

    Returns sections (html), tabs (html), next (the id the next page starts at,
    or ''), count (the line under the title) and shown (how many match).
    """
    sessions = _conv_sessions()
    today = datetime.now().date()
    shown = [(s, _conv_group_label(s['mtime'], today)) for s in sessions
             if _conv_matches(s, kind_mode, agent_mode)]

    # One tab per date group, carrying the session the group starts at, so a tab
    # can jump to a month that is not on the page yet.
    tabs, seen = [], set()
    for s, label in shown:
        if label not in seen:
            seen.add(label)
            tabs.append(f'<a class="group-tab" href="#{_conv_group_id(label)}" '
                        f'data-from="{html_mod.escape(s["id"], quote=True)}">{html_mod.escape(label)}</a>')

    at = 0
    if start_id:
        at = next((i for i, (s, _) in enumerate(shown) if s['id'] == start_id), 0)
    job_prefixes = _session_job_prefixes()
    now_ts = time.time()
    groups = OrderedDict()
    for s, label in shown[at:at + CONV_PAGE]:
        groups.setdefault(label, []).append(_conv_row_html(s, label, job_prefixes, now_ts))
    sections = ''.join(
        f'<div class="conv-group-section" id="{_conv_group_id(label)}">'
        f'<div class="conv-section-label">{html_mod.escape(label)}</div>{"".join(rows)}</div>'
        for label, rows in groups.items())
    more = shown[at + CONV_PAGE][0]['id'] if at + CONV_PAGE < len(shown) else ''
    return {'sections': sections, 'tabs': ''.join(tabs), 'next': more, 'shown': len(shown),
            'count': _conv_count_text(len(shown), len(sessions), kind_mode, agent_mode)}


@app.route('/api/conversations/rows')
def api_conversation_rows():
    """The next page of rows, the first page of a filter, or a jump to a date group."""
    kind, agent = request.args.get('kind'), request.args.get('agent')
    return jsonify(_conv_page(kind if kind in _CONV_KIND_MODES else 'people',
                              agent if agent in _CONV_AGENT_MODES else 'all',
                              request.args.get('from')))


CONV_INDEX_JS = """<script>
(function() {
    var index = document.getElementById('convIndex');
    var tabsEl = document.getElementById('convTabs');
    var sectionsEl = document.getElementById('convSections');
    var more = document.getElementById('convMore');
    var countEl = document.getElementById('convCount'), emptyEl = document.getElementById('convEmpty');
    var kindChips = index.querySelectorAll('.conv-filter-chip[data-filter]');
    var agentChips = index.querySelectorAll('.conv-filter-chip[data-agent]');
    var loading = false, latest = 0;

    // Scroll-based tab highlighting
    function updateActive() {
        var current = null;
        sectionsEl.querySelectorAll('.conv-group-section').forEach(function(s) {
            if (!current || s.getBoundingClientRect().top <= 120) current = s;
        });
        tabsEl.querySelectorAll('.group-tab').forEach(function(t) {
            t.classList.toggle('active', !!current && t.getAttribute('href') === '#' + current.id);
        });
    }

    function markChips() {
        kindChips.forEach(function(c) { c.classList.toggle('active', c.dataset.filter === index.dataset.kind); });
        agentChips.forEach(function(c) { c.classList.toggle('active', c.dataset.agent === index.dataset.agent); });
    }

    // The filter is applied by the server, so it has to know the setting on the
    // first request of the next visit too: a cookie, alongside localStorage.
    function cookie(name, value) {
        document.cookie = name + '=' + value + '; path=/; max-age=31536000; SameSite=Lax';
    }
    function remember(name, value) { localStorage.setItem(name, value); cookie(name, value); }

    // One request for all three cases: the next page down (from = where it
    // starts), the first page of a filter (replace), a jump to a date group
    // that is not on the page yet (replace, from = where the group starts).
    // More rows can wait for the request in flight. A new filter cannot: it
    // takes over, and the answer to the older request is dropped when it lands.
    function load(from, replace, thenShow) {
        if (loading && !replace) return;
        var mine = ++latest;
        loading = true;
        fetch('/api/conversations/rows?kind=' + index.dataset.kind + '&agent=' + index.dataset.agent
              + (from ? '&from=' + encodeURIComponent(from) : ''))
            .then(function(r) { return r.json(); })
            .then(function(res) {
                if (mine !== latest || !index.isConnected) return;
                if (replace) {
                    sectionsEl.innerHTML = '';
                    tabsEl.innerHTML = res.tabs;
                    countEl.textContent = res.count;
                    emptyEl.style.display = res.shown ? 'none' : '';
                }
                var box = document.createElement('div');
                box.innerHTML = res.sections;
                Array.prototype.slice.call(box.children).forEach(function(sec) {
                    var have = document.getElementById(sec.id);
                    if (!have) { sectionsEl.appendChild(sec); return; }
                    // The page before ended inside this date group: carry on in it.
                    sec.querySelectorAll('.conv-row').forEach(function(row) { have.appendChild(row); });
                });
                more.dataset.next = res.next;
                var target = thenShow && document.getElementById(thenShow);
                if (target) target.scrollIntoView();
                updateActive();
            })
            .catch(function() {})
            .then(function() {
                if (mine !== latest) return;
                loading = false;
                // A short page can leave the end of the list still in view.
                if (more.isConnected && more.dataset.next
                    && more.getBoundingClientRect().top < window.innerHeight) load(more.dataset.next, false);
            });
    }

    function show(kind, agent) {
        index.dataset.kind = kind;
        index.dataset.agent = agent;
        markChips();
        load('', true);
    }

    kindChips.forEach(function(c) {
        c.addEventListener('click', function() {
            remember('convFilter2', c.dataset.filter);
            show(c.dataset.filter, index.dataset.agent);
        });
    });
    agentChips.forEach(function(c) {
        c.addEventListener('click', function() {
            remember('convAgentFilter', c.dataset.agent);
            show(index.dataset.kind, c.dataset.agent);
        });
    });
    document.getElementById('convClear').addEventListener('click', function(e) {
        e.preventDefault();
        remember('convFilter2', 'people');
        remember('convAgentFilter', 'all');
        show('people', 'all');
    });

    // A tab whose group is on the page is a plain anchor. Otherwise fetch from there.
    tabsEl.addEventListener('click', function(e) {
        var tab = e.target.closest('.group-tab');
        if (!tab) return;
        var id = tab.getAttribute('href').slice(1);
        if (document.getElementById(id)) return;
        e.preventDefault();
        load(tab.dataset.from, true, id);
    });

    if ('IntersectionObserver' in window) {
        LJ.watch(new IntersectionObserver(function(entries) {
            if (entries[0].isIntersecting && more.dataset.next) load(more.dataset.next, false);
        }, { rootMargin: '400px' })).observe(more);
    }

    // The same rules the server opens the page with (_conv_page_modes). They only
    // disagree when a setting was saved before the filter moved to the server and
    // has no cookie yet; then say so and ask again.
    function valid(v, chips, attr, fallback) {
        return Array.prototype.some.call(chips, function(c) { return c.dataset[attr] === v; }) ? v : fallback;
    }
    var fromUrl = new URLSearchParams(location.search).get('agent');
    var kind = valid(localStorage.getItem('convFilter2'), kindChips, 'filter', 'people');
    var agent = valid(localStorage.getItem('convAgentFilter'), agentChips, 'agent', 'all');
    if (fromUrl) { kind = 'all'; agent = valid(fromUrl, agentChips, 'agent', 'all'); }
    if (kind !== index.dataset.kind || agent !== index.dataset.agent) {
        if (!fromUrl) { cookie('convFilter2', kind); cookie('convAgentFilter', agent); }
        show(kind, agent);
    }

    markChips();
    LJ.on(window, 'scroll', updateActive);
    updateActive();
})();
</script>"""


def _conv_page_modes():
    """The filter the page opens with.

    The cookies the page script keeps: People by default.
    """
    url_agent = request.args.get('agent')
    if url_agent:
        return 'all', (url_agent if url_agent in _CONV_AGENT_MODES else 'all')
    kind, agent = request.cookies.get('convFilter2'), request.cookies.get('convAgentFilter')
    return (kind if kind in _CONV_KIND_MODES else 'people',
            agent if agent in _CONV_AGENT_MODES else 'all')


@app.route('/conversations')
def serve_conversations():
    """Conversation index page — sessions grouped by date, one page at a time."""
    kind, agent = _conv_page_modes()
    page = _conv_page(kind, agent)
    count, tabs, sections = page['count'], page['tabs'], page['sections']
    more = html_mod.escape(page['next'], quote=True)
    empty_style = '' if page['shown'] == 0 else ' style="display:none"'

    calls_chip = ('<span class="conv-filter-chip" data-filter="calls">Calls</span>'
                  if voice_calls.available() else '')
    filter_bar = f'''<div class="conv-filter-bar">
        <span class="conv-filter-chip" data-filter="people">People</span>
        <span class="conv-filter-chip" data-filter="automated">Automated</span>
        {calls_chip}
        <span class="conv-filter-chip" data-filter="all">All</span>
    </div>'''

    content = f'''<div class="conv-index" id="convIndex" data-kind="{kind}" data-agent="{agent}">
        <div class="conv-index-header">
            <h1>Conversations</h1>
            <div class="subtitle" id="convCount">{count}</div>
        </div>
        {filter_bar}
        <div class="conv-group-tabs" id="convTabs">{tabs}</div>
        <div id="convSections">{sections}</div>
        <div id="convMore" data-next="{more}"></div>
        <div class="conv-empty" id="convEmpty"{empty_style}>Nothing matches these filters. <a href="#" id="convClear">Back to People</a></div>
    </div>
    {CONV_INDEX_JS}'''

    return _render_page('Conversations', content)



def _health_cmd(args):
    """Subprocess with a hard timeout; returns stdout or ''. Never raises."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10, check=False).stdout
    except Exception:
        return ''


def memory_snapshot():
    """Swap, free memory and kernel pressure, read from macOS. None where unreadable."""
    snap = {"swap_used_mb": None, "swap_total_mb": None, "swap_pct": None,
            "free_pct": None, "pressure": None}
    out = _health_cmd(["/usr/sbin/sysctl", "-n", "vm.swapusage"])
    try:  # "total = 3072.00M  used = 1536.00M  free = 1536.00M"
        parts = out.split()
        snap["swap_total_mb"] = float(parts[2].rstrip("M"))
        snap["swap_used_mb"] = float(parts[5].rstrip("M"))
        snap["swap_pct"] = round(100 * snap["swap_used_mb"] / max(snap["swap_total_mb"], 1))
    except Exception:
        pass
    out = _health_cmd(["/usr/bin/memory_pressure", "-Q"])
    for line in out.splitlines():
        if "free percentage" in line:
            try:
                snap["free_pct"] = int(line.split(":")[1].strip().rstrip("%"))
            except Exception:
                pass
    # OS pressure state catches thrash that the ratios miss
    lvl = _health_cmd(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    snap["pressure"] = {"1": "normal", "2": "warn", "4": "critical"}.get(lvl, lvl or None)
    return snap


def consumer_totals():
    """[(name, rss_kb, process_count)] descending, aggregated by *executable* rather
    than by process: seven claude sessions holding 1.8 GB between them must outrank
    one 744 MB spike."""
    totals, counts = {}, {}
    for line in _health_cmd(["/bin/ps", "-axo", "rss=,comm="]).splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        # basename, not full path: a mid-update browser runs two version dirs at once
        # and full-path keys would split it into two half-sized entries.
        comm = parts[1].strip().rsplit("/", 1)[-1]
        totals[comm] = totals.get(comm, 0) + int(parts[0])
        counts[comm] = counts.get(comm, 0) + 1
    return sorted(((c, kb, counts[c]) for c, kb in totals.items()),
                  key=lambda t: t[1], reverse=True)


def _meter(pct, tone):
    """A thin filled rule. Static — the study has one animation and this isn't it."""
    pct = max(0, min(100, int(pct)))
    return (f'<div class="health-meter"><div class="health-meter-fill tone-{tone}" '
            f'style="width:{pct}%"></div></div>')


# ============================================================
# MODELS — which mind answers in which room
# ============================================================
# The bot reads its model-config.json fresh on every claude spawn (see
# resolve_model_settings in bot.py). This page is its only editor.
#
# `default_model` in the file wins where a room sets nothing; where the file leaves
# it unset, the Mac-wide ~/.claude/settings.json model answers instead, and the
# Default row goes read-only because that is not this page's file to write.
# BOTS is a mapping so a second bot with its own config and token can be added;
# with one entry the page draws no tabs.
BOTS = OrderedDict([
    ('main', {'label': DISPLAY_NAME, 'config': BOT_DIR / 'model-config.json',
              'token_env': 'SLACK_BOT_TOKEN'}),
])
DEFAULT_BOT = 'main'
SLACK_BOT_ENV = BOT_DIR / '.env'
EFFORT_LEVELS = ['low', 'medium', 'high', 'xhigh', 'max']


def _bot_key(raw=None):
    key = (raw if raw is not None else request.args.get('bot', '')) or DEFAULT_BOT
    return key if key in BOTS else DEFAULT_BOT


def _bot_config_file(bot):
    return BOTS[_bot_key(bot)]['config']


def _bot_history_dir(bot):
    return _bot_config_file(bot).parent / '.model-config-history'
# Slashes and colons allowed for opencode's provider/model ids (e.g.
# openrouter/deepseek/deepseek-v4-flash, minimax/minimax-m3:free).
_MODEL_ID_RE = re.compile(r'^[A-Za-z0-9._\-\[\]/:]{1,120}$')
_SLACK_CHANNEL_ID_RE = re.compile(r'^[CDG][A-Z0-9]{6,}$')
_SLACK_USER_RE = re.compile(r'^U[A-Z0-9]{6,}$')
_slack_channels_cache = {}  # bot key → {at, channels, error}
_SLACK_CHANNELS_TTL = 600


def _model_config_read(bot=None):
    """(config dict, sha256 of the raw file). Missing file → empty config, sha ''."""
    try:
        raw = _bot_config_file(bot).read_bytes()
    except FileNotFoundError:
        return {}, ''
    try:
        cfg = json.loads(raw)
    except Exception:
        cfg = {}
    return cfg, hashlib.sha256(raw).hexdigest()


def _settings_default_model():
    try:
        return json.loads((Path.home() / '.claude' / 'settings.json').read_text()).get('model', '') or ''
    except Exception:
        return ''


def _validate_model_config(cfg):
    """Return an error string, or '' when the shape is sound."""
    if not isinstance(cfg, dict):
        return 'config must be an object'
    if cfg.get('default_effort') not in EFFORT_LEVELS:
        return 'default_effort must be one of ' + ', '.join(EFFORT_LEVELS)
    dm = cfg.get('default_model', '')
    if dm and (not isinstance(dm, str) or not _MODEL_ID_RE.match(dm)):
        return f'bad default_model {dm!r}'
    models = cfg.get('models')
    if not isinstance(models, list) or not all(isinstance(m, str) and _MODEL_ID_RE.match(m) for m in models):
        return 'models must be a list of model ids'
    for section, key_re in (('channels', _SLACK_CHANNEL_ID_RE), ('dm_users', _SLACK_USER_RE)):
        entries = cfg.get(section, {})
        if not isinstance(entries, dict):
            return f'{section} must be an object'
        for k, v in entries.items():
            if not key_re.match(k):
                return f'{section}: bad Slack id {k!r}'
            if not isinstance(v, dict):
                return f'{section}.{k} must be an object'
            m = v.get('model', '')
            if m and (not isinstance(m, str) or not _MODEL_ID_RE.match(m)):
                return f'{section}.{k}: bad model {m!r}'
            e = v.get('effort', '')
            if e and e not in EFFORT_LEVELS:
                return f'{section}.{k}: bad effort {e!r}'
    prompts = cfg.get('model_prompts', {})
    if not isinstance(prompts, dict):
        return 'model_prompts must be an object'
    for m, text in prompts.items():
        if not isinstance(text, str):
            return f'model_prompts.{m} must be text'
        if len(text) > 20000:
            return f'model_prompts.{m}: over 20,000 characters'
    cadence = cfg.get('model_prompt_cadence', {})
    if not isinstance(cadence, dict):
        return 'model_prompt_cadence must be an object'
    for m, every in cadence.items():
        if not isinstance(every, int) or isinstance(every, bool) or not 0 <= every <= 99:
            return f'model_prompt_cadence.{m} must be a whole number of messages, 0-99'
    return ''


def save_model_config(cfg, expected_sha, bot=None):
    """Validate, back up, write atomically. Returns (ok, payload)."""
    err = _validate_model_config(cfg)
    if err:
        return False, {'error': err}
    config_file, history_dir = _bot_config_file(bot), _bot_history_dir(bot)
    _, current_sha = _model_config_read(bot)
    if expected_sha != current_sha:
        return False, {'error': 'config changed underneath you — reload the page', 'stale': True}
    # keep the readme + key order stable so the file stays pleasant to read by hand
    ordered = OrderedDict()
    for k in ('_readme', 'default_model', 'default_effort', 'models', 'channels', 'dm_users', 'model_prompts', 'model_prompt_cadence'):
        if k in cfg:
            ordered[k] = cfg[k]
    for k, v in cfg.items():
        ordered.setdefault(k, v)
    # drop empty entries so the file doesn't fill with {} rows
    for section in ('channels', 'dm_users'):
        ordered[section] = {k: v for k, v in ordered.get(section, {}).items()
                            if any(v.get(f) for f in ('model', 'effort'))}
    ordered['model_prompts'] = {k: v for k, v in ordered.get('model_prompts', {}).items() if v.strip()}
    # a cadence is meaningless without a prompt to repeat, and 0 is the default
    ordered['model_prompt_cadence'] = {k: v for k, v in ordered.get('model_prompt_cadence', {}).items()
                                       if v and ordered['model_prompts'].get(k, '').strip()}
    text = json.dumps(ordered, indent=2, ensure_ascii=False) + '\n'
    try:
        history_dir.mkdir(exist_ok=True)
        if config_file.exists():
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            shutil.copy2(config_file, history_dir / f'model-config-{stamp}.json')
        tmp = config_file.with_suffix('.json.tmp')
        tmp.write_text(text)
        os.replace(tmp, config_file)
    except Exception as e:
        return False, {'error': f'write failed: {e}'}
    return True, {'sha': hashlib.sha256(text.encode()).hexdigest()}


def _slack_bot_token(bot=None):
    """The bot's own token — both bots live in one .env under different names."""
    name = BOTS[_bot_key(bot)]['token_env']
    try:
        for line in SLACK_BOT_ENV.read_text().splitlines():
            if line.startswith(name + '='):
                return line.split('=', 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ''


def _slack_bot_channels(bot=None):
    """[{id, name, kind}] for every public channel in the workspace plus every private
    channel the bot is in. Cached 10 min. kind is 'public' / 'private' when the bot is a
    member and 'public-nonmember' when it isn't (a room can be configured before the bot is
    invited, but it won't answer there until it is). Uses urllib — no slack_sdk here."""
    bot = _bot_key(bot)
    cache = _slack_channels_cache.setdefault(bot, {'at': 0.0, 'channels': None, 'error': ''})
    now = time.time()
    if cache['channels'] is not None and now - cache['at'] < _SLACK_CHANNELS_TTL:
        return cache['channels'], cache['error']
    token = _slack_bot_token(bot)
    channels, error = [], ''
    if not token:
        error = f"no {BOTS[bot]['token_env']} in the bot .env"
    else:
        import urllib.request

        def paged(method, types):
            cursor = ''
            while True:
                q = urllib.parse.urlencode({'types': types, 'exclude_archived': 'true',
                                            'limit': 200, 'cursor': cursor})
                req = urllib.request.Request(f'https://slack.com/api/{method}?' + q,
                                             headers={'Authorization': f'Bearer {token}'})
                with urllib.request.urlopen(req, timeout=8) as r:
                    data = json.loads(r.read().decode())
                if not data.get('ok'):
                    raise RuntimeError(f"slack: {data.get('error', 'unknown error')}")
                yield from data.get('channels', [])
                cursor = (data.get('response_metadata') or {}).get('next_cursor') or ''
                if not cursor:
                    return

        try:
            seen = set()
            # every public channel in the workspace, member or not
            for c in paged('conversations.list', 'public_channel'):
                seen.add(c['id'])
                channels.append({'id': c['id'], 'name': '#' + c.get('name', c['id']),
                                 'kind': 'public' if c.get('is_member') else 'public-nonmember'})
            # private channels are only visible where the bot is a member
            for c in paged('users.conversations', 'private_channel'):
                if c['id'] not in seen:
                    channels.append({'id': c['id'], 'name': '#' + c.get('name', c['id']),
                                     'kind': 'private'})
        except RuntimeError as e:
            error = str(e)
        except Exception as e:
            error = f'slack unreachable: {e}'
    if channels or not error:
        channels.sort(key=lambda c: c['name'].lower())
        cache.update(at=now, channels=channels, error=error)
        return channels, error
    # keep serving the last good list if Slack is flaky
    if cache['channels'] is not None:
        return cache['channels'], error
    return [], error


def _models_page_data(bot=None):
    bot = _bot_key(bot)
    cfg, sha = _model_config_read(bot)
    cfg.setdefault('default_effort', 'medium')
    cfg.setdefault('models', [])
    cfg.setdefault('channels', {})
    cfg.setdefault('dm_users', {})
    cfg.setdefault('model_prompts', {})
    cfg.setdefault('model_prompt_cadence', {})
    channels, slack_err = _slack_bot_channels(bot)
    channels = list(channels)
    seen = {c['id'] for c in channels}
    # config may reference rooms the bot has since left, or Slack may be down — still show them
    for cid, entry in cfg['channels'].items():
        if cid not in seen:
            channels.append({'id': cid, 'name': entry.get('name') or cid, 'kind': 'unlisted'})
    # every model in play is a dropdown option (and gets a prompt slot) even if someone typed it by hand
    # into the file — including whichever model answers wherever nothing is set: the bot's own
    # default_model when it names one, else the Mac-wide settings.json model
    editable_default = bool(cfg.get('default_model'))
    default_model = cfg.get('default_model') or _settings_default_model()
    models = list(cfg['models'])
    for entry in list(cfg['channels'].values()) + list(cfg['dm_users'].values()):
        m = entry.get('model')
        if m and m not in models:
            models.append(m)
    for m in list(cfg['model_prompts']) + ([default_model] if default_model else []):
        if m not in models:
            models.append(m)
    cfg['models'] = models
    people = list(MODELS_DM_USERS)
    seen_people = {p['id'] for p in people}
    for uid, dm_entry in cfg['dm_users'].items():
        if uid not in seen_people:
            people.append({'id': uid, 'name': dm_entry.get('name') or uid})
    return {'config': cfg, 'sha': sha, 'channels': channels, 'people': people,
            'default_model': default_model, 'default_model_editable': editable_default,
            'efforts': EFFORT_LEVELS, 'slack_error': slack_err, 'bot': bot}


_MODELS_JS = r"""
(function(){
  const D = window.MODELS_DATA; let cfg = D.config; let sha = D.sha;
  const $ = (s, r) => (r||document).querySelector(s);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  // the Default row above says what "default" is; repeating the id here only truncated it
  // picking the model that already is the default is the default — no pinned copies, nothing to light up
  const pick = m => (m === D.default_model ? '' : m);

  function modelSelect(current){
    let h = '<select data-field="model" class="' + (!current ? 'inherit' : '') + '">';
    h += '<option value="">default</option>';
    for (const m of cfg.models) h += '<option value="' + esc(m) + '"' + (m===current?' selected':'') + '>' + esc(m) + (m===D.default_model ? ' (default)' : '') + '</option>';
    return h + '</select>';
  }
  function effortSelect(current){
    let h = '<select data-field="effort" class="' + (!current ? 'inherit' : '') + '">';
    h += '<option value="">default</option>';
    for (const e of D.efforts) h += '<option value="' + e + '"' + (e===current?' selected':'') + '>' + e + '</option>';
    return h + '</select>';
  }
  // the Slack id lives in the tooltip only — nobody picks a model by id
  function row(section, id, name, note){
    const e = (cfg[section][id] || {});
    return '<div class="models-row" data-section="' + section + '" data-id="' + esc(id) + '">'
      + '<div class="models-name" title="' + esc(name + ' · ' + id) + '">' + esc(name)
      + (note ? ' <span class="note">· ' + esc(note) + '</span>' : '') + '</div>'
      + modelSelect(pick(e.model || '')) + effortSelect(e.effort || '') + '</div>';
  }
  // {used: bool, text: 'where this model answers'} — where it is set by hand, then where it lands by default
  function whereUsed(m){
    const set = [];
    for (const c of D.channels) if (pick((cfg.channels[c.id]||{}).model || '') === m) set.push(c.name);
    for (const p of D.people) if (pick((cfg.dm_users[p.id]||{}).model || '') === m) set.push(p.name + "'s DM");
    const places = set.length ? ['set in ' + set.join(', ')] : [];
    if (m === D.default_model) {
      const n = D.channels.filter(c => !pick((cfg.channels[c.id]||{}).model || '')).length;
      const dms = D.people.filter(p => !pick((cfg.dm_users[p.id]||{}).model || '')).map(p => p.name + "'s DM");
      const parts = (n ? [n + ' channel' + (n===1?'':'s')] : []).concat(dms);
      if (parts.length) places.push('default for ' + parts.join(' + '));
    }
    return {used: places.length > 0, text: places.length ? esc(places.join(' · ')) : 'not in use anywhere'};
  }
  // only a model nothing answers as can be removed (the settings.json default never); the label says when a prompt goes with it
  function removeLink(m, info){
    if (info.used || m === D.default_model) return '';
    const label = 'remove from dropdowns' + (cfg.model_prompts[m] ? ' — deletes its prompt' : '');
    return '<button class="steer-link" data-act="remove-model" data-model="' + esc(m) + '">' + label + '</button>';
  }
  const promptFoot = (m, info) => removeLink(m, info);
  // how often the prompt is repeated to the model. It is always in the system prompt at
  // session start; a cadence also re-sends it with every Nth message, so a standing
  // instruction does not fade out over a long thread.
  const CADENCES = [0, 1, 2, 3, 4, 5, 6, 8, 10];
  function cadenceSelect(m){
    const cur = cfg.model_prompt_cadence[m] || 0;
    const label = n => n === 0 ? 'session start only' : n === 1 ? 'every message' : 'every ' + n + ' messages';
    return '<label class="models-cadence">repeat '
      + '<select class="cadence' + (cur ? '' : ' off') + '" data-cadence="' + esc(m) + '">'
      + CADENCES.map(n => '<option value="' + n + '"' + (n === cur ? ' selected' : '') + '>' + label(n) + '</option>').join('')
      + '</select></label>';
  }
  function promptBlock(m, info){
    const t = cfg.model_prompts[m] || '';
    return '<div class="models-prompt" data-model="' + esc(m) + '">'
      + '<div class="models-prompt-head"><span class="left"><span class="model">' + esc(m) + '</span>'
      + cadenceSelect(m) + '</span>'
      + '<span class="where">' + info.text + '</span></div>'
      + '<textarea spellcheck="true" placeholder="Plain text, added after CLAUDE.md whenever this model answers. Say what it needs that CLAUDE.md does not cover, e.g. &quot;Keep Slack replies to a few lines — you tend to over-explain.&quot; Saves as you type.">' + esc(t) + '</textarea>'
      + '<div class="models-prompt-foot">' + promptFoot(m, info) + '</div></div>';
  }
  // re-render prompts without touching a textarea someone may be typing in
  // models that carry a prompt come first — those are the ones worth reading
  function promptOrder(){
    const has = m => !!(cfg.model_prompts[m] || '').trim();
    return cfg.models.filter(has).concat(cfg.models.filter(m => !has(m)));
  }
  function renderPrompts(){
    const box = $('#models-prompts');
    const keep = {};
    for (const b of box.querySelectorAll('.models-prompt')) keep[b.dataset.model] = b;
    box.innerHTML = '';
    for (const m of promptOrder()) {
      const info = whereUsed(m);
      const old = keep[m];
      if (old && $('textarea', old)) {
        $('.where', old).innerHTML = info.text;
        $('.models-prompt-foot', old).innerHTML = promptFoot(m, info);
        const cs = $('select.cadence', old);
        if (cs) { cs.value = String(cfg.model_prompt_cadence[m] || 0); cs.classList.toggle('off', !cs.value.match(/[1-9]/)); }
        box.appendChild(old);
      }
      else box.insertAdjacentHTML('beforeend', promptBlock(m, info));
    }
  }
  // a channel is worth showing up front once it has been given a model or an effort of its own
  const isSet = c => { const e = cfg.channels[c.id] || {}; return !!(pick(e.model || '') || e.effort); };
  let showAllChannels = false;
  function channelRow(c){ const hint = c.kind==='unlisted' ? 'not a member' : c.kind==='public-nonmember' ? 'bot not invited yet' : ''; return row('channels', c.id, c.name, hint); }
  function renderChannels(){
    const set = D.channels.filter(isSet), rest = D.channels.filter(c => !isSet(c));
    if (!D.channels.length) {
      $('#models-channels').innerHTML = '<div class="health-empty">' + esc(D.slack_error || 'the bot is in no channels') + '</div>';
      $('#models-channels-more').hidden = true;
      return;
    }
    $('#models-channels').innerHTML = set.map(channelRow).join('')
      || '<div class="models-none">every channel is on the default</div>';
    $('#models-channels-rest').innerHTML = rest.map(channelRow).join('');
    $('#models-channels-rest').hidden = !showAllChannels;
    $('#models-channels-more').hidden = !rest.length;
    $('[data-act="toggle-channels"]').textContent = showAllChannels ? 'Hide channels on the default' : 'Show all channels';
    $('#models-channels-count').textContent = showAllChannels ? '' : rest.length + ' on the default';
  }
  function render(){
    renderChannels();
    $('#models-people').innerHTML = D.people.map(p => row('dm_users', p.id, p.name, '')).join('');
    renderPrompts();
    $('#models-default-effort').innerHTML = D.efforts.map(e => '<option' + (e===cfg.default_effort?' selected':'') + '>' + e + '</option>').join('');
    // present only when the bot names its own default (otherwise it comes from settings.json, which this page does not own)
    const dm = $('#models-default-model');
    if (dm) dm.innerHTML = cfg.models.map(m => '<option' + (m===D.default_model?' selected':'') + '>' + esc(m) + '</option>').join('');
  }
  // one status line for every save on the page: "saved" flashes, an error stays until the next save
  const status = $('#models-status');
  let statusTimer;
  function flash(text, err){
    clearTimeout(statusTimer);
    status.textContent = text; status.className = 'models-saved models-status ' + (err ? 'err' : 'show');
    if (!err) statusTimer = setTimeout(() => { status.className = 'models-saved models-status'; }, 1600);
  }
  let saving = Promise.resolve();
  function save(){
    saving = saving.then(async () => {
      const r = await fetch('/models', {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({config: cfg, sha, bot: D.bot})});
      const j = await r.json().catch(() => ({error:'bad response'}));
      if (!r.ok) {
        flash(j.error || 'save failed', true);
        if (j.stale) setTimeout(() => LJ.reload(), 1200);
        return false;
      }
      sha = j.sha; flash('saved');
      return true;
    });
    return saving;
  }
  // prompts autosave like everything else: shortly after typing pauses, and the moment the box loses focus
  const promptTimers = new Map();
  function queuePrompt(blk, delay){
    const m = blk.dataset.model;
    clearTimeout(promptTimers.get(m));
    promptTimers.set(m, setTimeout(() => {
      promptTimers.delete(m);
      const ta = $('textarea', blk); if (!ta) return;
      if ((cfg.model_prompts[m] || '') !== ta.value) {
        cfg.model_prompts[m] = ta.value;
        $('.models-prompt-foot', blk).innerHTML = promptFoot(m, whereUsed(m));   // remove-link label tracks whether a prompt exists
        save();
      }
    }, delay));
  }
  LJ.on(document, 'input', ev => {
    const blk = ev.target.closest('.models-prompt');
    if (blk && ev.target.tagName === 'TEXTAREA') queuePrompt(blk, 800);
  });
  LJ.on(document, 'focusout', ev => {
    const blk = ev.target.closest('.models-prompt');
    if (blk && ev.target.tagName === 'TEXTAREA') queuePrompt(blk, 0);
  });
  LJ.on(document, 'change', ev => {
    const sel = ev.target;
    if (sel.dataset.cadence) {
      const every = parseInt(sel.value, 10) || 0;
      if (every) cfg.model_prompt_cadence[sel.dataset.cadence] = every;
      else delete cfg.model_prompt_cadence[sel.dataset.cadence];
      sel.classList.toggle('off', !every);
      save();
      return;
    }
    const r = sel.closest('.models-row');
    if (r && sel.dataset.field) {
      const sec = r.dataset.section, id = r.dataset.id;
      cfg[sec][id] = cfg[sec][id] || {};
      cfg[sec][id][sel.dataset.field] = sel.value;
      sel.classList.toggle('inherit', !sel.value);
      save().then(renderPrompts);
      return;
    }
    if (sel.id === 'models-default-effort') { cfg.default_effort = sel.value; save().then(render); return; }
    // moving the default moves every room that inherits it, so the whole page re-reads it
    if (sel.id === 'models-default-model') { cfg.default_model = sel.value; D.default_model = sel.value; save().then(render); }
  });
  LJ.on(document, 'click', ev => {
    const b = ev.target.closest('[data-act]'); if (!b) return;
    const act = b.dataset.act;
    // rows don't jump between the two lists while the page is open — only a re-render moves them
    if (act === 'toggle-channels') { showAllChannels = !showAllChannels; renderChannels(); return; }
    if (act === 'add-model') {
      const inp = $('#models-add-input'); const m = inp.value.trim();
      const note = $('#models-add-saved');
      if (!/^[A-Za-z0-9._\-\[\]]{1,80}$/.test(m)) { note.textContent = 'model ids look like claude-fable-5 or claude-opus-4-8[1m]'; note.className='models-saved err'; return; }
      if (cfg.models.includes(m)) { note.textContent = 'already listed'; note.className='models-saved err'; return; }
      cfg.models.push(m); inp.value = ''; note.className = 'models-saved';
      save().then(render);
    }
    if (act === 'remove-model') {
      const m = b.dataset.model;
      if (!confirm('Remove ' + m + ' from the dropdowns?' + (cfg.model_prompts[m] ? ' Its prompt is deleted too.' : ''))) return;
      cfg.models = cfg.models.filter(x => x !== m); delete cfg.model_prompts[m]; delete cfg.model_prompt_cadence[m];
      save().then(render);
    }
  });
  document.getElementById('models-add-input').addEventListener('keydown', ev => {
    if (ev.key === 'Enter') { ev.preventDefault(); document.querySelector('[data-act="add-model"]').click(); }
  });
  render();
})();
"""


@app.route('/models')
def serve_models():
    """Which model and effort answers in each Slack channel and DM, and what each model is told.

    One page per bot, chosen with ?bot= — each writes only its own config file.
    """
    bot = _bot_key()
    data = _models_page_data(bot)
    default_model = data['default_model'] or '(none in settings.json)'
    slack_note = ''
    if data['slack_error']:
        slack_note = ('<div class="steer-note">channel list: ' + html_mod.escape(data['slack_error'])
                      + ' — showing channels from the config file only</div>')
    tabs = ''.join(
        f'<a class="models-tab{" active" if k == bot else ""}" href="/models?bot={k}">'
        f'{html_mod.escape(b["label"])}</a>' for k, b in BOTS.items()) if len(BOTS) > 1 else ''
    if data['default_model_editable']:
        default_cell = ('<div class="fixed" id="models-default-model-cell">'
                        '<select id="models-default-model"></select></div>')
    else:
        default_cell = (f'<div class="fixed">{html_mod.escape(default_model)}'
                        '<div class="why"><a class="steer-link" '
                        f'href="/browse{Path.home()}/.claude/settings.json">change in '
                        '~/.claude/settings.json</a> &mdash; it&rsquo;s the Claude default for the '
                        'whole Mac, not just the bot</div></div>')
    payload = json.dumps(data).replace('</', '<\\/')
    content = MODELS_PAGE_HTML.replace('__CONFIG_PATH__', str(_bot_config_file(bot))) \
        .replace('__HISTORY_PATH__', str(_bot_history_dir(bot))) \
        .replace('__DEFAULT_CELL__', default_cell) \
        .replace('__BOT_TABS__', tabs) \
        .replace('__BOT_LABEL__', html_mod.escape(BOTS[bot]['label'])) \
        .replace('__SLACK_NOTE__', slack_note) \
        .replace('__DATA__', payload) \
        .replace('__JS__', _MODELS_JS)
    return _render_page('Models', content)


MODELS_PAGE_HTML = '''<div class="models-page">
    <h1>Models</h1>
    <div class="subtitle">Which Claude model answers in each Slack channel and DM. Changes save on their own; new threads pick them up right away, open threads on their next reply.</div>
    <div class="models-tabs">__BOT_TABS__</div>
    __SLACK_NOTE__
    <div class="models-section default">
      <div class="models-section-label cols"><span>Default</span><span class="col">model</span><span class="col">effort</span></div>
      <div class="models-row default">
        <div class="models-name" title="every channel and DM with no setting of its own">unless set below</div>
        __DEFAULT_CELL__
        <select id="models-default-effort"></select>
      </div>
    </div>
    <div class="models-section">
      <div class="models-section-label"><span>Channels</span></div>
      <div id="models-channels"></div>
      <div id="models-channels-rest" hidden></div>
      <div class="models-more" id="models-channels-more" hidden>
        <button class="steer-link" data-act="toggle-channels"></button>
        <span class="count" id="models-channels-count"></span>
      </div>
    </div>
    <div class="models-section">
      <div class="models-section-label"><span>Direct messages</span></div>
      <div id="models-people"></div>
    </div>
    <div class="models-section">
      <div class="models-section-label"><span>Models &amp; prompts</span><span class="hint">the dropdown options &middot; a prompt goes after CLAUDE.md</span></div>
      <div id="models-prompts"></div>
      <div class="models-add">
        <input type="text" id="models-add-input" placeholder="add a model id" spellcheck="false">
        <button class="steer-btn" data-act="add-model">Add</button>
        <span class="models-saved" id="models-add-saved" style="grid-column:1/-1;text-align:left"></span>
      </div>
    </div>
    <div class="models-foot">__BOT_LABEL__ reads <a href="/browse__CONFIG_PATH__">model-config.json</a> (<a href="/browse__HISTORY_PATH__">history</a>) fresh on every spawn.</div>
    <div class="models-saved models-status" id="models-status"></div>
</div>
<script>window.MODELS_DATA = __DATA__;</script>
<script>__JS__</script>'''


@app.route('/models', methods=['POST'])
def save_models():
    body = request.get_json(silent=True) or {}
    ok, payload = save_model_config(body.get('config'), body.get('sha', ''), body.get('bot'))
    if not ok:
        return jsonify(payload), (409 if payload.get('stale') else 400)
    return jsonify(payload)



def _total_ram_gb():
    """Installed RAM, asked of the machine."""
    try:
        out = subprocess.run(['/usr/sbin/sysctl', '-n', 'hw.memsize'], capture_output=True, text=True, timeout=2).stdout
        return round(int(out.strip()) / 1073741824)
    except Exception:
        return None


@app.route('/health')
def serve_health():
    """The barometer — resource usage read fresh on every page load.

    Deliberately not live: a reading you take by refreshing is
    a reading you can trust the timestamp of. Poll nothing, animate nothing.
    """
    snap = memory_snapshot()
    consumers = consumer_totals()
    now = datetime.now()
    ram_gb = _total_ram_gb()

    # --- the three readings ---
    swap_pct = snap['swap_pct']
    free_pct = snap['free_pct']
    pressure = snap['pressure'] or 'unknown'

    swap_tone = 'crit' if (swap_pct or 0) > 90 else 'warn' if (swap_pct or 0) > 70 else 'ok'
    free_tone = 'crit' if free_pct is not None and free_pct < 10 else \
                'warn' if free_pct is not None and free_pct < 25 else 'ok'
    press_tone = {'normal': 'ok', 'warn': 'warn', 'critical': 'crit'}.get(pressure, 'ok')

    if swap_pct is None:
        swap_card = '<div class="health-stat-value dim">unreadable</div>'
    else:
        swap_card = (f'<div class="health-stat-value tone-{swap_tone}">{swap_pct}<span class="unit">%</span></div>'
                     f'{_meter(swap_pct, swap_tone)}'
                     f'<div class="health-stat-note">{snap["swap_used_mb"]:.0f} MB of '
                     f'{snap["swap_total_mb"]:.0f} MB</div>')

    if free_pct is None:
        free_card = '<div class="health-stat-value dim">unreadable</div>'
    else:
        free_card = (f'<div class="health-stat-value tone-{free_tone}">{free_pct}<span class="unit">%</span></div>'
                     f'{_meter(free_pct, free_tone)}'
                     f'<div class="health-stat-note">{("of %d GB unpressured" % ram_gb) if ram_gb else "unpressured"}</div>')

    press_card = (f'<div class="health-stat-value tone-{press_tone}">{html_mod.escape(pressure)}</div>'
                  f'<div class="health-stat-note push">as the kernel sees it</div>')

    stats_html = f'''<div class="health-stats">
        <div class="health-stat"><div class="health-stat-label">Swap in use</div>{swap_card}</div>
        <div class="health-stat"><div class="health-stat-label">Memory free</div>{free_card}</div>
        <div class="health-stat"><div class="health-stat-label">Kernel pressure</div>{press_card}</div>
    </div>'''

    # --- where the memory goes ---
    top = consumers[:12]
    scale = max((kb for _, kb, _ in top), default=1)
    rows = []
    for name, kb, count in top:
        mb = kb // 1024
        # The tally is its own column, never inside the ellipsised name — on the
        # renderer row it is the entire point of grouping and must survive truncation.
        tally = f'×{count}' if count > 1 else ''
        rows.append(f'''<div class="health-row">
            <span class="health-name" title="{html_mod.escape(name)}">{html_mod.escape(name)}</span>
            <span class="health-count">{tally}</span>
            <span class="health-bar"><span class="health-bar-fill" style="width:{max(1, round(100 * kb / scale))}%"></span></span>
            <span class="health-mb">{mb} MB</span>
        </div>''')
    consumers_html = "".join(rows) or '<div class="health-empty">ps returned nothing.</div>'

    total_mb = sum(kb for _, kb, _ in consumers) // 1024
    content = f'''<div class="health-page">
        <div class="health-header">
            <h1>Health</h1>
            <div class="subtitle">read at {now.strftime('%-H:%M')} on {now.strftime('%-d %B')} — refresh to take a new one</div>
        </div>

        {stats_html}

        <details class="health-detail">
            <summary class="health-section-label">Memory detail</summary>
            <div class="health-consumers">{consumers_html}</div>
            <div class="health-footnote">
                Grouped by executable, not by process — {total_mb} MB resident in total.
            </div>
        </details>
    </div>'''

    return _render_page('Health', content)


@app.route('/api/conversations/<session_id>/messages')
def api_conversation_messages(session_id):
    """Return a rendered chunk of conversation messages for infinite scroll."""
    messages = parse_conversation(session_id)
    if messages is None:
        return jsonify(error=f'Conversation not found: {session_id}'), 404

    total = len(messages)
    try:
        offset = int(request.args.get('offset', 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100
    offset = max(0, offset)
    limit = max(1, min(limit, 300))

    ctx = _conversation_ctx(session_id)
    chunk = messages[offset:offset + limit]
    html = ''.join(_render_message_html(m, ctx) for m in chunk)
    return jsonify(html=html, offset=offset, count=len(chunk), total=total)


@app.route('/api/conversations/<session_id>/stats')
def api_conversation_stats(session_id):
    """Token, time, tool and file totals for a session and all its subagents."""
    stats = session_stats(session_id)
    if stats is None:
        return jsonify(error=f'Conversation not found: {session_id}'), 404
    return jsonify(stats)


@app.route('/api/conversations/<session_id>/block/<int:msg_idx>/<int:block_idx>')
def api_conversation_block(session_id, msg_idx, block_idx):
    """Full pretty-printed content of one tool_use/tool_result block (lazy full I/O)."""
    messages = parse_conversation(session_id)
    if messages is None or msg_idx >= len(messages):
        return jsonify(error='not found'), 404
    blocks = messages[msg_idx].get('blocks', [])
    if block_idx >= len(blocks):
        return jsonify(error='not found'), 404
    b = blocks[block_idx]
    btype = b.get('type', '')

    if btype == 'tool_use':
        try:
            text = json.dumps(b.get('input', {}), indent=2, ensure_ascii=False)
        except Exception:
            text = str(b.get('input', ''))
    elif btype == 'tool_result':
        content = b.get('content', '')
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict) and c.get('type') == 'text':
                    parts.append(c.get('text', ''))
            text = '\n'.join(parts)
            if not text.strip():
                try:
                    text = json.dumps(content, indent=2, ensure_ascii=False)
                except Exception:
                    text = str(content)
        else:
            text = str(content)
    else:
        try:
            text = json.dumps(b, indent=2, ensure_ascii=False)
        except Exception:
            text = str(b)

    cap = 400_000
    if len(text) > cap:
        text = text[:cap] + f'\n\n… ({len(text) - cap:,} more characters truncated)'
    return jsonify(text=_subst_slack_ids(text), type=btype)


# --- Fork ---------------------------------------------------------------
# A Slack thread is one session, so Claude Code's Esc-Esc branch has no
# equivalent there. A fork copies the transcript up to (not including) a chosen
# user turn under a fresh session id, then posts a new thread registered
# against that id — the first reply in it resumes the copy. The file stays
# pure: only `sessionId` differs from the original (verified 2026-09-02 that
# `--resume` is happy with a hand-truncated file).

# The Slack bot's CLI (`bot.py --channel <id> <text> --session-id <id>` posts,
# registers the thread for resume and prints its ts) and the interpreter that has
# its dependencies. Without both, transcripts simply carry no Fork button.
BOT_CLI = BOT_DIR / 'bot.py'
BOT_PYTHON = Path(os.environ.get("FILE_EXPLORER_BOT_PYTHON", str(BOT_DIR / 'venv' / 'bin' / 'python')))


def _fork_available():
    return BOT_CLI.is_file() and BOT_PYTHON.exists()


def _fork_cut_line(session_file, msg_idx):
    """Number of lines to keep so the fork ends at the message before `msg_idx`.

    Same user/assistant walk as parse_conversation. The cut lands right after
    the previous message line, not right before the target: the bookkeeping
    lines between them (queue-operation etc.) carry the target's text."""
    n = 0
    last_msg_line = None
    with open(session_file) as fh:
        for lineno, line in enumerate(fh):
            try:
                t = json.loads(line).get('type')
            except json.JSONDecodeError:
                continue
            if t in ('user', 'assistant'):
                if n == msg_idx:
                    return None if last_msg_line is None else last_msg_line + 1
                last_msg_line = lineno
                n += 1
    return None


def _session_slack_channel(session_id):
    """Channel the session's Slack thread lives in, from the bot's audit log."""
    try:
        with open(SLACK_AUDIT_LOG) as f:
            for line in f:
                if f'SESSION:{session_id} ' in line:
                    m = re.search(r'CHANNEL:(\S+)', line)
                    if m:
                        return m.group(1)
    except OSError:
        pass
    return None


def fork_session(session_id, msg_idx):
    """Copy the transcript up to message `msg_idx` under a new id and open its Slack thread.

    Returns {'session_id', 'url'}; raises ValueError with a human-readable reason."""
    if '--agent-' in session_id:
        raise ValueError('subagent transcripts cannot be forked')
    if not _fork_available():
        raise ValueError('the Slack bot CLI was not found (FILE_EXPLORER_BOT_DIR)')
    src = _find_session_file(session_id)
    if not src.exists():
        raise ValueError('conversation not found')
    cut = _fork_cut_line(src, msg_idx)
    if not cut:
        raise ValueError('nothing before this message to fork')
    channel = _session_slack_channel(session_id)
    if not channel:
        raise ValueError('no Slack thread on record for this session')

    new_id = str(uuid.uuid4())
    dst = src.parent / f'{new_id}.jsonl'
    with open(src) as fh, open(dst, 'w') as out:
        for lineno, line in enumerate(fh):
            if lineno >= cut:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                out.write(line)
                continue
            if 'sessionId' in obj:
                obj['sessionId'] = new_id
            out.write(json.dumps(obj, separators=(',', ':'), ensure_ascii=False) + '\n')

    messages = parse_conversation(session_id)
    msg = messages[msg_idx]
    speaker = _detect_user_speaker(msg['blocks']) or 'a'
    quote = ''
    for b in msg['blocks']:
        if b.get('type') == 'text' and isinstance(b.get('text'), str):
            quote = _subst_slack_ids(b['text'])
            quote = re.sub(r'^\[[^\]]*\]\([^)]*\):\s*', '', quote).strip()
            break
    quote = re.sub(r'\s+', ' ', quote)
    if len(quote) > 120:
        quote = quote[:117].rstrip() + '…'
    origin = get_slack_url_for_session(session_id)
    origin_text = f'<{origin}|this thread>' if origin else 'a thread'
    fork_url = f'{request.host_url.rstrip("/")}/conversations/{new_id}'
    text = (f'Fork of {origin_text}, cut just before {speaker}\'s message '
            f'"{quote}". Reply here to continue from that point. '
            f'<{fork_url}|Open> in file explorer to read previous messages.')

    try:
        proc = subprocess.run(
            [str(BOT_PYTHON), str(BOT_CLI), '--channel', channel, text, '--session-id', new_id],
            capture_output=True, text=True, timeout=30, cwd=str(BOT_CLI.parent))
    except subprocess.TimeoutExpired:
        dst.unlink(missing_ok=True)
        raise ValueError('bot CLI timed out posting to Slack')
    ts = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ''
    if proc.returncode != 0 or not re.fullmatch(r'\d+\.\d+', ts):
        dst.unlink(missing_ok=True)
        raise ValueError('bot CLI failed: ' + (proc.stderr.strip().splitlines() or ['no output'])[-1])
    slack_host = f'{SLACK_TEAM_DOMAIN}.slack.com' if SLACK_TEAM_DOMAIN else 'slack.com'
    url = f'https://{slack_host}/archives/{channel}/p{ts.replace(".", "")}'
    return {'session_id': new_id, 'url': url}


@app.route('/api/conversations/<session_id>/fork/<int:msg_idx>', methods=['POST'])
def api_conversation_fork(session_id, msg_idx):
    try:
        return jsonify(fork_session(session_id, msg_idx))
    except ValueError as e:
        return jsonify(error=str(e)), 400


@app.route('/conversations/call/<thread_ts>')
def serve_call_detail(thread_ts):
    """One voice call: frontend (phone, GPT-Live, Slack thread) and backend (Claude) on one timeline."""
    if not re.fullmatch(r'[0-9.]{1,32}', thread_ts) or not voice_calls.available():
        return Response(f'Call not found: {thread_ts}', status=404)
    content = voice_calls.render_call(thread_ts)
    if content is None:
        return Response(f'Call not found: {thread_ts}', status=404)
    return _render_page('Conversations', content)


@app.route('/conversations/<session_id>')
def serve_conversation_detail(session_id):
    """Render a single conversation session."""
    messages = parse_conversation(session_id)
    if messages is None:
        return Response(f'Conversation not found: {session_id}', status=404)

    # Get file metadata
    f = _find_session_file(session_id)
    stat = f.stat()
    dt = datetime.fromtimestamp(stat.st_mtime)
    is_live = (datetime.now() - dt).total_seconds() < 120

    # Calculate duration
    duration_str = ''
    if messages:
        first_ts = None
        last_ts = None
        for m in messages:
            ts = m.get('timestamp', '')
            if ts:
                if not first_ts:
                    first_ts = ts
                last_ts = ts
        if first_ts and last_ts:
            try:
                t1 = datetime.fromisoformat(first_ts.replace('Z', '+00:00'))
                t2 = datetime.fromisoformat(last_ts.replace('Z', '+00:00'))
                diff_secs = int((t2 - t1).total_seconds())
                if diff_secs < 60:
                    duration_str = f'{diff_secs}s'
                elif diff_secs < 3600:
                    duration_str = f'{diff_secs // 60}m'
                else:
                    h = diff_secs // 3600
                    m_r = (diff_secs % 3600) // 60
                    duration_str = f'{h}h {m_r}m' if m_r else f'{h}h'
            except Exception:
                pass

    user_count = sum(1 for m in messages if m['role'] == 'user')
    assistant_count = sum(1 for m in messages if m['role'] == 'assistant')
    date_str = dt.strftime('%A, %B %-d, %Y at %-H:%M')

    ctx = _conversation_ctx(session_id)

    # Boot header: model from the first assistant message.
    model = next((m.get('model') for m in messages
                  if m['role'] == 'assistant' and m.get('model')), '')
    battery_str = ''
    boot_chips = []
    if model:
        boot_chips.append(f'<span class="boot-chip">model: {html_mod.escape(model)}</span>')
    if battery_str:
        boot_chips.append(f'<span class="boot-chip boot-battery">{html_mod.escape(battery_str)}</span>')
    boot_strip = f'<div class="conv-boot-strip">{"".join(boot_chips)}</div>' if boot_chips else ''

    # Render messages (limit initial render for very large conversations)
    max_initial = int(request.args.get('limit', 100))
    total_msgs = len(messages)
    render_msgs = messages[:max_initial]

    msgs_html = [_render_message_html(msg, ctx) for msg in render_msgs]

    # Infinite-scroll sentinel if truncated
    load_more = ''
    if total_msgs > max_initial:
        load_more = f'''<div id="conv-sentinel" data-session="{html_mod.escape(session_id, quote=True)}" data-offset="{max_initial}" data-total="{total_msgs}">
            <span class="conv-sentinel-label">loading older messages&hellip;</span>
        </div>'''

    # Live polling script (only when session is being actively written)
    live_poll_js = ''
    if is_live:
        live_poll_js = '''
    <script>
    (function() {
        var SESSION_ID = ''' + json.dumps(session_id) + ''';
        var count = ''' + str(len(render_msgs)) + ''';
        var deadPolls = 0;
        var timer = null;
        var container = document.querySelector('.conv-detail');
        var indicator = document.getElementById('conv-live-indicator');

        function renderMarkdown(scope) {
            scope.querySelectorAll('.conv-markdown[data-raw]').forEach(function(el) {
                if (typeof marked !== 'undefined') {
                    try {
                        el.innerHTML = marked.parse(el.getAttribute('data-raw'));
                        el.querySelectorAll('pre code').forEach(function(block) {
                            if (typeof hljs !== 'undefined') hljs.highlightElement(block);
                        });
                    } catch(e) {}
                }
            });
        }

        function stopPolling() {
            if (timer) { clearInterval(timer); timer = null; }
            if (indicator) {
                indicator.classList.add('ended');
                indicator.innerHTML = '<span class="conv-live-dot"></span>ended';
            }
        }

        function poll() {
            fetch('/api/conversations/' + SESSION_ID + '/live?after=' + count)
                .then(function(r) { return r.json(); })
                .then(function(data) {
                    if (data.html && data.total > count) {
                        var nearBottom = (window.innerHeight + window.scrollY) >= (document.body.scrollHeight - 200);
                        var tmp = document.createElement('div');
                        tmp.innerHTML = data.html;
                        var loadMore = container.querySelector('.conv-load-more');
                        var newNodes = [];
                        while (tmp.firstChild) {
                            var node = tmp.firstChild;
                            tmp.removeChild(node);
                            if (loadMore) { container.insertBefore(node, loadMore); }
                            else { container.appendChild(node); }
                            if (node.nodeType === 1) newNodes.push(node);
                        }
                        newNodes.forEach(renderMarkdown);
                        count = data.total;
                        if (nearBottom) { window.scrollTo(0, document.body.scrollHeight); }
                    }
                    if (data.live) { deadPolls = 0; }
                    else { deadPolls++; if (deadPolls >= 3) { stopPolling(); } }
                })
                .catch(function() {});
        }

        timer = LJ.every(5000, poll);
    })();
    </script>'''

    # Slack deep link
    slack_url = get_slack_url_for_session(session_id)
    slack_button = ''
    if slack_url:
        slack_button = f'''<a href="{html_mod.escape(slack_url)}" target="_blank" rel="noopener" class="conv-slack-btn" title="Open this thread in Slack">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 1.5v3h-3"/><path d="M2.5 4.5c0-.8.7-1.5 1.5-1.5h1.5"/><path d="M10.5 1.5v3h3"/><path d="M13.5 4.5c0-.8-.7-1.5-1.5-1.5h-1.5"/><path d="M5.5 14.5v-3h-3"/><path d="M2.5 11.5c0 .8.7 1.5 1.5 1.5h1.5"/><path d="M10.5 14.5v-3h3"/><path d="M13.5 11.5c0 .8-.7 1.5-1.5 1.5h-1.5"/><path d="M1.5 8h13"/></svg>
            Open in Slack
        </a>'''

    # Sidechain (agent) transcripts link back to their parent session
    if '--agent-' in session_id:
        parent_id = session_id.split('--agent-', 1)[0]
        back_link = f'<a href="/conversations/{html_mod.escape(parent_id)}" class="conv-detail-back">&larr; Parent session</a>'
    else:
        back_link = '<a href="/conversations" class="conv-detail-back">&larr; All conversations</a>'

    content = f'''<div class="conv-detail" data-session="{html_mod.escape(session_id, quote=True)}">
        <div class="conv-detail-topbar">
            {back_link}
            {slack_button}
        </div>
        <div class="conv-detail-header">
            <h1>{date_str}</h1>
            <div class="conv-header-meta">
                <span>{user_count + assistant_count} messages</span>
                {f'<span>{duration_str}</span>' if duration_str else ''}
                <span>{human_size(stat.st_size)}</span>
                <span style="opacity:0.5">{session_id[:8]}</span>
                {'<span class="conv-live-indicator" id="conv-live-indicator"><span class="conv-live-dot"></span>live</span>' if is_live else ''}
            </div>
            {boot_strip}
            <div class="conv-stats" id="conv-stats"><span class="conv-stats-pending">counting session stats&hellip;</span></div>
        </div>
        {"".join(msgs_html)}
        {load_more}
    </div>
    <script>
    // Render markdown + highlight code within a given root (defaults to document)
    function convRenderMarkdown(root) {{
        (root || document).querySelectorAll('.conv-markdown[data-raw]').forEach(function(el) {{
            if (typeof marked !== 'undefined') {{
                try {{
                    var raw = el.getAttribute('data-raw');
                    el.innerHTML = marked.parse(raw);
                    el.querySelectorAll('pre code').forEach(function(block) {{
                        if (typeof hljs !== 'undefined') hljs.highlightElement(block);
                    }});
                }} catch(e) {{
                    // fallback to escaped text already in element
                }}
            }}
        }});
    }}
    convRenderMarkdown(document);

    // Session stats: totals across this session and every subagent it spawned
    (function() {{
        var box = document.getElementById('conv-stats');
        var sid = document.querySelector('.conv-detail').dataset.session;
        if (!box || !sid) return;
        function tok(n) {{
            if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e8 ? 0 : 1) + 'M';
            if (n >= 1e3) return Math.round(n / 1e3) + 'k';
            return String(n);
        }}
        function dur(s) {{
            var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
            return h ? h + 'h ' + m + 'm' : m + 'm';
        }}
        function row(label, value, tip) {{
            var tr = document.createElement('tr');
            var a = document.createElement('td'), b = document.createElement('td');
            a.textContent = label; b.textContent = value;
            if (tip) a.setAttribute('data-tip', tip);
            tr.appendChild(a); tr.appendChild(b);
            return tr;
        }}
        fetch('/api/conversations/' + encodeURIComponent(sid) + '/stats')
            .then(function(r) {{ return r.json(); }})
            .then(function(s) {{
                if (s.error) throw new Error(s.error);
                var t = document.createElement('table');
                t.appendChild(row('Total input / output tokens', tok(s.tokens_in) + ' / ' + tok(s.tokens_out)));
                t.appendChild(row('Input from cache / written to cache', s.cache_read_pct + '% / ' + s.cache_write_pct + '%'));
                t.appendChild(row('Active time', dur(s.active_secs), 'Time with activity in this session or its subagents; silences over 5 minutes are left out'));
                if (s.subagents) t.appendChild(row('Subagent time, summed (' + s.subagents + ' agents)', dur(s.subagent_secs)));
                t.appendChild(row('Tool calls', s.tool_calls.toLocaleString()));
                t.appendChild(row('Files written / edited', s.files_written + ' / ' + s.files_edited));
                t.appendChild(row('Lines of code', s.loc.toLocaleString(), 'Current line count of the files this session wrote or edited'));
                box.innerHTML = '';
                box.appendChild(t);
            }})
            .catch(function() {{ box.innerHTML = '<span class="conv-stats-pending">stats unavailable</span>'; }});
    }})();

    // Full tool I/O: lazily fetch the complete input/result on first expand
    LJ.on(document, 'toggle', function(e) {{
        var d = e.target;
        if (!d.classList || !d.classList.contains('tool-full') || !d.open) return;
        var pre = d.querySelector('.tool-full-pre');
        if (!pre || pre.dataset.state === 'loaded' || pre.dataset.state === 'loading') return;
        pre.dataset.state = 'loading';
        pre.textContent = 'loading…';
        fetch('/api/conversations/' + encodeURIComponent(d.dataset.session) +
              '/block/' + d.dataset.msg + '/' + d.dataset.block)
            .then(function(r) {{ return r.json(); }})
            .then(function(data) {{
                pre.textContent = data.text || '(empty)';
                pre.dataset.state = 'loaded';
            }})
            .catch(function() {{
                pre.textContent = 'failed to load — close and reopen to retry';
                pre.dataset.state = 'empty';
            }});
    }}, true);

    // Fork: branch a new Slack thread from before this user turn
    LJ.on(document, 'click', function(e) {{
        var btn = e.target.closest && e.target.closest('.conv-fork');
        if (!btn || btn.dataset.state) return;
        var detail = btn.closest('.conv-detail');
        var sid = detail && detail.dataset.session;
        if (!sid) return;
        if (!confirm('Fork a new Slack thread from just before this message?')) return;
        btn.dataset.state = 'busy';
        btn.lastChild.textContent = 'forking…';
        fetch('/api/conversations/' + encodeURIComponent(sid) + '/fork/' + btn.dataset.msg, {{method: 'POST'}})
            .then(function(r) {{ return r.json(); }})
            .then(function(data) {{
                if (data.error) throw new Error(data.error);
                btn.dataset.state = 'done';
                btn.lastChild.textContent = '';
                var a = document.createElement('a');
                a.href = data.url; a.target = '_blank'; a.rel = 'noopener';
                a.textContent = 'forked — open thread';
                btn.appendChild(a);
                window.open(data.url, '_blank');
            }})
            .catch(function(err) {{
                btn.dataset.state = 'error';
                btn.lastChild.textContent = 'fork failed: ' + err.message;
            }});
    }});

    // Infinite scroll: load older messages as the sentinel comes into view
    (function() {{
        var sentinel = document.getElementById('conv-sentinel');
        if (!sentinel || !('IntersectionObserver' in window)) return;
        var loading = false;

        function loadMore() {{
            if (loading) return;
            var offset = parseInt(sentinel.getAttribute('data-offset'), 10) || 0;
            var total = parseInt(sentinel.getAttribute('data-total'), 10) || 0;
            if (offset >= total) {{ observer.disconnect(); sentinel.remove(); return; }}
            loading = true;
            var session = sentinel.getAttribute('data-session');
            fetch('/api/conversations/' + encodeURIComponent(session) + '/messages?offset=' + offset + '&limit=100')
                .then(function(r) {{ return r.json(); }})
                .then(function(data) {{
                    var tmp = document.createElement('div');
                    tmp.innerHTML = data.html;
                    var nodes = Array.prototype.slice.call(tmp.children);
                    nodes.forEach(function(node) {{ sentinel.parentNode.insertBefore(node, sentinel); }});
                    nodes.forEach(function(node) {{ convRenderMarkdown(node); }});
                    var newOffset = data.offset + data.count;
                    sentinel.setAttribute('data-offset', newOffset);
                    sentinel.setAttribute('data-total', data.total);
                    loading = false;
                    if (newOffset >= data.total || data.count === 0) {{
                        observer.disconnect();
                        sentinel.remove();
                    }} else if (isVisible(sentinel)) {{
                        loadMore();
                    }}
                }})
                .catch(function() {{ loading = false; }});
        }}

        function isVisible(el) {{
            var r = el.getBoundingClientRect();
            return r.top < window.innerHeight && r.bottom > 0;
        }}

        var observer = LJ.watch(new IntersectionObserver(function(entries) {{
            entries.forEach(function(entry) {{ if (entry.isIntersecting) loadMore(); }});
        }}, {{ rootMargin: '400px' }}));
        observer.observe(sentinel);
    }})();
    </script>{live_poll_js}'''

    return _render_page(f'Conversation: {date_str}', content)


@app.route('/api/conversations/<session_id>/live')
def api_conversation_live(session_id):
    """Return messages after index N for a (possibly live) conversation session."""
    messages = parse_conversation(session_id)
    if messages is None:
        return jsonify({'error': 'not found'}), 404

    f = _find_session_file(session_id)
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return jsonify({'error': 'not found'}), 404
    live = (datetime.now() - datetime.fromtimestamp(mtime)).total_seconds() < 120

    try:
        after = int(request.args.get('after', 0))
    except (TypeError, ValueError):
        after = 0
    if after < 0:
        after = 0

    ctx = _conversation_ctx(session_id)
    html = ''.join(_render_message_html(m, ctx) for m in messages[after:])
    return jsonify({'total': len(messages), 'live': live, 'html': html})


# ============================================================
# ELEMENT COMMENTS — Figma-style pins on served .html pages
# ------------------------------------------------------------
# Injected at serve time into /raw/*.html only. Files on disk are never
# modified. Comments ride the same /comments sidecar store as markdown,
# anchored by a CSS selector instead of anchor_text.
# ============================================================

ELEMENT_COMMENT_JS = r'''
<script>
(function () {
  if (window.__ljElementComments) return;
  window.__ljElementComments = true;

  var FILE_PATH = document.currentScript && document.currentScript.getAttribute('data-file-path');
  if (!FILE_PATH) {
    var m = document.querySelector('meta[name="lj-file-path"]');
    FILE_PATH = m ? m.getAttribute('content') : '';
  }
  if (!FILE_PATH) return;

  var comments = [];
  var mode = false;
  var hovered = null;
  var root, toggleBtn, highlight, pinLayer, popover, orphanPanel, detail;

  // ---------- styles ----------
  var css = [
    // The popovers/toggle/panel hang off <body>, not #lj-ec-root, so they must be named
    // here too or they inherit the host page's box model and the textarea overflows.
    '#lj-ec-root, #lj-ec-root *, #lj-ec-toggle, #lj-ec-toggle *, #lj-ec-pop, #lj-ec-pop *,',
    '#lj-ec-detail, #lj-ec-detail *, #lj-ec-orphans, #lj-ec-orphans *, #lj-ec-hl',
    '  { box-sizing: border-box; font-family: ui-monospace, "JetBrains Mono", SFMono-Regular, Menlo, monospace; }',
    '#lj-ec-root { position: fixed; z-index: 2147483000; top: 0; left: 0; width: 0; height: 0; }',
    '#lj-ec-toggle { position: fixed; right: 16px; bottom: 90px; z-index: 2147483001; display: inline-flex; align-items: center; gap: 7px;',
    '  padding: 8px 13px; border-radius: 999px; border: 1px solid #3D3835; background: #1C1917; color: #D4A574;',
    '  font-size: 12px; line-height: 1; cursor: pointer; box-shadow: 0 2px 10px rgba(0,0,0,.35); }',
    '#lj-ec-toggle:hover { background: #292524; }',
    '#lj-ec-toggle.on { background: #D4A574; color: #1C1917; border-color: #D4A574; }',
    '#lj-ec-toggle .dot { width: 7px; height: 7px; border-radius: 50%; background: currentColor; display: inline-block; }',
    '#lj-ec-hl { position: fixed; z-index: 2147482900; pointer-events: none; border: 2px solid #D4A574; border-radius: 3px;',
    '  background: rgba(212,165,116,.10); display: none; }',
    '.lj-ec-pin { position: fixed; z-index: 2147482950; width: 24px; height: 24px; border-radius: 50% 50% 50% 2px;',
    '  background: #D4A574; color: #1C1917; font-size: 11px; font-weight: 700; display: flex; align-items: center;',
    '  justify-content: center; cursor: pointer; box-shadow: 0 1px 6px rgba(0,0,0,.4); border: 1px solid #8a6a44; }',
    '.lj-ec-pin:hover { background: #E0B88A; }',
    '#lj-ec-pop, #lj-ec-detail { position: fixed; z-index: 2147483002; width: 268px; max-width: calc(100vw - 16px);',
    '  max-height: calc(100vh - 16px); overflow: auto; background: #1C1917; color: #E7E5E4;',
    '  border: 1px solid #3D3835; border-radius: 8px; padding: 11px; box-shadow: 0 6px 24px rgba(0,0,0,.5); display: none; }',
    '#lj-ec-pop textarea { display: block; width: 100%; max-width: 100%; min-width: 0; height: 74px; margin: 0;',
    '  resize: vertical; background: #292524; color: #E7E5E4; line-height: 1.5;',
    '  border: 1px solid #3D3835; border-radius: 5px; padding: 7px; font-size: 12px; outline: none; }',
    '#lj-ec-pop textarea:focus { border-color: #D4A574; }',
    '.lj-ec-target { font-size: 10px; color: #A8A29E; margin-bottom: 7px; word-break: break-all; line-height: 1.4; }',
    '.lj-ec-row { display: flex; gap: 7px; justify-content: flex-end; margin-top: 8px; }',
    '.lj-ec-btn { padding: 5px 11px; border-radius: 5px; border: 1px solid #3D3835; background: #292524; color: #E7E5E4;',
    '  font-size: 11px; cursor: pointer; }',
    '.lj-ec-btn:hover { background: #332E2B; }',
    '.lj-ec-btn.primary { background: #D4A574; color: #1C1917; border-color: #D4A574; }',
    '.lj-ec-body { font-size: 12px; line-height: 1.55; white-space: pre-wrap; color: #E7E5E4; font-family: ui-serif, Literata, Georgia, serif; }',
    '.lj-ec-meta { font-size: 10px; color: #78716C; margin-top: 6px; }',
    '#lj-ec-orphans { position: fixed; left: 16px; bottom: 16px; z-index: 2147483001; width: 280px; background: #1C1917;',
    '  border: 1px solid #3D3835; border-radius: 8px; color: #E7E5E4; display: none; box-shadow: 0 4px 18px rgba(0,0,0,.45); }',
    '#lj-ec-orphans .hd { padding: 8px 11px; font-size: 11px; color: #D08770; cursor: pointer; display: flex; gap: 6px; align-items: center; }',
    '#lj-ec-orphans .bd { display: none; max-height: 42vh; overflow: auto; border-top: 1px solid #2D2926; padding: 4px 0; }',
    '#lj-ec-orphans.open .bd { display: block; }',
    '#lj-ec-orphans .it { padding: 9px 11px; border-bottom: 1px solid #2D2926; }',
    '#lj-ec-orphans .it:last-child { border-bottom: none; }',
    '#lj-ec-orphans .tag { display: inline-block; font-size: 9px; letter-spacing: .06em; text-transform: uppercase;',
    '  color: #D08770; border: 1px solid #D08770; border-radius: 3px; padding: 1px 5px; margin-bottom: 5px; }'
  ].join('\n');

  // ---------- selector ----------
  function esc(s) {
    return (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/([^\w-])/g, '\\$1');
  }
  function cssPath(el) {
    if (el.id) return '#' + esc(el.id);
    var parts = [];
    var node = el;
    while (node && node.nodeType === 1 && node !== document.body && node !== document.documentElement) {
      if (node.id) { parts.unshift('#' + esc(node.id)); break; }
      var parent = node.parentNode;
      var idx = 1;
      if (parent && parent.children) {
        var n = 0;
        for (var i = 0; i < parent.children.length; i++) {
          var sib = parent.children[i];
          if (sib.tagName === node.tagName) { n++; if (sib === node) idx = n; }
        }
      }
      parts.unshift(node.tagName.toLowerCase() + ':nth-of-type(' + idx + ')');
      node = parent;
    }
    if (!parts.length || parts[0].charAt(0) !== '#') parts.unshift('body');
    return parts.join(' > ');
  }

  // ---------- api ----------
  function post(payload) {
    payload.path = FILE_PATH;
    return fetch('/comments', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); }).then(function (res) {
      if (res && res.comments) comments = res.comments;
      render();
      return res;
    });
  }
  function load() {
    return fetch('/comments?path=' + encodeURIComponent(FILE_PATH))
      .then(function (r) { return r.json(); })
      .then(function (d) { comments = Array.isArray(d) ? d : []; render(); })
      .catch(function () { comments = []; render(); });
  }

  // ---------- render ----------
  function elementComments() {
    return comments.filter(function (c) { return c.selector && !c.resolved; });
  }
  function render() {
    pinLayer.innerHTML = '';
    var orphans = [];
    var n = 0;
    elementComments().forEach(function (c) {
      var el = null;
      try { el = document.querySelector(c.selector); } catch (e) { el = null; }
      if (!el) { orphans.push(c); return; }
      n++;
      var pin = document.createElement('div');
      pin.className = 'lj-ec-pin';
      pin.textContent = n;
      pin.setAttribute('data-id', c.id);
      pin.title = c.comment;
      pin._target = el;
      pin.addEventListener('click', function (ev) {
        ev.stopPropagation(); ev.preventDefault();
        showDetail(c, pin);
      });
      pinLayer.appendChild(pin);
    });
    positionPins();
    renderOrphans(orphans);
  }
  function positionPins() {
    var pins = pinLayer.children;
    for (var i = 0; i < pins.length; i++) {
      var pin = pins[i];
      var el = pin._target;
      if (!el || !el.isConnected) { pin.style.display = 'none'; continue; }
      var r = el.getBoundingClientRect();
      if (r.width === 0 && r.height === 0) { pin.style.display = 'none'; continue; }
      pin.style.display = 'flex';
      pin.style.left = Math.max(2, r.left - 11) + 'px';
      pin.style.top = Math.max(2, r.top - 11) + 'px';
    }
  }
  function renderOrphans(list) {
    if (!list.length) { orphanPanel.style.display = 'none'; return; }
    orphanPanel.style.display = 'block';
    var bd = orphanPanel.querySelector('.bd');
    bd.innerHTML = '';
    list.forEach(function (c) {
      var it = document.createElement('div');
      it.className = 'it';
      var tag = document.createElement('span');
      tag.className = 'tag';
      tag.textContent = 'element deleted';
      var body = document.createElement('div');
      body.className = 'lj-ec-body';
      body.textContent = c.comment;
      var meta = document.createElement('div');
      meta.className = 'lj-ec-meta';
      meta.textContent = c.selector;
      var row = document.createElement('div');
      row.className = 'lj-ec-row';
      var btn = document.createElement('button');
      btn.className = 'lj-ec-btn';
      btn.textContent = 'Resolve';
      btn.addEventListener('click', function () { post({ action: 'resolve', id: c.id }); });
      row.appendChild(btn);
      it.appendChild(tag); it.appendChild(body); it.appendChild(meta); it.appendChild(row);
      bd.appendChild(it);
    });
    orphanPanel.querySelector('.hd-count').textContent = list.length;
  }

  // ---------- popovers ----------
  function place(box, x, y) {
    // Measure at the origin so a stale position can't shrink/wrap the box.
    box.style.left = '0px';
    box.style.top = '0px';
    box.style.display = 'block';
    var w = box.offsetWidth, h = box.offsetHeight;
    // Clamp low LAST: if the box is taller/wider than the room below/right of the
    // click, (innerHeight - h - 8) goes negative and must not win, or the popover
    // gets clipped by the top/left viewport edge.
    var left = Math.max(8, Math.min(x, window.innerWidth - w - 8));
    var top = Math.max(8, Math.min(y, window.innerHeight - h - 8));
    box.style.left = left + 'px';
    box.style.top = top + 'px';
  }
  function anyPopoverOpen() {
    return popover.style.display === 'block' || detail.style.display === 'block' ||
      orphanPanel.classList.contains('open');
  }
  function insidePopover(el) {
    return !!(el && el.closest && el.closest('#lj-ec-pop, #lj-ec-detail, #lj-ec-orphans'));
  }
  function hideAll() {
    popover.style.display = 'none'; detail.style.display = 'none';
    orphanPanel.classList.remove('open');
  }

  function openComposer(el, x, y) {
    var selector = cssPath(el);
    var snippet = (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120);
    popover.innerHTML = '';
    var t = document.createElement('div');
    t.className = 'lj-ec-target';
    t.textContent = snippet ? snippet.slice(0, 60) : el.tagName.toLowerCase();
    var ta = document.createElement('textarea');
    ta.placeholder = 'Comment on this element...';
    var row = document.createElement('div');
    row.className = 'lj-ec-row';
    var cancel = document.createElement('button');
    cancel.className = 'lj-ec-btn'; cancel.textContent = 'Cancel';
    cancel.addEventListener('click', hideAll);
    var save = document.createElement('button');
    save.className = 'lj-ec-btn primary'; save.textContent = 'Save';
    function doSave() {
      var text = ta.value.trim();
      if (!text) { hideAll(); return; }
      hideAll();
      post({
        action: 'add',
        comment: text,
        selector: selector,
        snippet: snippet,
        tag: el.tagName.toLowerCase(),
        anchor_text: snippet
      });
      setMode(false);
    }
    save.addEventListener('click', doSave);
    ta.addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) doSave();
      if (e.key === 'Escape') hideAll();
    });
    row.appendChild(cancel); row.appendChild(save);
    popover.appendChild(t); popover.appendChild(ta); popover.appendChild(row);
    place(popover, x + 12, y + 12);
    ta.focus();
  }

  function showDetail(c, pin) {
    detail.innerHTML = '';
    var body = document.createElement('div');
    body.className = 'lj-ec-body';
    body.textContent = c.comment;
    var meta = document.createElement('div');
    meta.className = 'lj-ec-meta';
    meta.textContent = (c.timestamp || '').slice(0, 16).replace('T', ' ');
    var row = document.createElement('div');
    row.className = 'lj-ec-row';
    var close = document.createElement('button');
    close.className = 'lj-ec-btn'; close.textContent = 'Close';
    close.addEventListener('click', hideAll);
    var res = document.createElement('button');
    res.className = 'lj-ec-btn primary'; res.textContent = 'Resolve';
    res.addEventListener('click', function () { hideAll(); post({ action: 'resolve', id: c.id }); });
    row.appendChild(close); row.appendChild(res);
    detail.appendChild(body); detail.appendChild(meta); detail.appendChild(row);
    var r = pin.getBoundingClientRect();
    place(detail, r.left + 28, r.top);
  }

  // ---------- comment mode ----------
  function isOurs(el) { return el && el.closest && !!el.closest('#lj-ec-root, #lj-ec-toggle, #lj-ec-pop, #lj-ec-detail, #lj-ec-orphans, #lj-ec-hl'); }

  function onMove(e) {
    if (!mode) return;
    // While a popover is open, hover-select is parked — no outlines chasing the cursor.
    if (anyPopoverOpen()) { highlight.style.display = 'none'; hovered = null; return; }
    var el = e.target;
    if (isOurs(el)) { highlight.style.display = 'none'; hovered = null; return; }
    hovered = el;
    var r = el.getBoundingClientRect();
    highlight.style.display = 'block';
    highlight.style.left = r.left + 'px';
    highlight.style.top = r.top + 'px';
    highlight.style.width = r.width + 'px';
    highlight.style.height = r.height + 'px';
  }
  // A click outside an open popover only dismisses it. It must not also open a new
  // composer, follow a link on the host page, or start a text selection.
  function onDown(e) {
    if (anyPopoverOpen() && !insidePopover(e.target) && !isOurs(e.target)) {
      e.preventDefault();
      e.stopPropagation();
    }
  }
  function onClick(e) {
    if (anyPopoverOpen() && !insidePopover(e.target)) {
      hideAll();
      // Our own controls (pin, toggle, orphan panel) still get their click.
      if (!isOurs(e.target)) { e.preventDefault(); e.stopPropagation(); }
      return;
    }
    if (!mode) return;
    if (isOurs(e.target)) return;
    e.preventDefault(); e.stopPropagation();
    openComposer(e.target, e.clientX, e.clientY);
  }
  function setMode(on) {
    mode = on;
    toggleBtn.classList.toggle('on', on);
    toggleBtn.querySelector('.lbl').textContent = on ? 'Click an element' : 'Comment';
    if (!on) { highlight.style.display = 'none'; }
  }

  // ---------- boot ----------
  function init() {
    var style = document.createElement('style');
    style.textContent = css;
    document.head.appendChild(style);

    root = document.createElement('div');
    root.id = 'lj-ec-root';
    document.body.appendChild(root);

    pinLayer = document.createElement('div');
    root.appendChild(pinLayer);

    highlight = document.createElement('div');
    highlight.id = 'lj-ec-hl';
    document.body.appendChild(highlight);

    toggleBtn = document.createElement('button');
    toggleBtn.id = 'lj-ec-toggle';
    toggleBtn.innerHTML = '<span class="dot"></span><span class="lbl">Comment</span>';
    toggleBtn.addEventListener('click', function (e) { e.stopPropagation(); hideAll(); setMode(!mode); });
    document.body.appendChild(toggleBtn);

    popover = document.createElement('div');
    popover.id = 'lj-ec-pop';
    document.body.appendChild(popover);

    detail = document.createElement('div');
    detail.id = 'lj-ec-detail';
    document.body.appendChild(detail);

    orphanPanel = document.createElement('div');
    orphanPanel.id = 'lj-ec-orphans';
    orphanPanel.innerHTML = '<div class="hd">&#9662; <span class="hd-count">0</span> comment(s) on deleted elements</div><div class="bd"></div>';
    orphanPanel.querySelector('.hd').addEventListener('click', function () { orphanPanel.classList.toggle('open'); });
    document.body.appendChild(orphanPanel);

    document.addEventListener('mousemove', onMove, true);
    document.addEventListener('mousedown', onDown, true);
    document.addEventListener('click', onClick, true);
    window.addEventListener('scroll', positionPins, true);
    window.addEventListener('resize', positionPins);
    setInterval(positionPins, 700);
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') { hideAll(); setMode(false); } });

    load();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
</script>
'''


def _inject_element_comments(html_text, abs_path):
    """Inject the element-comment overlay before </body>. Never touches disk."""
    tag = ('<meta name="lj-file-path" content="%s">\n' % html_mod.escape(str(abs_path), quote=True)
           + ELEMENT_COMMENT_JS)
    lower = html_text.lower()
    idx = lower.rfind('</body>')
    if idx != -1:
        return html_text[:idx] + tag + html_text[idx:]
    return html_text + tag


# ---- Inline text editing on served .html pages ----
# Select text on a rendered page, click the pencil, type, save. The file on disk
# is the database, so the edit has to land on exact source characters.
#
# The browser's DOM cannot be written back: the parser has normalised it and the
# page's own scripts have changed it. So the map is built from the SOURCE. The
# scanner below finds every text run and its character range; the served copy
# (never the file) gets a `data-lj-t="<element>:<crc>.<crc>"` stamp on each
# element that owns runs — one CRC per non-blank direct text node, in order. The
# page script only offers a text node for editing when its element is stamped,
# the node count matches and the node's CRC matches, so text a script generated
# or changed is never editable. A save names (element, n-th run) and the text it
# started from; the server re-reads the file, re-scans, checks the file hash and
# the starting text, and splices only the characters that changed.
#
# This is a second, separate overlay. It does not touch ELEMENT_COMMENT_JS or
# _inject_element_comments (FROZEN, see CLAUDE.md): stamps are attributes, which
# the comment overlay's id / nth-of-type selectors cannot see.

ELEMENT_EDIT_JS = r'''
<style id="lj-ed-style">
  lj-edit { outline: 1px dashed rgba(212,165,116,.95); outline-offset: 2px; border-radius: 2px;
            background: rgba(212,165,116,.12); cursor: text; }
  lj-edit:focus { outline-style: solid; background: rgba(212,165,116,.24); }
  lj-edit:empty::before { content: '\200b'; }
  /* No comment mode while text is being edited: a comment would anchor to a temporary wrapper. */
  html.lj-ed-on #lj-ec-toggle { display: none !important; }
</style>
<script>
(function () {
  'use strict';
  var CFG = window.__ljEd;
  if (!CFG || window.__ljEdInit || !window.TextEncoder) return;
  window.__ljEdInit = true;

  var BLANK = /^[ \t\n\f\r]*$/;
  var MAX = 300;
  var editing = null, offered = null, timer = null;

  // CRC-32 of the UTF-8 bytes: the same number the server stamped on each run.
  var TABLE = (function () {
    var t = [], c, n, k;
    for (n = 0; n < 256; n++) {
      c = n;
      for (k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();
  var encoder = new TextEncoder();
  function crc(s) {
    var b = encoder.encode(s), c = 0xFFFFFFFF;
    for (var i = 0; i < b.length; i++) c = TABLE[(c ^ b[i]) & 255] ^ (c >>> 8);
    return ((c ^ 0xFFFFFFFF) >>> 0).toString(16);
  }

  // A text node is editable only if the file accounts for it exactly: its
  // element is stamped, has as many non-blank text nodes as the source had
  // runs, and this node still reads what the source says.
  function runOf(node) {
    var el = node.parentNode;
    if (!el || el.nodeType !== 1) return null;
    var stamp = el.getAttribute('data-lj-t');
    if (!stamp) return null;
    var cut = stamp.indexOf(':'), hashes = stamp.slice(cut + 1).split('.'), texts = [];
    for (var c = el.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 3 && !BLANK.test(c.data)) texts.push(c);
    }
    var i = texts.indexOf(node);
    if (texts.length !== hashes.length || i < 0 || crc(node.data) !== hashes[i]) return null;
    return { t: +stamp.slice(0, cut), i: i, el: el };
  }

  function selectedRuns() {
    var sel = window.getSelection();
    if (!sel || !sel.rangeCount || sel.isCollapsed) return null;
    var r = sel.getRangeAt(0), root = r.commonAncestorContainer, found = [], total = 0;
    function take(n) {
      var a = n === r.startContainer ? r.startOffset : 0;
      var b = n === r.endContainer ? r.endOffset : n.length;
      if (b <= a || BLANK.test(n.data.slice(a, b))) return;   // grazed, not selected
      var run = runOf(n);
      if (!run) return;
      total++;
      if (found.length < MAX) found.push({ node: n, run: run });
    }
    if (root.nodeType === 3) take(root);
    else {
      var w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      while (w.nextNode()) if (r.intersectsNode(w.currentNode)) take(w.currentNode);
    }
    return found.length ? { range: r, runs: found, total: total } : null;
  }

  // ---- chrome: lives in a shadow root so the page's CSS cannot reach it ----
  var host = document.createElement('lj-ed-ui');
  host.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;z-index:2147483600;';
  var root = host.attachShadow({ mode: 'open' });
  root.innerHTML =
    '<style>' +
    '* { box-sizing: border-box; }' +
    'button { font: 12px "JetBrains Mono", ui-monospace, Menlo, monospace; cursor: pointer; }' +
    '.pencil { position: fixed; display: none; width: 30px; height: 30px; padding: 0; border-radius: 50%;' +
    '  align-items: center; justify-content: center; background: #1C1917; color: #D4A574;' +
    '  border: 1px solid #D4A574; touch-action: manipulation; -webkit-appearance: none; appearance: none; }' +
    '.pencil.on { display: flex; }' +
    '.pencil:hover { background: #332E2B; color: #E0B88A; }' +
    '.bar { position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); display: none;' +
    '  align-items: center; gap: 10px; max-width: calc(100vw - 24px); padding: 8px 10px 8px 14px;' +
    '  background: #1C1917; color: #E7E5E4; border: 1px solid #3D3835; border-radius: 8px;' +
    '  font: 12px "JetBrains Mono", ui-monospace, Menlo, monospace; }' +
    '.bar.on { display: flex; }' +
    '.msg { margin-right: 6px; } .msg.bad { color: #DE7452; }' +
    '.hint { color: #78716C; white-space: nowrap; }' +
    '.bar button { padding: 5px 12px; border-radius: 5px; border: 1px solid #3D3835; background: transparent; color: #A8A29E; }' +
    '.bar button:hover { color: #E7E5E4; }' +
    '.bar .save { background: #D4A574; border-color: #D4A574; color: #1C1917; }' +
    '.bar .save:hover { background: #E0B88A; color: #1C1917; }' +
    '.bar .reload { display: none; } .bar.conflict .reload { display: inline-block; }' +
    '.bar.conflict .save, .bar.done button, .bar.done .hint { display: none; }' +
    '@media (max-width: 560px) { .hint { display: none; } }' +
    '</style>' +
    '<button class="pencil" type="button" title="Edit this text" aria-label="Edit this text">' +
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round">' +
    '<path d="M10.9 2.6c.5-.5 1.3-.5 1.8 0l.7.7c.5.5.5 1.3 0 1.8L5.6 12.9l-3.1.7.7-3.1Z"/><path d="M9.6 3.9l2.5 2.5"/></svg></button>' +
    '<div class="bar" role="status"><span class="msg"></span><span class="hint"></span>' +
    '<button class="cancel" type="button">Cancel</button><button class="reload" type="button">Discard and reload</button>' +
    '<button class="save" type="button">Save</button></div>';
  var pencil = root.querySelector('.pencil'), bar = root.querySelector('.bar');
  var msg = root.querySelector('.msg'), hint = root.querySelector('.hint');
  document.documentElement.appendChild(host);

  function say(text, bad) { msg.textContent = text; msg.classList.toggle('bad', !!bad); }
  function hidePencil() { pencil.classList.remove('on'); offered = null; }
  function commentMode() {
    var t = document.getElementById('lj-ec-toggle');
    return !!(t && t.classList.contains('on'));
  }

  function update() {
    if (editing || commentMode()) return hidePencil();
    var info = selectedRuns();
    if (!info) return hidePencil();
    var end = info.range.cloneRange();
    end.collapse(false);
    var rects = end.getClientRects();
    if (!rects.length) rects = info.range.getClientRects();
    if (!rects.length) return hidePencil();
    var last = rects[rects.length - 1];
    pencil.style.left = Math.max(6, Math.min(window.innerWidth - 36, last.right + 8)) + 'px';
    pencil.style.top = Math.max(6, Math.min(window.innerHeight - 36, last.top + (last.height - 30) / 2)) + 'px';
    pencil.classList.add('on');
    offered = info;
  }
  function schedule() { clearTimeout(timer); timer = setTimeout(update, 180); }
  document.addEventListener('selectionchange', schedule);
  window.addEventListener('scroll', schedule, true);
  window.addEventListener('resize', schedule);

  // pointerdown, not click: it lands before the press collapses the selection.
  pencil.addEventListener('pointerdown', function (e) {
    e.preventDefault(); e.stopPropagation();
    var info = selectedRuns() || offered;
    if (info) begin(info);
  });

  function begin(info) {
    var sc = info.range.startContainer, so = info.range.startOffset;
    hidePencil();
    var items = info.runs.map(function (x) {
      var wrap = document.createElement('lj-edit');
      // Not "plaintext-only": Chrome then forces white-space to pre-wrap, and the
      // source's line breaks and indentation jump into view. Plain text is
      // enforced below instead (paste, formatting, Enter), and a save only ever
      // reads textContent.
      wrap.setAttribute('contenteditable', 'true');
      wrap.setAttribute('spellcheck', 'false');
      x.node.parentNode.replaceChild(wrap, x.node);
      wrap.appendChild(x.node);
      return { wrap: wrap, node: x.node, t: x.run.t, i: x.run.i, el: x.run.el, old: x.node.data };
    });
    editing = { items: items, busy: false };
    document.documentElement.classList.add('lj-ed-on');
    // Caret where the selection began, when that spot is editable; else the first piece.
    var first = items.filter(function (it) { return it.node === sc; })[0] || items[0];
    first.wrap.focus();
    try { window.getSelection().collapse(first.node, first.node === sc ? so : 0); } catch (e) {}
    say(info.total > items.length ? 'Editing the first ' + items.length + ' pieces of text' : 'Editing text');
    hint.textContent = (/Mac|iPhone|iPad/.test(navigator.platform) ? '⌘' : 'Ctrl') + '↵ saves · Esc cancels';
    bar.className = 'bar on';
  }

  function dirty() {
    return editing.items.some(function (it) { return it.wrap.isConnected && it.wrap.textContent !== it.old; });
  }

  // Put plain text nodes back. `saved` maps an item to the text the file now holds.
  function finish(saved) {
    editing.items.forEach(function (it) {
      if (!it.wrap.isConnected) return;
      var text = saved && saved.has(it) ? saved.get(it) : it.old;
      it.wrap.replaceWith(document.createTextNode(text));
    });
    editing = null;
    document.documentElement.classList.remove('lj-ed-on');
    bar.className = 'bar';
  }

  // Unsaved edits take a second Cancel or Esc; typing again withdraws the question.
  function cancel() {
    if (!editing || editing.busy) return;
    if (dirty() && !editing.sure) {
      editing.sure = true;
      say('Discard your edits? Press Esc or Cancel again.', true);
      return;
    }
    finish(null);
  }

  function save() {
    if (!editing || editing.busy) return;
    var changed = editing.items.filter(function (it) { return it.wrap.isConnected && it.wrap.textContent !== it.old; });
    if (!changed.length) return finish(null);
    editing.busy = true;
    say('Saving…');
    var code = null;   // the explorer's Code tab, when this page sits in its viewer
    try { if (window.parent !== window) code = window.parent.document.querySelector('#html-code-view code'); } catch (e) {}
    fetch('/api/html/edit', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: CFG.path, sha: CFG.sha, source: !!code, edits: changed.map(function (it) {
        return { t: it.t, i: it.i, old: it.old, text: it.wrap.textContent };
      }) })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) {
        editing.busy = false;
        say(d.error || "Couldn't save.", true);
        if (d.conflict) bar.classList.add('conflict');
        return;
      }
      CFG.sha = d.sha;
      var saved = new Map();
      changed.forEach(function (it, n) { saved.set(it, d.texts[n]); });
      var els = new Map();
      changed.forEach(function (it) { els.set(it.t, it.el); });
      finish(saved);
      els.forEach(function (el, t) {
        var stamp = d.stamps[String(t)];
        if (stamp) el.setAttribute('data-lj-t', stamp); else el.removeAttribute('data-lj-t');
      });
      if (code && typeof d.source === 'string') { code.textContent = d.source; code.removeAttribute('data-highlighted'); }
      say('Saved to the file');
      bar.className = 'bar on done';
      setTimeout(function () { if (!editing) bar.className = 'bar'; }, 1600);
    }).catch(function () {
      editing.busy = false;
      say("Couldn't reach the server. Your edits are still here.", true);
    });
  }

  root.querySelector('.save').addEventListener('click', save);
  root.querySelector('.cancel').addEventListener('click', cancel);
  root.querySelector('.reload').addEventListener('click', function () { editing = null; location.reload(); });

  function inEdit(t) {
    if (!editing || !t) return null;
    if (t.nodeType !== 1) t = t.parentElement;
    return t && t.closest ? t.closest('lj-edit') : null;
  }
  // Window capture runs before anything the page (or the comment overlay) put
  // on document, so typing never trips a slide deck's arrow keys or a link.
  window.addEventListener('keydown', function (e) {
    if (!editing) return;
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); cancel(); return; }
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) { e.preventDefault(); e.stopPropagation(); save(); return; }
    if (inEdit(e.target)) {
      if (e.key === 'Enter') e.preventDefault();   // plain text: no new paragraphs
      e.stopPropagation();
    }
  }, true);
  ['keyup', 'keypress', 'click'].forEach(function (type) {
    window.addEventListener(type, function (e) {
      if (!inEdit(e.target)) return;
      e.stopPropagation();
      if (type === 'click') e.preventDefault();
    }, true);
  });
  window.addEventListener('paste', function (e) {
    if (!inEdit(e.target)) return;
    e.preventDefault(); e.stopPropagation();
    var text = ((e.clipboardData || window.clipboardData).getData('text/plain') || '').replace(/[ \t]*[\r\n]+[ \t]*/g, ' ');
    document.execCommand('insertText', false, text);
  }, true);
  window.addEventListener('input', function (e) {
    if (inEdit(e.target) && editing.sure) { editing.sure = false; say('Editing text'); }
  }, true);
  window.addEventListener('beforeinput', function (e) {
    if (!inEdit(e.target)) return;
    var kind = e.inputType || '';
    if (kind === 'insertParagraph' || kind === 'insertLineBreak' || kind === 'insertFromDrop' || kind.indexOf('format') === 0) e.preventDefault();
  }, true);
  window.addEventListener('beforeunload', function (e) {
    if (editing && dirty()) { e.preventDefault(); e.returnValue = ''; }
  });
})();
</script>
'''

_ED_MAX_BYTES = 3 * 1024 * 1024
_ED_SKIP_TAGS = frozenset(('script', 'style', 'textarea', 'title', 'noscript', 'template', 'head',
                           'select', 'option', 'svg', 'math', 'iframe', 'object', 'xmp', 'plaintext'))
_ED_VOID_TAGS = frozenset(('area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta',
                           'param', 'source', 'track', 'wbr'))
_ED_WS = ' \t\n\f\r'
_ED_CHARREF = re.compile(r'&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]*;?)')


def _ed_decode(run):
    """A source text run as the browser's DOM holds it: newlines folded, references decoded."""
    return html_mod.unescape(run.replace('\r\n', '\n').replace('\r', '\n'))


def _ed_hash(text):
    return format(zlib.crc32(text.encode('utf-8', 'replace')), 'x')


class _EdScanner(HTMLParser):
    """Finds each text run's [start, end) in the source and the element it sits in.

    A run starts at its first character and ends where the next markup begins;
    nothing is inferred from the parser's own decoding. An element the browser
    would nest differently (an unclosed <p>, text inside <table>) ends up with a
    count or CRC the page does not match, and is simply not offered for editing.
    """

    def __init__(self, src):
        super().__init__(convert_charrefs=False)
        self.line_starts = [0] + [m.end() for m in re.finditer('\n', src)]
        self.elements = []      # one per start tag, in source order
        self.stack = []         # open elements: (tag, index into elements, is-skipped)
        self.skip = 0
        self.run_start = None

    def _off(self):
        line, col = self.getpos()
        return self.line_starts[line - 1] + col

    def _text(self, *_):
        if self.run_start is None:
            self.run_start = self._off()

    def _markup(self, *_, end=None):
        if self.run_start is None:
            return
        start, self.run_start = self.run_start, None
        end = self._off() if end is None else end
        if self.stack and not self.skip and end > start:
            self.elements[self.stack[-1][1]]['runs'].append((start, end))

    def handle_starttag(self, tag, attrs):
        off = self._off()
        self._markup(end=off)
        self.elements.append({'at': off + 1 + len(tag), 'tag': tag,
                              'body': off + len(self.get_starttag_text() or ''), 'runs': []})
        if tag in _ED_VOID_TAGS:
            return
        skip = tag in _ED_SKIP_TAGS
        self.stack.append((tag, len(self.elements) - 1, skip))
        self.skip += skip

    def handle_startendtag(self, tag, attrs):
        # Browsers ignore the slash on a non-void HTML element: <div/> opens a div.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self._markup()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                self.skip -= sum(s for _, _, s in self.stack[i:])
                del self.stack[i:]
                break

    handle_data = handle_entityref = handle_charref = _text
    handle_comment = handle_decl = handle_pi = unknown_decl = _markup


def _ed_scan(src):
    """({element index: [(start, end, text), ...]}, {element index: stamp insert offset}).

    `text` is what the DOM holds for that run. Blank runs are left out here and
    the same nodes are left out on the page, so the n-th entry is the element's
    n-th non-blank direct text node.
    """
    sc = _EdScanner(src)
    sc.feed(src)
    sc.close()
    sc._markup(end=len(src))
    runs, at = {}, {}
    for idx, el in enumerate(sc.elements):
        found = []
        for n, (s, e) in enumerate(el['runs']):
            # The browser drops one newline straight after <pre>, so it is not part of the run.
            if n == 0 and el['tag'] in ('pre', 'listing') and s == el['body']:
                s += 2 if src.startswith('\r\n', s) else 1 if src[s:s + 1] in ('\n', '\r') else 0
            text = _ed_decode(src[s:e])
            if text.strip(_ED_WS):
                found.append((s, e, text))
        if found:
            runs[idx], at[idx] = found, el['at']
    return runs, at


def _ed_stamp_of(idx, found):
    return '%d:%s' % (idx, '.'.join(_ed_hash(text) for _, _, text in found))


def _ed_stamp(raw, abs_path):
    """The served copy of an HTML file with its text mapped for the inline editor.

    None when the file cannot be edited in place: not UTF-8, too big, or no text.
    """
    if len(raw) > _ED_MAX_BYTES:
        return None
    try:
        src = raw.decode('utf-8')
        runs, at = _ed_scan(src)
    except Exception:
        return None
    if not runs:
        return None
    parts, pos = [], 0
    for idx in sorted(runs, key=at.get):
        parts += [src[pos:at[idx]], ' data-lj-t="%s"' % _ed_stamp_of(idx, runs[idx])]
        pos = at[idx]
    parts.append(src[pos:])
    out = ''.join(parts)
    cfg = json.dumps({'path': str(abs_path), 'sha': hashlib.sha256(raw).hexdigest()}).replace('</', '<\\/')
    tail = '<script>window.__ljEd = %s;</script>\n%s' % (cfg, ELEMENT_EDIT_JS)
    i = out.lower().rfind('</body>')
    return out[:i] + tail + out[i:] if i != -1 else out + tail


def _ed_units(run):
    """Split a source run into (source length, decoded text, could-join-what-follows) units."""
    units, i, n = [], 0, len(run)
    while i < n:
        c = run[i]
        if c == '\r':
            unit = (2 if run.startswith('\n', i + 1) else 1, '\n', False)
        elif c == '&':
            m = _ED_CHARREF.match(run, i)
            tok = m.group(0) if m else '&'
            dec = html_mod.unescape(tok)
            # A bare ampersand, or a reference with no semicolon, would swallow
            # whatever is typed straight after it ("&#12" + "3").
            unit = (1, '&', True) if dec == tok else (len(tok), dec, not tok.endswith(';'))
        else:
            unit = (1, c, False)
        units.append(unit)
        i += unit[0]
    return units


def _ed_escape(text, ascii_only):
    out = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    if ascii_only:   # a file that spells every non-ASCII character as a reference keeps doing so
        out = ''.join(c if ord(c) < 128 else '&#%d;' % ord(c) for c in out)
    return out


def _ed_splice(run, old, new, ascii_only):
    """Rewrite a source run that decodes to `old` so that it decodes to `new`.

    Returns (start, end, replacement, final text), offsets relative to the run.
    Only the characters between the first and last difference are replaced, so
    untouched references, indentation and line endings stay byte-for-byte.
    A no-break space the edit introduced becomes a plain space: browsers insert
    them while you type (two spaces in a row, a space at the end of a line).
    """
    units = _ed_units(run)
    if ''.join(u[1] for u in units) != old:     # cannot map it finely; replace the whole run
        if '\xa0' not in old:
            new = new.replace('\xa0', ' ')
        return 0, len(run), _ed_escape(new, ascii_only), new
    lim = min(len(old), len(new))
    p = 0
    while p < lim and old[p] == new[p]:
        p += 1
    q = 0
    while q < lim - p and old[-1 - q] == new[-1 - q]:
        q += 1
    bounds, d, s = [], 0, 0     # (decoded offset, source offset) at each unit boundary
    for size, dec, _ in units:
        bounds.append((d, s))
        d, s = d + len(dec), s + size
    bounds.append((d, s))
    first = max(i for i, b in enumerate(bounds) if b[0] <= p)
    last = min(i for i, b in enumerate(bounds) if b[0] >= len(old) - q)
    if first > last:
        first, last = last, first
    while first > 0 and units[first - 1][2]:
        first -= 1
    d0, d1 = bounds[first][0], bounds[last][0]
    middle = new[d0:len(new) - (len(old) - d1)]
    if '\xa0' not in old[d0:d1]:
        middle = middle.replace('\xa0', ' ')
    return bounds[first][1], bounds[last][1], _ed_escape(middle, ascii_only), old[:d0] + middle + old[d1:]


@app.route('/api/html/edit', methods=['POST'])
def api_html_edit():
    """Apply plain-text edits from the inline editor to an .html file, in place.

    Body: {path, sha, edits: [{t: element index, i: n-th run, old, text}], source?}
    Refuses (409) when the file is not the one the page was served from, or a
    run no longer reads what the editor started from. Before writing, the new
    source is re-scanned and must differ from the old one in exactly the edited
    runs — anything else is a bug here, and the file is left alone.
    """
    data = request.get_json(silent=True) or {}
    try:
        file_path = Path(str(data.get('path') or '')).resolve()
        edits = [(int(e['t']), int(e['i']), str(e['old']),
                  str(e['text']).replace('\r\n', '\n').replace('\r', '\n')) for e in data.get('edits') or []]
    except (KeyError, TypeError, ValueError):
        return jsonify(ok=False, error='Malformed edit.'), 400
    if not file_path.is_relative_to(BASE_DIR.resolve()) or not is_path_allowed(str(file_path), get_visitor()["ring"]):
        return jsonify(ok=False, error='This file is not editable.'), 403
    if file_path.suffix.lower() not in ('.html', '.htm') or not file_path.is_file():
        return jsonify(ok=False, error='This file is not editable.'), 403
    if not edits or len({(t, i) for t, i, _, _ in edits}) != len(edits):
        return jsonify(ok=False, error='Malformed edit.'), 400
    if any('\x00' in text or len(text) > 200000 for _, _, _, text in edits):
        return jsonify(ok=False, error='Malformed edit.'), 400
    try:
        raw = file_path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != data.get('sha'):
            return jsonify(ok=False, conflict=True,
                           error='This file changed on disk after the page loaded. Reload to edit it.'), 409
        src = raw.decode('utf-8')
        runs, _ = _ed_scan(src)
        ascii_only = src.isascii()
        splices, expected = [], {t: [text for _, _, text in found] for t, found in runs.items()}
        finals = []
        for t, i, old, new in edits:
            if t not in runs or not 0 <= i < len(runs[t]) or runs[t][i][2] != old:
                return jsonify(ok=False, conflict=True,
                               error='That text no longer matches the file. Reload to edit it.'), 409
            s, e, _ = runs[t][i]
            a, b, replacement, final = _ed_splice(src[s:e], old, new, ascii_only)
            splices.append((s + a, s + b, replacement))
            expected[t][i] = final
            finals.append(final)
        for a, b, replacement in sorted(splices, reverse=True):
            src = src[:a] + replacement + src[b:]
        expected = {t: kept for t, kept in ((t, [x for x in texts if x.strip(_ED_WS)])
                                            for t, texts in expected.items()) if kept}
        new_runs, _ = _ed_scan(src)
        if {t: [text for _, _, text in found] for t, found in new_runs.items()} != expected:
            print(f'[html-edit] refused: re-scan of {file_path} did not match the edit', file=sys.stderr, flush=True)
            return jsonify(ok=False, error="Couldn't apply that edit safely. Nothing was saved."), 500
        new_raw = src.encode('utf-8')
        atomic_write(file_path, new_raw)
        touched = {t for t, _, _, _ in edits}
        out = dict(ok=True, sha=hashlib.sha256(new_raw).hexdigest(), texts=finals,
                   stamps={str(t): _ed_stamp_of(t, new_runs[t]) if t in new_runs else '' for t in touched})
        if data.get('source'):
            out['source'] = src
        return jsonify(out)
    except UnicodeDecodeError:
        return jsonify(ok=False, error='This file is not UTF-8, so it cannot be edited here.'), 400
    except PermissionError:
        return jsonify(ok=False, error="Couldn't save — this file is read-only."), 403
    except OSError as e:
        return jsonify(ok=False, error="Couldn't save — " + (e.strerror or 'write failed') + '.'), 500


@app.route('/raw/<path:filepath>')
def serve_raw_file(filepath):
    """Serve a file with its native MIME type."""
    p = Path('/' + filepath)
    if not p.exists():
        return Response(f'Not found: {filepath}', status=404)
    resolved = p.resolve()
    try:
        resolved.relative_to(BASE_DIR.resolve())
    except ValueError:
        return Response('Access denied', status=403)
    if not is_path_allowed(str(resolved), get_visitor()["ring"]):
        return Response('Access denied', status=403)
    mime = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
    # Figma-style element comments on served .html pages (serve-time only)
    if p.suffix.lower() in ('.html', '.htm'):
        try:
            # Inline text editing: stamps + its own script, in the served copy only.
            # Not on a download — that copy leaves the explorer.
            stamped = None if request.args.get('download') else _ed_stamp(p.read_bytes(), resolved)
            html = _inject_element_comments(stamped if stamped is not None else p.read_text(errors='replace'), resolved)
            return Response(html, content_type='text/html; charset=utf-8')
        except Exception:
            pass
    headers = {}
    if request.args.get('download'):
        headers['Content-Disposition'] = f'attachment; filename="{p.name}"'
    # send_file(conditional=True) answers Range requests, so <audio>/<video> can seek (2026-09-28)
    resp = send_file(str(p), mimetype=mime, conditional=True)
    resp.headers.update(headers)
    return resp


NOTES_DIR = BASE_DIR / 'notes'


@app.route('/new')
def new_note():
    """docs.new for markdown: create a note in ~/notes and open it in edit mode.

    /new                 -> ~/notes/2026-09-10-1432.md (date + time, always fresh)
    /new?title=Pricing   -> ~/notes/2026-09-10-pricing.md (seeded with '# Pricing')
    A titled note that already exists today is opened, not overwritten — typing
    the same title twice means "back to that note", not "another one".
    """
    NOTES_DIR.mkdir(exist_ok=True)
    today = datetime.now().strftime('%Y-%m-%d')
    title = (request.args.get('title') or '').strip()
    if title:
        slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')[:60] or 'note'
        path = NOTES_DIR / f'{today}-{slug}.md'
        seed = f'# {title}\n\n'
    else:
        stamp = datetime.now().strftime('%Y-%m-%d-%H%M')
        path = NOTES_DIR / f'{stamp}.md'
        n = 2
        while path.exists():
            path = NOTES_DIR / f'{stamp}-{n}.md'
            n += 1
        seed = ''
    if not path.exists():
        atomic_write(path, seed)
    return redirect('/browse' + urllib.parse.quote(str(path)) + '?edit=1')


_NOTE_NAME = re.compile(r'^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md$')


def _is_blank_note(path):
    """A note counts as empty if it holds nothing, or only the '# Title' seed."""
    try:
        text = path.read_text(errors='replace')
    except OSError:
        return False
    lines = [l for l in text.strip().splitlines() if l.strip()]
    return len(lines) == 0 or (len(lines) == 1 and lines[0].startswith('# '))


def _discard_if_blank(path):
    """Delete a /new-created note that never got any content. Scoped to
    ~/notes and the /new filename shape, so nothing hand-placed is touched."""
    path = Path(path).resolve()
    if path.parent != NOTES_DIR.resolve() or not _NOTE_NAME.match(path.name):
        return False
    if path.exists() and _is_blank_note(path):
        path.unlink()
        return True
    return False


@app.route('/api/notes/discard', methods=['POST'])
def discard_note():
    # Called via sendBeacon when the editor is left with nothing in it (tab
    # close, navigation, Turbo visit). The body arrives as text/plain, so
    # don't insist on a JSON content type. No background sweep by design:
    # a note that outlives its tab is a note someone meant to keep.
    data = request.get_json(silent=True, force=True) or {}
    return jsonify(ok=True, deleted=_discard_if_blank(data.get('path', '')))




# ---------------------------------------------------------------------------
# File operations — move and trash. Mutations never leave the home folder, and
# "delete" means the macOS Trash, so a misclick is a Finder drag away from undone.
# ---------------------------------------------------------------------------
# Paths are compared after symlinks are resolved, so the root is resolved too.
_FS_ROOT = Path(os.path.realpath(BASE_DIR))
TRASH_DIR = _FS_ROOT / '.Trash'


def _fs_allowed(real):
    """Ring check for a file operation: the visitor must be allowed to see the path."""
    if not is_path_allowed(str(real), get_visitor()["ring"]):
        raise ValueError(f'{Path(real).name}: not allowed')


def _fs_source(raw):
    """A client-supplied path that exists under home. Symlinks are moved as
    links, never followed, so only the parent is resolved."""
    if not isinstance(raw, str) or not raw:
        raise ValueError('missing path')
    p = Path(raw)
    if not p.is_absolute():
        raise ValueError(f'{raw}: not an absolute path')
    real = Path(os.path.realpath(p.parent)) / p.name
    try:
        real.relative_to(_FS_ROOT)
    except ValueError:
        raise ValueError(f'{p.name}: outside the home folder')
    if real == _FS_ROOT or real == TRASH_DIR:
        raise ValueError(f'refusing to touch {p.name}')
    _fs_allowed(real)
    if not os.path.lexists(real):
        raise ValueError(f'{p.name}: no longer exists')
    return real


def _fs_dest_dir(raw):
    if not isinstance(raw, str) or not raw:
        raise ValueError('missing destination')
    if not os.path.isabs(raw):
        raise ValueError('destination is not an absolute path')
    real = Path(os.path.realpath(raw))
    try:
        real.relative_to(_FS_ROOT)
    except ValueError:
        raise ValueError('destination is outside the home folder')
    if not real.is_dir():
        raise ValueError('destination is not a folder')
    _fs_allowed(real)
    return real


def _uncollide(dest):
    """Finder's rule: a second `notes.md` in the Trash becomes `notes 14.32.05.md`."""
    if not os.path.lexists(dest):
        return dest
    stamp = datetime.now().strftime('%H.%M.%S')
    cand = dest.with_name(f'{dest.stem} {stamp}{dest.suffix}')
    n = 2
    while os.path.lexists(cand):
        cand = dest.with_name(f'{dest.stem} {stamp}-{n}{dest.suffix}')
        n += 1
    return cand


def _fs_err(e):
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return str(e)


@app.route('/api/fs/new', methods=['POST'])
def api_fs_new():
    """Create an empty file in a folder and hand back its path. A bare name
    becomes a markdown file; a name that already exists is returned as-is
    (existing=True) so the client opens it instead of failing."""
    data = request.get_json(silent=True) or {}
    try:
        dest_dir = _fs_dest_dir(data.get('dir'))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    name = (data.get('name') or '').strip()
    if not name or '/' in name or '\x00' in name or name in ('.', '..') or name.startswith('..'):
        return jsonify(ok=False, error='give it a plain file name'), 400
    if '.' not in name:
        name += '.md'
    path = dest_dir / name
    if os.path.lexists(path):
        return jsonify(ok=True, existing=True, path=str(path))
    try:
        atomic_write(path, '')
    except OSError as e:
        return jsonify(ok=False, error=_fs_err(e)), 500
    return jsonify(ok=True, existing=False, path=str(path))


@app.route('/api/fs/trash', methods=['POST'])
def api_fs_trash():
    data = request.get_json(silent=True) or {}
    paths = data.get('paths') or []
    if not paths:
        return jsonify(ok=False, error='nothing selected'), 400
    TRASH_DIR.mkdir(exist_ok=True)
    done, errors = [], []
    for raw in paths:
        try:
            src = _fs_source(raw)
            dest = _uncollide(TRASH_DIR / src.name)
            shutil.move(str(src), str(dest))
            done.append({'path': str(src), 'trashed_as': str(dest)})
        except (ValueError, OSError, shutil.Error) as e:
            errors.append({'path': raw, 'error': _fs_err(e)})
    return jsonify(ok=not errors, done=done, errors=errors)


@app.route('/api/fs/move', methods=['POST'])
def api_fs_move():
    data = request.get_json(silent=True) or {}
    paths = data.get('paths') or []
    if not paths:
        return jsonify(ok=False, error='nothing selected'), 400
    try:
        dest_dir = _fs_dest_dir(data.get('dest'))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    done, errors, skipped = [], [], []
    for raw in paths:
        try:
            src = _fs_source(raw)
            if src.parent == dest_dir:
                skipped.append({'path': str(src), 'reason': 'already here'})
                continue
            if dest_dir == src or str(dest_dir).startswith(str(src) + os.sep):
                raise ValueError(f"{src.name}: can't move a folder into itself")
            target = dest_dir / src.name
            if os.path.lexists(target):
                raise ValueError(f'{src.name}: already exists in {dest_dir.name}')
            shutil.move(str(src), str(target))
            done.append({'path': str(src), 'to': str(target)})
        except (ValueError, OSError, shutil.Error) as e:
            errors.append({'path': raw, 'error': _fs_err(e)})
    return jsonify(ok=not errors, done=done, errors=errors, skipped=skipped, dest=str(dest_dir))


@app.route('/api/fs/dirs')
def api_fs_dirs():
    """Subfolders of one folder, for the move picker. Hidden and vendor dirs stay hidden."""
    raw = request.args.get('path') or str(BASE_DIR)
    if raw == '~' or raw.startswith('~/'):
        raw = str(BASE_DIR) + raw[1:]
    p = Path(os.path.realpath(raw))
    try:
        p.relative_to(_FS_ROOT)
    except ValueError:
        return jsonify(ok=False, error='outside the home folder'), 403
    ring = get_visitor()["ring"]
    if not is_path_allowed(str(p), ring):
        return jsonify(ok=False, error='not allowed'), 403
    if not p.is_dir():
        return jsonify(ok=False, error='not a folder'), 404
    dirs = []
    try:
        for item in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            try:
                if item.is_dir() and is_path_allowed(str(item), ring):
                    dirs.append({'name': item.name, 'path': str(item)})
            except OSError:
                continue
    except PermissionError:
        return jsonify(ok=False, error='permission denied'), 403
    return jsonify(ok=True, path=str(p), home=str(_FS_ROOT),
                   parent=(str(p.parent) if p != _FS_ROOT else None), dirs=dirs)


# ---------------------------------------------------------------------------
# Git — read-only. Branch, drift from upstream, dirty count, last commit, and a
# per-entry status so the listing can mark what changed.
# ---------------------------------------------------------------------------
_GIT_ENV = dict(os.environ, PATH='/opt/homebrew/bin:/usr/local/bin:' + str(Path.home() / '.local/bin') + ':'
                + os.environ.get('PATH', '/usr/bin:/bin'), GIT_TERMINAL_PROMPT='0')


def _git(args, cwd, timeout=3):
    try:
        out = subprocess.run(['git', '-C', str(cwd)] + args, env=_GIT_ENV,
                             capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.rstrip('\n') if out.returncode == 0 else None


def _parse_porcelain_z(raw):
    """`git status --porcelain -z` → {relpath: XY}. Renames carry a second
    NUL-terminated field (the origin), which is consumed and dropped."""
    statuses = {}
    if not raw:
        return statuses
    tokens = raw.split('\0')
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        xy, path = tok[:2], tok[3:]
        statuses[path.rstrip('/')] = xy
        if xy[0] in 'RC':
            i += 1  # origin path
    return statuses


def _git_badge(xy):
    """One letter for the listing. Worktree state wins over index state, since
    that's what the person looking at the file will see."""
    if xy == '??':
        return ('?', 'Untracked')
    x, y = xy[0], xy[1]
    if y == 'M' or x == 'M':
        return ('M', 'Modified')
    if x == 'A':
        return ('A', 'Added')
    if x == 'R':
        return ('R', 'Renamed')
    if x == 'D' or y == 'D':
        return ('D', 'Deleted')
    if xy == 'UU' or 'U' in xy:
        return ('!', 'Conflict')
    return (x.strip() or y.strip() or '·', xy)


def git_info(p):
    """None when p is not inside a repo. Otherwise a dict the listing renders."""
    top = _git(['rev-parse', '--show-toplevel'], p)
    if not top:
        return None
    top = Path(top)
    branch = _git(['symbolic-ref', '--short', 'HEAD'], p)
    detached = branch is None
    if detached:
        branch = _git(['rev-parse', '--short', 'HEAD'], p) or 'HEAD'
    upstream = _git(['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'], p)
    ahead = behind = None
    if upstream:
        lr = _git(['rev-list', '--left-right', '--count', 'HEAD...@{u}'], p)
        if lr and len(lr.split()) == 2:
            ahead, behind = (int(n) for n in lr.split())
    commit = None
    last = _git(['log', '-1', '--format=%h%x1f%s%x1f%cr'], p)
    if last and last.count('\x1f') == 2:
        sha, subject, when = last.split('\x1f')
        commit = {'sha': sha, 'subject': subject, 'when': when}
    statuses = _parse_porcelain_z(_git(['status', '--porcelain', '-z'], top, timeout=6))
    stash_out = _git(['stash', 'list'], top)
    stashes = len(stash_out.splitlines()) if stash_out else 0
    has_remote = bool(_git(['remote'], top))
    try:
        rel_dir = Path(os.path.realpath(p)).relative_to(top)
    except ValueError:
        rel_dir = Path('.')
    return {
        'top': str(top), 'branch': branch, 'detached': detached, 'upstream': upstream,
        'ahead': ahead, 'behind': behind, 'commit': commit,
        'dirty': len(statuses), 'statuses': statuses, 'stashes': stashes, 'has_remote': has_remote,
        'rel_dir': '' if str(rel_dir) == '.' else str(rel_dir),
    }


def _git_entry_badge(info, name):
    """(letter, title) for one listing entry, or None when it's clean."""
    if not info:
        return None
    rel = f"{info['rel_dir']}/{name}" if info['rel_dir'] else name
    xy = info['statuses'].get(rel)
    if xy:
        return _git_badge(xy)
    prefix = rel + '/'
    for path in info['statuses']:
        if path.startswith(prefix):
            return ('·', 'Contains changes')
    return None


_GIT_BRANCH_SVG = ('<svg width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
                   'stroke-width="1.5" stroke-linecap="round"><circle cx="4" cy="3" r="1.6"/>'
                   '<circle cx="4" cy="13" r="1.6"/><circle cx="12" cy="5" r="1.6"/>'
                   '<path d="M4 4.6v6.8M12 6.6c0 3-8 2-8 4.8"/></svg>')


def _git_strip_html(info, p):
    if not info:
        return ''
    esc = lambda s: html_mod.escape(str(s), quote=True)
    dirty = info['dirty']
    up = info['upstream']
    dot_cls = 'dirty' if dirty else 'clean'
    dot_tip = ('Working tree has uncommitted changes' if dirty else 'Working tree clean — everything is committed')
    if info['detached']:
        branch_tip = f'Detached HEAD at {info["branch"]} — not on any branch. Click to check one out.'
    else:
        branch_tip = f'On branch {info["branch"]}. Click to switch branches.'
    branch_html = (f'<button type="button" class="git-branch{" detached" if info["detached"] else ""}" '
                   f'data-tip="{esc(branch_tip)}" data-git="branches">'
                   f'{_GIT_BRANCH_SVG}{esc(info["branch"])}<span class="caret">▾</span></button>')
    drift = ''
    if up and info['ahead'] is not None:
        parts = []
        if info['ahead']:
            n = info['ahead']
            parts.append(f'<span class="git-ahead" data-tip="{n} commit{"s" if n != 1 else ""} here not yet pushed to {esc(up)}">↑{n}</span>')
        if info['behind']:
            n = info['behind']
            parts.append(f'<span class="git-behind" data-tip="{n} commit{"s" if n != 1 else ""} on {esc(up)} not yet pulled">↓{n}</span>')
        drift = ' '.join(parts) if parts else f'<span class="git-synced" data-tip="Same commit as {esc(up)} — nothing to push or pull">synced</span>'
    elif not info['detached']:
        drift = ('<span class="git-synced" data-tip="This branch has no upstream — it isn\'t tracking any remote branch, '
                 'so ahead/behind can\'t be counted">no upstream</span>')
    if dirty:
        changes = (f'<span class="git-changes" data-tip="{dirty} path{"s" if dirty != 1 else ""} changed since the last commit. '
                   f'Rows below carry a badge: M modified, A added, ? untracked, dot = folder with changes inside">{dirty} changed</span>')
    else:
        changes = '<span class="git-changes clean" data-tip="No changes since the last commit">clean</span>'
    stash = ''
    if info['stashes']:
        n = info['stashes']
        stash = f'<span class="sep"></span><span class="git-stash" data-tip="{n} stash{"es" if n != 1 else ""} saved — Pop restores the latest">{n} stashed</span>'
    commit = ''
    if info['commit']:
        c = info['commit']
        commit = (f'<span class="git-commit" data-tip="Last commit {esc(c["sha"])}, {esc(c["when"])}: {esc(c["subject"])}">'
                  f'<code>{esc(c["sha"])}</code> <span class="git-subject">{esc(c["subject"])}</span>'
                  f'<span class="git-when">{esc(c["when"])}</span></span>')
    root = ''
    if info['rel_dir']:
        root = (f'<a class="git-root" href="/browse{esc(info["top"])}" data-tip="Repository root — you are inside {esc(info["rel_dir"])}">'
                f'{esc(Path(info["top"]).name)}/</a>')

    # The buttons spawn a Claude session in the repo: supervisors only, and only
    # where the claude CLI was found. Everyone else gets the read-only strip.
    actions = ''
    if CLAUDE_BIN and _visitor_ring() <= 1:
        actions = ''.join(
            f'<button type="button" class="git-btn" data-intent="{key}" data-tip="{esc(tip)}">{esc(label)}</button>'
            for key, label, tip in INTENTS)
        actions += ('<button type="button" class="git-btn custom" data-intent="custom" '
                'data-tip="Type any git instruction in your own words and an agent will carry it out here">tell it…</button>')
    stash = ''  # stash count still computed; surfaced by the discard/pull agents, not as a button

    return (f'<div class="git-strip" data-top="{esc(info["top"])}">'
            f'<span class="git-dot {dot_cls}" data-tip="{esc(dot_tip)}"></span>{branch_html}'
            f'{"<span class=sep></span>" + drift if drift else ""}'
            f'<span class="sep"></span>{changes}{stash}'
            f'{"<span class=sep></span>" + commit if commit else ""}'
            f'<span class="grow"></span>{root}'
            f'<span class="git-actions">{actions}</span>'
            f'</div><div class="git-out" id="git-out" hidden></div>')


# ---------------------------------------------------------------------------
# Intent buttons — each spawns a Claude session in the repo with a prose
# instruction (intents/<key>.md). The session reports STATUS: SUCCESS, FAILURE
# or NEEDS_INPUT on its last line; NEEDS_INPUT gets a reply box and a --resume.
# ---------------------------------------------------------------------------
INTENTS = [
    ('commit', 'commit', 'Stage everything and commit with a message written from the diff. No push.'),
    ('pr', 'make a PR', 'Commit if needed, push, and open a pull request against the default branch.'),
    ('pull-main', 'pull from main', 'Stash anything uncommitted, switch to main, pull fast-forward.'),
    ('update-main', 'update from main', 'Stay on this branch and merge in the latest main. Asks before resolving real conflicts.'),
    ('discard', 'discard changes', 'Stash every uncommitted change under a "discarded" label. Recoverable, never deleted.'),
]
INTENTS_DIR = Path(__file__).resolve().parent / 'intents'
INTENT_JOBS_DIR = Path.home() / '.cache' / 'file-explorer' / 'git-intents'


def _find_claude_bin():
    """The claude CLI: FILE_EXPLORER_CLAUDE_BIN, else ~/.local/bin/claude, else PATH.
    '' when there is none, and then the git strip offers no intent buttons."""
    for cand in (os.environ.get("FILE_EXPLORER_CLAUDE_BIN", ""), str(Path.home() / '.local/bin/claude'),
                 shutil.which('claude', path=_GIT_ENV['PATH']) or ''):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ''


CLAUDE_BIN = _find_claude_bin()

_INTENT_PREAMBLE = '''You are {name}, working inside the git repository at {top} (currently in {rel}).
Branch: {branch}. Upstream: {upstream}. Uncommitted paths: {dirty}.
Someone on your team pressed the "{label}" button in the file explorer. Do exactly that, in this repo, the way you would if they'd said it to you in Slack.

Rules:
- Work only inside this repository. Never force-push, never rewrite published history, never delete uncommitted work (stash instead).
- If a real decision is needed — something destructive, ambiguous, or a choice only a human should make — stop before doing it, explain the choice in one or two sentences, and end with STATUS: NEEDS_INPUT. You will be resumed with their answer.
- Your final message is shown to them verbatim in the explorer. Keep it short: what you did, in plain words, with anything they need (a commit hash, a PR URL, a stash name) on its own line. No preamble.
- The very last line of your final message must be exactly one of: STATUS: SUCCESS, STATUS: FAILURE, STATUS: NEEDS_INPUT.

Instruction:
{instruction}'''

_intent_jobs = {}            # job_id -> dict
_intent_jobs_guard = threading.Lock()


def _intent_prompt(key, top, rel, instruction=None):
    if key == 'custom':
        label = 'tell it'
        instruction = ('They typed this instruction themselves. Follow it as written; '
                       'if it is unclear, ask rather than guess.\n\n' + instruction)
    else:
        label = next(l for k, l, _ in INTENTS if k == key)
        instruction = (INTENTS_DIR / f'{key}.md').read_text().strip()
    branch = _git(['symbolic-ref', '--short', 'HEAD'], top) or ('detached at ' + (_git(['rev-parse', '--short', 'HEAD'], top) or '?'))
    upstream = _git(['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'], top) or 'none'
    statuses = _parse_porcelain_z(_git(['status', '--porcelain', '-z'], top, timeout=6))
    dirty = ', '.join(sorted(statuses)[:20]) + (' …' if len(statuses) > 20 else '') if statuses else 'none (clean)'
    return _INTENT_PREAMBLE.format(name=ASSISTANT_NAME, top=top, rel=rel or '.', branch=branch, upstream=upstream,
                                   dirty=dirty, label=label, instruction=instruction)


def _intent_event(job, kind, text, **extra):
    ev = dict(kind=kind, text=text, t=round(time.time() - job['started'], 1), **extra)
    job['events'].append(ev)
    try:
        with open(job['log'], 'a') as f:
            f.write(json.dumps(ev) + '\n')
    except OSError:
        pass


_STATUS_RE = re.compile(r'STATUS:\s*(SUCCESS|FAILURE|NEEDS_INPUT)\s*$', re.I | re.M)


def _intent_run(job, prompt, resume=None):
    cmd = [CLAUDE_BIN, '-p', '--dangerously-skip-permissions', '--output-format', 'stream-json', '--verbose']
    if resume:
        cmd += ['--resume', resume]
    cmd.append(prompt)
    env = dict(_GIT_ENV)
    env.pop('CLAUDECODE', None)   # a nested-session guard in the CLI; this is a fresh, unrelated process
    job['state'] = 'running'
    final = ''
    try:
        proc = subprocess.Popen(cmd, cwd=job['top'], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        job['pid'] = proc.pid
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get('type')
            if t == 'system' and ev.get('subtype') == 'init':
                job['session_id'] = ev.get('session_id')
            elif t == 'assistant':
                for block in ev.get('message', {}).get('content', []):
                    if block.get('type') == 'text' and block.get('text', '').strip():
                        _intent_event(job, 'say', block['text'].strip())
                    elif block.get('type') == 'tool_use':
                        inp = block.get('input') or {}
                        if block.get('name') == 'Bash':
                            _intent_event(job, 'cmd', inp.get('command', ''), desc=inp.get('description', ''))
                        else:
                            _intent_event(job, 'tool', block.get('name', ''), desc=str(inp.get('file_path') or inp.get('description') or '')[:120])
            elif t == 'result':
                final = ev.get('result') or ''
                job['session_id'] = ev.get('session_id') or job.get('session_id')
                if ev.get('is_error') or ev.get('subtype') not in (None, 'success'):
                    job['error'] = final or ev.get('subtype')
        proc.wait(timeout=5)
        err = proc.stderr.read().strip()
        if proc.returncode != 0 and not final:
            job['error'] = err[-2000:] or f'claude exited {proc.returncode}'
    except Exception as e:  # noqa
        job['error'] = str(e)

    m = _STATUS_RE.search(final)
    status = m.group(1).upper() if m else ('FAILURE' if job.get('error') else 'UNKNOWN')
    job['final'] = _STATUS_RE.sub('', final).rstrip() if final else (job.get('error') or '')
    job['status'] = status
    job['state'] = 'needs_input' if status == 'NEEDS_INPUT' else 'done'
    job['finished'] = time.time()
    _intent_event(job, 'end', status)


def _intent_start(key, top, rel, instruction=None):
    INTENT_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job_id = datetime.now().strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex[:6]
    if key == 'custom':
        label = instruction if len(instruction) <= 60 else instruction[:57].rstrip() + '…'
    else:
        label = next(l for k, l, _ in INTENTS if k == key)
    job = {'id': job_id, 'intent': key, 'label': label,
           'top': str(top), 'state': 'starting', 'events': [], 'final': '', 'status': None,
           'started': time.time(), 'finished': None, 'session_id': None, 'error': None,
           'log': str(INTENT_JOBS_DIR / f'{job_id}.jsonl')}
    with _intent_jobs_guard:
        _intent_jobs[job_id] = job
    prompt = _intent_prompt(key, top, rel, instruction)
    lock = _repo_lock(str(top))

    def worker(prompt=prompt, resume=None):
        try:
            _intent_run(job, prompt, resume)
        finally:
            lock.release()

    if not lock.acquire(blocking=False):
        return None
    threading.Thread(target=worker, daemon=True).start()
    return job


def _intent_public(job):
    return {k: job[k] for k in ('id', 'intent', 'label', 'top', 'state', 'events', 'final', 'status',
                                'started', 'finished', 'error')}


@app.route('/api/git/intent', methods=['POST'])
def api_git_intent():
    data = request.get_json(silent=True) or {}
    key = data.get('intent')
    instruction = None
    if key == 'custom':
        instruction = (data.get('instruction') or '').strip()
        if not instruction:
            return jsonify(ok=False, error='empty instruction'), 400
        if len(instruction) > 2000:
            return jsonify(ok=False, error='keep it under 2000 characters'), 400
    elif key not in {k for k, _, _ in INTENTS}:
        return jsonify(ok=False, error='unknown intent'), 400
    if not CLAUDE_BIN:
        return jsonify(ok=False, error='the claude CLI was not found (FILE_EXPLORER_CLAUDE_BIN)'), 503
    try:
        top = _git_repo_top(data.get('path'))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    rel = os.path.relpath(os.path.realpath(data.get('path')), top)
    job = _intent_start(key, top, '' if rel == '.' else rel, instruction)
    if job is None:
        return jsonify(ok=False, error='an agent is already working in this repo'), 409
    return jsonify(ok=True, job=_intent_public(job))


@app.route('/api/git/intent/<job_id>')
def api_git_intent_get(job_id):
    job = _intent_jobs.get(job_id)
    if not job:
        return jsonify(ok=False, error='no such job'), 404
    return jsonify(ok=True, job=_intent_public(job))


@app.route('/api/git/intent/<job_id>/reply', methods=['POST'])
def api_git_intent_reply(job_id):
    job = _intent_jobs.get(job_id)
    if not job:
        return jsonify(ok=False, error='no such job'), 404
    if job['state'] != 'needs_input' or not job.get('session_id'):
        return jsonify(ok=False, error='this job is not waiting for input'), 409
    answer = (request.get_json(silent=True) or {}).get('answer', '').strip()
    if not answer:
        return jsonify(ok=False, error='empty reply'), 400
    lock = _repo_lock(job['top'])
    if not lock.acquire(blocking=False):
        return jsonify(ok=False, error='an agent is already working in this repo'), 409
    _intent_event(job, 'reply', answer)
    job['state'] = 'running'
    job['status'] = None
    prompt = (answer + '\n\nContinue. Same rules as before; the last line of your final message '
              'must be STATUS: SUCCESS, STATUS: FAILURE or STATUS: NEEDS_INPUT.')

    def worker():
        try:
            _intent_run(job, prompt, resume=job['session_id'])
        finally:
            lock.release()
    threading.Thread(target=worker, daemon=True).start()
    return jsonify(ok=True, job=_intent_public(job))


@app.route('/api/git/intent/active')
def api_git_intent_active():
    """The most recent job for this repo, if it's running, waiting, or finished in the last 15 minutes —
    so a reload (or a second tab) picks the panel back up."""
    try:
        top = str(_git_repo_top(request.args.get('path')))
    except ValueError:
        return jsonify(ok=True, job=None)
    cutoff = time.time() - 900
    jobs = [j for j in _intent_jobs.values() if j['top'] == top and (j['state'] != 'done' or (j['finished'] or 0) > cutoff)]
    jobs.sort(key=lambda j: j['started'])
    return jsonify(ok=True, job=_intent_public(jobs[-1]) if jobs else None)


# ---------------------------------------------------------------------------
# Branch switching — the one deterministic git write. Everything else on the
# strip goes through an intent (below). A lock per repo so clicks can't race.
# ---------------------------------------------------------------------------
_git_locks = {}
_git_locks_guard = threading.Lock()


def _repo_lock(top):
    with _git_locks_guard:
        return _git_locks.setdefault(top, threading.Lock())


def _git_repo_top(raw):
    """Repo root for a client path, or a ValueError. The path must sit under home."""
    if not raw or not os.path.isabs(raw):
        raise ValueError('not an absolute path')
    p = Path(os.path.realpath(raw))
    try:
        p.relative_to(_FS_ROOT)
    except ValueError:
        raise ValueError('outside the home folder')
    top = _git(['rev-parse', '--show-toplevel'], p)
    if not top:
        raise ValueError('not inside a git repository')
    return Path(top)


@app.route('/api/git/branches')
def api_git_branches():
    try:
        top = _git_repo_top(request.args.get('path'))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    current = _git(['symbolic-ref', '--short', 'HEAD'], top)
    local = (_git(['for-each-ref', '--format=%(refname:short)%09%(committerdate:relative)%09%(upstream:short)',
                   '--sort=-committerdate', 'refs/heads/'], top) or '').splitlines()
    remote = (_git(['for-each-ref', '--format=%(refname:short)%09%(committerdate:relative)',
                    '--sort=-committerdate', 'refs/remotes/'], top) or '').splitlines()
    local_names = set()
    out_local = []
    for line in local:
        parts = line.split('\t')
        out_local.append({'name': parts[0], 'when': parts[1] if len(parts) > 1 else '',
                          'upstream': parts[2] if len(parts) > 2 else ''})
        local_names.add(parts[0])
    out_remote = []
    for line in remote:
        parts = line.split('\t')
        name = parts[0]
        short = name.split('/', 1)[1] if '/' in name else name
        if short == 'HEAD' or short in local_names:
            continue
        out_remote.append({'name': name, 'short': short, 'when': parts[1] if len(parts) > 1 else ''})
    return jsonify(ok=True, current=current, local=out_local, remote=out_remote)


@app.route('/api/git/run', methods=['POST'])
def api_git_run():
    data = request.get_json(silent=True) or {}
    action = data.get('action')
    try:
        top = _git_repo_top(data.get('path'))
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400

    if action == 'checkout':
        branch = (data.get('branch') or '').strip()
        if not branch or branch.startswith('-') or _git(['check-ref-format', '--branch', branch], top) is None:
            return jsonify(ok=False, error='not a valid branch name'), 400
        args = ['checkout', branch]
    else:
        return jsonify(ok=False, error='unknown action'), 400

    lock = _repo_lock(str(top))
    if not lock.acquire(blocking=False):
        return jsonify(ok=False, error='an agent is working in this repo right now'), 409
    try:
        started = time.time()
        try:
            proc = subprocess.run(['git', '-C', str(top)] + args, env=_GIT_ENV,
                                  capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            return jsonify(ok=False, command='git ' + ' '.join(args), error='timed out after 90s'), 504
        output = (proc.stdout + proc.stderr).strip()
        return jsonify(ok=proc.returncode == 0, code=proc.returncode, command='git ' + ' '.join(args),
                       output=output, secs=round(time.time() - started, 1))
    finally:
        lock.release()


# ---- The desk: "<name>'s Mac" ----
# A fixed canvas the height of the window. One sheet of paper lists what changed recently;
# the lamp is lit while a session is live; the batteries are the trust battery. Home (the folder listing) is its own page.
_RECENT_EXT = ('.md', '.html', '.htm', '.pdf', '.mp4', '.mov', '.docx', '.pptx', '.xlsx')
_RECENT_SKIP_PARTS = {'logs', 'log', 'backups', 'archive', '_archive', 'scratch', 'Library', '.claude', 'tmp', 'cache', 'go', 'src'}
_RECENT = {'rows': [], 'at': 0.0}


def _recent_ok(path):
    low = path.lower()
    if not low.endswith(_RECENT_EXT) or '.bak' in low:
        return False
    return not any(part in _RECENT_SKIP_PARTS for part in path.split('/'))


def _recent_scan(root, max_depth):
    """Document files under root, down to max_depth folders, as (mtime, path)."""
    out = []
    protected = _search_protected_dirs()
    base_depth = str(root).count('/')
    for r, dirs, files in os.walk(str(root)):
        dirs[:] = [d for d in dirs if d not in _SEARCH_SKIP_DIRS and d not in _RECENT_SKIP_PARTS and not d.startswith('.')
                   and os.path.join(r, d) not in protected]
        if r.count('/') - base_depth >= max_depth:
            dirs[:] = []
        for f in files:
            if f.startswith('.'):
                continue
            pth = os.path.join(r, f)
            if _recent_ok(pth):
                try:
                    out.append((os.lstat(pth).st_mtime, pth))
                except OSError:
                    pass
    return out


def _recent_refresh():
    # A shallow walk every minute catches what was just written; the full search index
    # (rebuilt every five minutes) adds anything changed deeper down.
    found = _recent_scan(BASE_DIR, 4)
    S = _SEARCH
    if S['ready']:
        cutoff = time.time() - 14 * 86400
        mt, names, dirs, didx, isd = S['mtimes'], S['names'], S['dirs'], S['dir_idx'], S['is_dir']
        for i in range(len(names)):
            if mt[i] > cutoff and not isd[i]:
                pth = os.path.join(dirs[didx[i]], names[i])
                if _recent_ok(pth):
                    found.append((mt[i], pth))
    found.sort(reverse=True)
    # One row per project, not per folder (a session writing a new
    # builds/bNN folder every few minutes filled the whole sheet with one project). A project
    # is the first two folders under home (Projects/some-app, work/some-task); the row shows
    # its newest file and how many more of its files changed in the last day.
    root = str(BASE_DIR)
    day_ago = time.time() - 86400
    groups, order, seen = {}, [], set()
    for m, pth in found:
        if pth in seen:
            continue
        seen.add(pth)
        parts = pth[len(root):].strip('/').split('/')
        key = '/'.join(parts[:2]) if len(parts) > 2 else ('/'.join(parts[:1]) if len(parts) == 2 else pth)
        if key not in groups:
            groups[key] = [m, pth, 0]; order.append(key)
        elif m > day_ago:
            groups[key][2] += 1
    rows = [tuple(groups[k]) for k in order[:12]]
    _RECENT['rows'] = rows
    _RECENT['at'] = time.time()


def _recent_loop():
    while True:
        try:
            _recent_refresh()
        except Exception as ex:
            print(f'[desk] recent scan failed: {ex}', file=sys.stderr)
        time.sleep(60)


threading.Thread(target=_recent_loop, name='desk-recent', daemon=True).start()


def _desk_recent():
    root = str(BASE_DIR)
    ring = _visitor_ring()
    out = []
    for m, pth, more in _RECENT['rows']:
        if len(out) >= 9:
            break
        if not os.path.exists(pth) or not is_path_allowed(pth, ring):
            continue
        where = os.path.dirname(pth)[len(root):].strip('/')
        out.append({'name': os.path.basename(pth), 'where': (where.replace('/', ' / ') or 'home') + (f'  · +{more} more' if more else ''), 'when': smart_date(m), 'path': pth,
                    'fresh': time.time() - m < 120})
    return out


def _desk_live():
    """Sessions written to in the last two minutes."""
    d = CONVERSATIONS_DIR
    cutoff = time.time() - 120
    live = []
    try:
        for f in d.glob('*.jsonl'):
            try:
                if f.stat().st_mtime > cutoff:
                    live.append(f.stem)
            except OSError:
                pass
    except OSError:
        pass
    return live


def _trust_levels():
    out = []
    today = datetime.now().date().isoformat()
    for name in _trust_battery_people():
        try:
            data = json.loads((TRUST_BATTERY_DIR / f'{name}.json').read_text())
        except Exception:
            continue
        charge = float(data.get('current_charge', 0))
        level = ('Propose and wait' if charge < 25 else 'Routine execution' if charge < 50
                 else 'Judgment calls' if charge < 75 else 'Full autonomy')
        delta = ''
        hist = data.get('history') or []
        if hist:
            last = hist[-1]
            d = float(last.get('delta', 0))
            date = str(last.get('date', ''))
            try:
                on = 'today' if date == today else datetime.strptime(date[:10], '%Y-%m-%d').strftime('%-d %b')
            except ValueError:
                on = date
            delta = f'{"+" if d > 0 else "−" if d < 0 else ""}{abs(d):g} {on}'
        out.append({'name': name.capitalize(), 'charge': charge, 'level': level, 'delta': delta,
                    'tone': 'low' if charge < 25 else 'mid' if charge < 50 else 'high'})
    return out


_DESK_LAMP = '''<svg viewBox="0 0 300 160" aria-hidden="true">
  <defs>
    <linearGradient id="dk-brass" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#EBCB98"/><stop offset=".5" stop-color="#B98B52"/><stop offset="1" stop-color="#76532D"/></linearGradient>
    <radialGradient id="dk-shade" cx=".68" cy=".3" r=".8"><stop offset="0" stop-color="#E9C791"/><stop offset=".55" stop-color="#A97B45"/><stop offset="1" stop-color="#5E4124"/></radialGradient>
    <radialGradient id="dk-bulb" cx=".45" cy=".55" r=".6"><stop offset="0" stop-color="#FFFBEA"/><stop offset=".5" stop-color="#FFDE9E"/><stop offset="1" stop-color="#EDA850"/></radialGradient>
    <radialGradient id="dk-halo"><stop offset="0" stop-color="#FFD591" stop-opacity=".55"/><stop offset="1" stop-color="#FFD591" stop-opacity="0"/></radialGradient>
  </defs>
  <circle class="halo" cx="50" cy="110" r="78" fill="url(#dk-halo)"/>
  <circle cx="250" cy="62" r="31" fill="url(#dk-brass)" stroke="#4d351c"/>
  <circle cx="250" cy="62" r="23" fill="none" stroke="#5d4124" stroke-opacity=".55"/>
  <path d="M229 46a27 27 0 0 1 26-11" fill="none" stroke="#fff" stroke-opacity=".4" stroke-width="2" stroke-linecap="round"/>
  <path d="M250 62L152 26" stroke="#6b4c29" stroke-width="8" stroke-linecap="round"/>
  <path d="M250 60L152 24.5" stroke="#E3C08A" stroke-width="2" stroke-linecap="round"/>
  <circle cx="250" cy="62" r="8" fill="#5d4124" stroke="#E3C08A"/>
  <path d="M152 26L74 90" stroke="#6b4c29" stroke-width="7" stroke-linecap="round"/>
  <path d="M151 24.5L73 88.5" stroke="#E3C08A" stroke-width="1.8" stroke-linecap="round"/>
  <circle cx="152" cy="26" r="9" fill="url(#dk-brass)" stroke="#4d351c"/><circle cx="152" cy="26" r="3" fill="#4d351c"/>
  <g transform="rotate(-38 58 102)">
    <rect x="88" y="94" width="22" height="16" rx="5" fill="#7a5a34" stroke="#4d351c"/>
    <ellipse cx="58" cy="102" rx="42" ry="35" fill="url(#dk-shade)" stroke="#4d351c"/>
    <ellipse class="mouth" cx="46" cy="102" rx="27" ry="26"/>
    <ellipse cx="46" cy="102" rx="27" ry="26" fill="none" stroke="#4d351c" stroke-opacity=".7"/>
    <path d="M70 72a40 33 0 0 1 26 20" fill="none" stroke="#fff" stroke-opacity=".45" stroke-width="2.2" stroke-linecap="round"/>
  </g>
</svg>'''
_DESK_PEN = '''<svg class="dk-pen" viewBox="0 0 230 26" aria-hidden="true">
  <defs><linearGradient id="dk-barrel" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#7A3229"/><stop offset=".35" stop-color="#B5574A"/><stop offset=".5" stop-color="#6B2A22"/><stop offset="1" stop-color="#3B1612"/></linearGradient>
  <linearGradient id="dk-gold" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#F3DCA8"/><stop offset=".5" stop-color="#C39A55"/><stop offset="1" stop-color="#7d5b2c"/></linearGradient></defs>
  <path d="M2 13L30 7.5v11z" fill="url(#dk-gold)" stroke="#6b4c29" stroke-width=".6"/><path d="M5 13h18" stroke="#6b4c29" stroke-width=".7"/><circle cx="23" cy="13" r="1.3" fill="#3b2a18"/>
  <path d="M30 6.5h26l4-2.5h88a9 9 0 0 1 0 18H60l-4-2.5H30z" fill="url(#dk-barrel)" stroke="#2a100d" stroke-width=".6"/>
  <rect x="56" y="3.6" width="5" height="18.8" fill="url(#dk-gold)"/><rect x="118" y="3.6" width="3.5" height="18.8" fill="url(#dk-gold)"/>
  <path d="M150 4h62a9 9 0 0 1 0 18h-62z" fill="url(#dk-barrel)" stroke="#2a100d" stroke-width=".6"/>
  <path d="M152 9.5h50a2.2 2.2 0 0 1 0 4.4h-50z" fill="url(#dk-gold)" stroke="#6b4c29" stroke-width=".5"/>
</svg>'''
_DESK_JS = '''<script>
(function () {
  // Rest each handwritten line on its rule: find where the baseline falls, then nudge.
  var sheet = document.querySelector('.dk-sheet');
  if (!sheet) return;
  function probe(el) {
    var m = document.createElement('i'); m.style.cssText = 'display:inline-block;width:0;height:0';
    el.appendChild(m); var r = m.getBoundingClientRect().bottom - el.getBoundingClientRect().top; m.remove(); return r;
  }
  function settle() {
    var base = parseFloat(getComputedStyle(sheet).getPropertyValue('--base'));
    [['.dk-sheet h3 span', '--dy-h'], ['.dk-rows .f', '--dy-f'], ['.dk-rows .t', '--dy-t'], ['.dk-rows .p', '--dy-p']].forEach(function (x) {
      sheet.style.setProperty(x[1], '0px');
      var el = sheet.querySelector(x[0].replace('.dk-sheet ', '')) || document.querySelector(x[0]);
      if (el) sheet.style.setProperty(x[1], (base - probe(el)).toFixed(2) + 'px');
    });
  }
  settle();
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(settle);
  LJ.on(window, 'resize', settle);
})();
</script>'''


def _desk_page():
    esc = html_mod.escape
    who = ASSISTANT_NAME
    supervisor = _visitor_ring() <= 1
    live = _desk_live() if supervisor else []
    working = bool(live)
    say = f'{who} is working' if working else f'{who} is idle'
    n = len(live)
    say2 = (f'{n} live session{"" if n == 1 else "s"}') if working else 'No live session'
    lamp_href = f'/conversations/{live[0]}' if n == 1 else '/conversations'

    recent = _desk_recent()
    if recent:
        rows = ''.join(
            f'<li><a href="/browse{esc(urllib.parse.quote(r["path"]), quote=True)}" title="{esc(r["path"], quote=True)}">'
            f'<span class="f">{esc(r["name"])}</span><span class="t{" fresh" if r["fresh"] else ""}">{esc(r["when"])}</span>'
            f'<span class="p">{esc(r["where"])}</span></a></li>' for r in recent)
    else:
        rows = '<li class="none"><span class="p">Nothing yet. The list fills in a minute after the server starts.</span></li>'

    shelf = ''

    trust = ''
    if True:
        cells = ''
        for t in _trust_levels():
            cells += (f'<a class="dk-cell" href="/trust" title="Trust battery: details">'
                      f'<span class="dk-batt" role="img" aria-label="{t["charge"]:.1f} percent"><span class="well"><span class="fill {t["tone"]}" style="width:{max(t["charge"], 2):.1f}%"></span></span></span>'
                      f'<span class="pct">{t["charge"]:.1f}%</span><span class="day">{esc(t["delta"])}</span>'
                      f'<span class="nm"><b>{esc(t["name"])}</b>{esc(t["level"])}</span></a>')
        if cells:
            trust = f'<section class="dk-trust" aria-label="Trust battery"><p class="dk-cap">Trust battery</p>{cells}</section>'

    content = f'''<section class="dk{'' if working else ' idle'}" aria-label="The desk">
  <div class="dk-scene">
    <div class="dk-pool" aria-hidden="true"></div>
    <a class="dk-lamp" href="{lamp_href}" aria-label="{esc(say)}. {esc(say2)}.">{_DESK_LAMP}</a>
    <div class="dk-say"><b>{esc(say)}</b><span>{esc(say2)}</span></div>
    <section class="dk-sheet" aria-label="Recently changed">
      <h3><span>Recently changed</span></h3>
      <ul class="dk-rows">{rows}</ul>
    </section>
    <div class="dk-gap" aria-hidden="true">{_DESK_PEN}</div>
    <div class="dk-aside">{shelf}{trust}</div>
  </div>
</section>
{_DESK_JS}'''
    return _render_page('Desk', content)


@app.route('/')
def index():
    return _desk_page()


@app.route('/trust')
def serve_trust():
    """The full trust-battery cards: the desk shows the batteries, this page shows the
    reasoning behind the latest change. 404 when no battery files exist."""
    if not _trust_battery_people():
        return Response('No trust battery here. Set FILE_EXPLORER_TRUST_BATTERY_DIR.\n', status=404, mimetype='text/plain')
    content = ('<div class="file-content"><h1 style="font-family:var(--font-prose);font-size:26px;margin:0 0 4px;">Trust battery</h1>'
               '<div style="font-size:12px;color:var(--text-tertiary);margin-bottom:6px;">How much each person trusts ' + html_mod.escape(ASSISTANT_NAME) + ' to act alone: '
               '0&ndash;25 propose and wait, 25&ndash;50 routine execution, 50&ndash;75 judgment calls, 75&ndash;100 full autonomy.</div>'
               + _trust_battery_widget() + '</div>')
    return _render_page('Trust', content)


@app.route('/browse')
@app.route('/browse/<path:filepath>')
def serve_browse(filepath=''):
    visitor = get_visitor()
    file_path = '/' + filepath if filepath else str(BASE_DIR)
    p = Path(file_path)

    if not p.exists():
        return Response(f'Not found: {file_path}', status=404)

    # Security: must be under BASE_DIR
    try:
        p.resolve().relative_to(BASE_DIR.resolve())
    except ValueError:
        return Response('Access denied', status=403)

    # Tailscale identity-based access control
    if not is_path_allowed(str(p), visitor["ring"]):
        return Response('Access denied', status=403)

    if p.is_dir():
        return _serve_directory(p, visitor)
    else:
        return _serve_file(p)


# ---- Folder "modified" = newest change anywhere inside it ----
# A folder's own mtime only moves when something is added, removed or renamed
# directly inside it. Editing README.md in place, or a file three levels down,
# leaves it untouched — a repo read "Sep 15" on a day its files said
# "Oct 3", so it never rose in a modified-sort. The listing now shows the newest
# file mtime found inside each folder.
#
# Skipped by name at any depth: VCS internals, dependencies, caches, and agent
# worktrees (.claude/worktrees is a second working copy — 70,000 entries in
# one repo — and would crowd the real one out of the read).
_ACTIVITY_SKIP_NAMES = {'.git', 'node_modules', 'venv', '.venv', '__pycache__', '.cache', 'tmp', 'worktrees'}
# macOS privacy-protected folders: opendir() on these BLOCKS for a process with
# no grant (measured 2026-10-06 — it never returns). Matched by full path, since
# a repo may have its own Documents/ folder.
_ACTIVITY_SKIP_PATHS = {str(BASE_DIR / n) for n in (
    'Desktop', 'Documents', 'Downloads', 'Movies', 'Music', 'Pictures', 'Library', '.Trash')}
_ACTIVITY_BUDGET = 120000   # entries read per listing, shared out between its folders
_ACTIVITY_DEADLINE = 1.5    # seconds a listing waits before falling back to own mtimes
_ACTIVITY_POOL = None
# The read costs 0.1 to 0.3s per listing, and it used to be paid on every load
# and then thrown away. Each folder's answer is now kept. A listing is drawn from
# what is kept; anything older than _ACTIVITY_FRESH is re-read on the pool after
# the page has gone out, and the page asks again a moment later and corrects any
# date that moved (the listing script in HTML_TEMPLATE, "activity-refresh").
_ACTIVITY_CACHE = {}          # folder path -> (newest mtime, read fully?, when read)
_ACTIVITY_FRESH = 5.0         # seconds an answer is used without a second look
_ACTIVITY_REFRESHING = set()  # listings (parent paths) being re-read right now


def _dir_activity_mtime(path, own_mtime, cap):
    """(newest file mtime under `path`, whether the whole folder was read).

    Breadth-first, so when `cap` cuts the read short it is the deep files that
    go unread. Never returns older than the folder's own mtime.
    """
    newest, seen, queue = own_mtime, 0, [path]
    while queue:
        if seen >= cap:
            return newest, False
        try:
            it = os.scandir(queue.pop(0))
        except OSError:
            continue
        with it:
            for e in it:
                seen += 1
                try:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in _ACTIVITY_SKIP_NAMES and e.path not in _ACTIVITY_SKIP_PATHS:
                            queue.append(e.path)
                    else:
                        m = e.stat(follow_symlinks=False).st_mtime
                        if m > newest:
                            newest = m
                except OSError:
                    pass
    return newest, True


def _fill_dir_activity(entries):
    """Give each folder entry the mtime of its newest inner change, in place.

    Sets e['partial'] on a folder too big to read fully (its date is a floor).
    Returns (unread, refreshing): how many folders have never been read and did
    not fit in the deadline (they keep their own mtime for this response), and
    whether older answers are being re-read behind this response.

    One listing is one task on a small pool, read one folder at a time: eight
    threads statting at once were slower than one (the GIL), and a queue of
    700 per-folder tasks made every later listing wait behind it. The pool is
    there so a read that hangs costs a pool thread, never a request thread.
    """
    global _ACTIVITY_POOL
    todo = [e for e in entries
            if e['is_dir'] and e['path'] not in _ACTIVITY_SKIP_PATHS and not os.path.islink(e['path'])]
    if not todo:
        return 0, False
    if _ACTIVITY_POOL is None:
        from concurrent.futures import ThreadPoolExecutor
        _ACTIVITY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix='dir-activity')
    if len(_ACTIVITY_CACHE) > 50000:
        _ACTIVITY_CACHE.clear()
    # Most recently touched first, so if the deadline cuts in it cuts the oldest.
    todo.sort(key=lambda e: e['mtime'], reverse=True)
    cap = max(200, min(6000, _ACTIVITY_BUDGET // len(todo)))
    now = time.time()

    def read(folders, stop=None):
        for path, own_mtime in folders:
            if stop is not None and stop.is_set():
                return
            newest, complete = _dir_activity_mtime(path, own_mtime, cap)
            _ACTIVITY_CACHE[path] = (newest, complete, time.time())

    # Never read: wait for these, up to the deadline.
    new = [(e['path'], e['mtime']) for e in todo if e['path'] not in _ACTIVITY_CACHE]
    # Read a while ago: use what is kept, and look again behind the response.
    old = [(e['path'], e['mtime']) for e in todo
           if e['path'] in _ACTIVITY_CACHE and now - _ACTIVITY_CACHE[e['path']][2] > _ACTIVITY_FRESH]
    listing = os.path.dirname(todo[0]['path'])

    if new:
        stop = threading.Event()
        future = _ACTIVITY_POOL.submit(read, new, stop)
        try:
            future.result(timeout=_ACTIVITY_DEADLINE)
        except Exception:
            stop.set()
    if old and listing not in _ACTIVITY_REFRESHING:
        _ACTIVITY_REFRESHING.add(listing)

        def refresh():
            try:
                read(old)
            finally:
                _ACTIVITY_REFRESHING.discard(listing)
        _ACTIVITY_POOL.submit(refresh)

    unread = 0
    for e in todo:
        hit = _ACTIVITY_CACHE.get(e['path'])
        if hit is None:
            unread += 1
            continue
        # Something added straight into the folder since the read moves its own mtime.
        e['mtime'] = max(hit[0], e['mtime'])
        e['partial'] = not hit[1]
    if unread:
        print(f'[dir-activity] deadline: {unread} of {len(todo)} folders unread under {listing}',
              file=sys.stderr, flush=True)
    return unread, bool(old)


def _serve_directory(p, visitor=None):
    visitor = visitor or get_visitor()
    ring = visitor["ring"]
    entries = []
    try:
        for item in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            # Show everything, dotfiles included, except what this visitor's ring hides.
            if not is_path_allowed(str(item), ring):
                continue
            try:
                stat = item.stat()
                entries.append({
                    'name': item.name,
                    'is_dir': item.is_dir(),
                    'size': stat.st_size if not item.is_dir() else 0,
                    'mtime': stat.st_mtime,
                    'path': str(item),
                })
            except (PermissionError, OSError):
                continue
    except PermissionError:
        return Response('Permission denied', status=403)

    # Check if this is the diary folder
    is_diary = str(p).rstrip('/').endswith('/diary')

    git = git_info(p)

    # Hidden entries fold into one line at the end: they stay
    # one click away (dotfiles stay reachable) but no longer
    # open every listing. The choice is a cookie so it holds across folders.
    show_hidden = request.cookies.get('fe_hidden') == '1'
    hidden_count = sum(1 for e in entries if e['name'].startswith('.'))
    if not show_hidden:
        entries = [e for e in entries if not e['name'].startswith('.')]

    # A 40,000-entry directory renders a table the browser chokes on. Show the
    # first page and let the reader ask for the rest.
    total_entries = len(entries)
    truncated = total_entries > 1000 and not request.args.get('all')
    if truncated:
        entries = entries[:1000]

    unread_dirs, rereading = _fill_dir_activity(entries)

    rows = []
    for e in entries:
        icon = FILE_TYPE_SVGS.get('_folder', '') if e['is_dir'] else _file_icon_svg(e['name'])
        size = "" if e['is_dir'] else human_size(e['size'])
        date = smart_date(e['mtime'])
        # A folder too big to read fully: the date is the newest change found, not a promise.
        partial_tip = ''
        if e.get('partial'):
            date += '<span class="date-floor">+</span>'
            partial_tip = ' data-tip="Newest change found. This folder is too big to read fully, so something deeper may be newer."'

        # Diary special treatment: show human-readable dates
        display_name = e['name']
        extra_class = ''
        if is_diary and re.match(r'^\d{4}-\d{2}-\d{2}\.md$', e['name']):
            try:
                dt = datetime.strptime(e['name'][:10], '%Y-%m-%d')
                display_name = dt.strftime('%A, %B %-d, %Y')
                extra_class = ' diary-date'
            except ValueError:
                pass

        name_html = f'<a href="/browse{e["path"]}" class="{extra_class}">{display_name}</a>'
        badge = _git_entry_badge(git, e['name'])
        if badge:
            letter, title = badge
            cls = {'?': 'U', '·': 'dot', '!': 'X'}.get(letter, letter)
            tip = {'?': 'Untracked — new file git does not know about yet', 'M': 'Modified since the last commit',
                   'A': 'Added — staged, not yet committed', 'D': 'Deleted', 'R': 'Renamed',
                   '!': 'Merge conflict', '·': 'Folder contains uncommitted changes'}.get(letter, title)
            name_html += (f'<span class="git-badge git-{cls}" data-tip="{html_mod.escape(tip, quote=True)}" '
                          f'aria-label="{html_mod.escape(title, quote=True)}">{html_mod.escape(letter)}</span>')
        name_attr = html_mod.escape(e['name'], quote=True)
        path_attr = html_mod.escape(e['path'], quote=True)
        rows.append(f'''<tr data-name="{name_attr}" data-path="{path_attr}" data-size="{e['size']}" data-mtime="{e['mtime']}" data-isdir="{1 if e['is_dir'] else 0}">
            <td class="sel"><button type="button" class="chk" aria-label="Select {name_attr}" tabindex="-1"></button></td>
            <td><div class="name"><span class="icon">{icon}</span>{name_html}</div></td>
            <td class="size">{size}</td>
            <td class="date"{partial_tip}>{date}</td>
        </tr>''')

    if truncated:
        rows.append(
            '<tr data-name="" data-size="0" data-mtime="0" data-isdir="0">'
            f'<td colspan="4" style="font-family:var(--font-mono); font-size:12px; '
            f'color:var(--text-tertiary); padding:12px 0;">Showing 1,000 of '
            f'{total_entries:,} &mdash; showing all may be slow. '
            f'<a href="?all=1">Show all</a></td></tr>'
        )

    hero_html = ''    # the trust cards live on the desk (/) and on /trust

    # Slim filter/sort control row — only for directories with 8+ entries
    controls_html = ''
    if len(entries) >= 8:
        controls_html = (
            '<div class="listing-controls" data-dirkey="' + html_mod.escape(str(p), quote=True) + '">'
            '<input class="listing-filter" type="text" placeholder="filter…" '
            'spellcheck="false" autocomplete="off">'
            '<div class="listing-sort">'
            '<button class="sort-btn" data-key="name">name</button>'
            '<button class="sort-btn" data-key="size">size</button>'
            '<button class="sort-btn" data-key="modified">modified</button>'
            '<span class="listing-count"></span>'
            '</div>'
            '</div>'
        )

    # Say so when folder dates are not final — a quiet wrong date is worse than a slow one.
    if unread_dirs:
        controls_html += (
            f'<div class="listing-note">{unread_dirs:,} folder{"s" if unread_dirs != 1 else ""} '
            f'still being read, so {"their dates are" if unread_dirs != 1 else "its date is"} '
            f'not final. <a href="">Reload</a></div>')

    fs_chrome = FS_CHROME_HTML
    new_btn = ('<div class="listing-actions"><button type="button" class="fs-new-btn" id="fs-new-open" '
               'title="New file here (n)">+ New file</button></div>') if fs_chrome else ''
    hidden_note = ''
    if hidden_count:
        flip = "document.cookie='fe_hidden=" + ('0' if show_hidden else '1') + ";path=/;max-age=31536000';location.reload();return false;"
        label = f'{hidden_count} hidden item{"" if hidden_count == 1 else "s"}'
        hidden_note = (f'<div class="listing-hidden">{label} {"shown" if show_hidden else ""} '
                       f'<a href="#" onclick="{flip}">{"hide" if show_hidden else "show"}</a></div>')
    # Folder dates on this page may move: the listing script checks back for them.
    recheck = ' data-activity-refresh="1"' if (unread_dirs or rereading) else ''
    content = f'''{hero_html}<div class="listing" data-dir="{html_mod.escape(str(p), quote=True)}"{recheck}>{_git_strip_html(git, p)}{new_btn}{controls_html}<table>
        <tbody>{"".join(rows)}</tbody>
    </table>{hidden_note}</div>{fs_chrome}'''

    return _render_page(str(p), content)


# The selection bar and the two dialogs. Static markup; the JS in the template
# wires them up. Only directory pages carry it.
FS_CHROME_HTML = '''
<div class="fs-bar" id="fs-bar" aria-hidden="true">
  <span class="fs-bar-count" id="fs-bar-count"></span>
  <button type="button" class="fs-bar-btn" data-act="move">Move…</button>
  <button type="button" class="fs-bar-btn danger" data-act="trash">Trash</button>
  <button type="button" class="fs-bar-x" data-act="clear" title="Clear selection (Esc)">✕</button>
</div>
<div class="kb-overlay fs-modal" id="fs-move" role="dialog" aria-modal="true">
  <div class="kb-overlay-panel fs-panel">
    <h3 class="kb-overlay-title">Move <span id="fs-move-what"></span></h3>
    <div class="fs-picker">
      <input id="fs-move-path" class="fs-picker-path" spellcheck="false" autocomplete="off" placeholder="/path/to/folder">
      <ul class="fs-picker-list" id="fs-move-list"></ul>
    </div>
    <div class="fs-modal-actions">
      <span class="fs-modal-status" id="fs-move-status"></span>
      <button type="button" class="btn-cancel" data-close>Cancel</button>
      <button type="button" class="btn-save" id="fs-move-go">Move here</button>
    </div>
  </div>
</div>
<div class="kb-overlay fs-modal" id="fs-new" role="dialog" aria-modal="true">
  <div class="kb-overlay-panel fs-panel">
    <h3 class="kb-overlay-title">New file in <span id="fs-new-where"></span></h3>
    <input id="fs-new-name" class="fs-picker-path fs-new-input" spellcheck="false" autocomplete="off" placeholder="plan.md">
    <p class="fs-hint">No extension means .md. Opens in the editor.</p>
    <div class="fs-modal-actions">
      <span class="fs-modal-status" id="fs-new-status"></span>
      <button type="button" class="btn-cancel" data-close>Cancel</button>
      <button type="button" class="btn-save" id="fs-new-go">Create</button>
    </div>
  </div>
</div>
<div class="kb-overlay fs-modal" id="fs-trash" role="dialog" aria-modal="true">
  <div class="kb-overlay-panel fs-panel">
    <h3 class="kb-overlay-title">Move to Trash</h3>
    <ul class="fs-names" id="fs-trash-names"></ul>
    <p class="fs-hint">Goes to the Mac's Trash, so it can be put back from Finder.</p>
    <div class="fs-modal-actions">
      <span class="fs-modal-status" id="fs-trash-status"></span>
      <button type="button" class="btn-cancel" data-close>Cancel</button>
      <button type="button" class="btn-save danger" id="fs-trash-go">Move to Trash</button>
    </div>
  </div>
</div>
'''


# CodeMirror 5 mode per extension — only modes whose scripts the template loads.
CM_MODES = {
    '.md': 'markdown', '.markdown': 'markdown',
    '.py': 'python',
    '.js': 'javascript', '.jsx': 'javascript', '.ts': 'javascript', '.tsx': 'javascript',
    '.json': 'application/json',
    '.html': 'htmlmixed', '.htm': 'htmlmixed', '.erb': 'htmlmixed',
    '.xml': 'xml', '.svg': 'xml',
    '.css': 'css',
    '.yml': 'yaml', '.yaml': 'yaml',
    '.sh': 'shell', '.bash': 'shell', '.zsh': 'shell', '.env': 'shell',
}


def _download_button(p):
    """An <a> styled as a button. /raw honours ?download=1 with a
    Content-Disposition: attachment, so this works for any file type."""
    raw_url = '/raw' + urllib.parse.quote(str(p))
    return (f'<a class="btn-download" href="{raw_url}?download=1" download="{html_mod.escape(p.name, quote=True)}"'
            f' title="Download {html_mod.escape(p.name, quote=True)}">Download</a>')


def _text_stats(text):
    """`412 lines · 20,431 characters` for the file header. Lines are counted
    the way an editor shows them: a final newline does not start a new line."""
    lines = 0 if not text else text.count('\n') + (0 if text.endswith('\n') else 1)
    chars = len(text)
    return (f'{lines:,} line{"" if lines == 1 else "s"} &middot; '
            f'{chars:,} character{"" if chars == 1 else "s"} &middot; '
            f'~{_fmt_token_estimate(_estimate_tokens(text))} tokens')


# Claude token estimate for the file header. Fitted on 17
# files counted with the real tokenizer (claude-opus-5-5, via claude -p usage):
# mean error 6% leave-one-out; a flat chars/4 was 32% low. Letters are cheap,
# punctuation, digits and non-ASCII are not. Data and fit:
# ~/work/2026-11-19-token-calib/. Keep in step with estimateTokens() in the page.
def _estimate_tokens(text):
    non_letters = len(re.sub(r'[\sA-Za-z]+', '', text))
    return round(0.3108 * len(text) + 0.5498 * non_letters)


def _fmt_token_estimate(n):
    if n < 1000:
        return f'{round(n, -1) if n >= 100 else n:,}'
    if n < 100_000:
        return f'{n / 1000:.1f}k'.replace('.0k', 'k')
    if n < 1_000_000:
        return f'{round(n / 1000)}k'
    return f'{n / 1_000_000:.1f}M'.replace('.0M', 'M')


def _edit_chrome(p, ext):
    """The Edit button and the hidden CodeMirror pane.

    Identical markup for markdown and code files — the only difference is the
    mode the editor boots in, which rides along on #cm-editor.
    """
    mode = CM_MODES.get(ext, 'text/plain')
    button = (_download_button(p) +
              f'<button id="btn-edit" class="btn-edit" data-path="{html_mod.escape(str(p))}"'
              f' data-mtime="{p.stat().st_mtime}">Edit</button>')
    area = f'''<div id="edit-area" style="display:none;">
                <div class="edit-bar" style="margin-bottom:12px; justify-content:flex-end;">
                    <span id="conflict-warning" style="display:none; align-items:center; gap:10px; margin-right:auto; font-family:'JetBrains Mono',monospace; font-size:12px; color:#BF616A;">
                        <span>File changed on disk.</span>
                        <button id="btn-overwrite" type="button" style="background:none; border:none; color:#BF616A; font-family:'JetBrains Mono',monospace; font-size:12px; text-decoration:underline; cursor:pointer; padding:0;">Overwrite anyway</button>
                        <button id="btn-reload" type="button" style="background:none; border:none; color:#BF616A; font-family:'JetBrains Mono',monospace; font-size:12px; text-decoration:underline; cursor:pointer; padding:0;">Reload file</button>
                    </span>
                    <span id="save-status" class="save-status"></span>
                    <button id="btn-cancel" class="btn-cancel">Cancel</button>
                    <button id="btn-save" class="btn-save">Save</button>
                </div>
                <div id="cm-editor" data-mode="{html_mod.escape(mode, quote=True)}"></div>
            </div>'''
    return button, area


def _wants_document():
    """True for a real navigation, false for a subresource fetch.

    Markdown embeds relative images, so `![](photo.png)` on a /browse page asks
    this same URL for BYTES. Only a top-level visit gets the chrome page.
    """
    dest = request.headers.get('Sec-Fetch-Dest')
    if dest:
        return dest == 'document'
    return 'text/html' in (request.headers.get('Accept') or '')


def _media_page(p, preview_html):
    """A real page for a file the explorer can't show inline: name, size, when,
    and a download link. Better than a browser dropping a file in Downloads."""
    raw_url = '/raw' + urllib.parse.quote(str(p))
    stat = p.stat()
    return f'''<div class="file-content">
        <div class="filename">{html_mod.escape(p.name)} &middot; {human_size(stat.st_size)} &middot; {smart_date(stat.st_mtime)}</div>
        {preview_html}
        <div style="margin-top:18px; font-family:var(--font-mono); font-size:12px;">
            <a href="{raw_url}?download=1" download>Download</a>
        </div>
    </div>'''


def _serve_file(p):
    ext = p.suffix.lower()

    # PDFs render inline in the browser's own viewer; leave them raw.
    if ext == '.pdf':
        mime = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
        return Response(p.read_bytes(), content_type=mime)

    if ext in ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'):
        if _wants_document():
            raw_url = '/raw' + urllib.parse.quote(str(p))
            preview = (f'<div style="margin-top:14px; text-align:center;">'
                       f'<img src="{raw_url}" alt="{html_mod.escape(p.name, quote=True)}"'
                       f' style="max-width:100%; border-radius:6px;"></div>')
            return _render_page(str(p), _media_page(p, preview))
        mime = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
        return Response(p.read_bytes(), content_type=mime)

    # For text files, render in the explorer
    if ext in TEXT_EXTENSIONS or ext == '' or ext == '.htm':
        try:
            text = p.read_text(errors='replace')
        except Exception as e:
            return Response(str(e), status=500)

        # For <script type="text/plain">, content is raw text (browser won't decode entities),
        # so we use the original text, only escaping </script> to prevent tag closure.
        # A raw `</script` would end the tag early, so one backslash is added after
        # `<` plus any backslashes already there; the page removes exactly one
        # (decodeRawScripts). Reversible, so the editor saves the file unchanged.
        # The old `<\\/script>` replace was not, and Save wrote the backslash in.
        raw_for_script = re.sub(r'<(\\*)/(script)', lambda m: '<' + m.group(1) + '\\/' + m.group(2),
                                text, flags=re.I)

        if ext == '.md':
            escaped = html_mod.escape(text)
            edit_button, edit_area = _edit_chrome(p, ext)
            content = f'''<div class="file-content" data-file-path="{html_mod.escape(str(p))}">
                <div class="edit-bar">
                    <span class="filename" style="margin-bottom:0; padding-bottom:0; border-bottom:none;">{p.name} &middot; <span id="file-stats" title="Tokens are estimated for Claude (typically within 10%)">{_text_stats(text)}</span></span>
                    <span id="comment-badge" class="comment-badge" style="display:none;"></span>
                    {edit_button}
                </div>
                <script id="markdown-raw" type="text/plain">{raw_for_script}</script>
                <div class="md-page">
                    <div id="markdown-rendered" class="markdown-body"></div>
                    {edit_area}
                    <aside id="comment-rail" class="comment-rail"></aside>
                </div>
            </div>'''
        elif ext in ('.html', '.htm'):
            lang = lang_for_ext('.html')
            escaped = html_mod.escape(text)
            raw_url = '/raw' + urllib.parse.quote(str(p))
            parent = p.parent
            content = f'''<div class="htmlfull">
                <div class="htmlfull-bar">
                    <a class="back" href="/browse{html_mod.escape(urllib.parse.quote(str(parent)), quote=True)}" title="Back to the folder">&lsaquo; {html_mod.escape(parent.name or '/')}</a>
                    <span class="name" title="{html_mod.escape(str(p), quote=True)}">{html_mod.escape(p.name)}</span>
                    <span class="tools">
                        <button type="button" id="btn-ec" title="Comment on an element of this page">Comment</button>
                        <button type="button" id="btn-code" title="Show the source">Code</button>
                        {_download_button(p)}
                    </span>
                </div>
                <iframe id="html-frame" src="{html_mod.escape(raw_url, quote=True)}"></iframe>
                <div id="html-code-view" style="display:none;"><div class="code-body"><pre><code class="language-{lang}">{escaped}</code></pre></div></div>
            </div>
            <script>
            (function () {{
                var frame = document.getElementById('html-frame'), code = document.getElementById('html-code-view');
                var btnCode = document.getElementById('btn-code'), btnEc = document.getElementById('btn-ec');
                btnCode.addEventListener('click', function () {{
                    var showCode = code.style.display === 'none';
                    code.style.display = showCode ? '' : 'none'; frame.style.display = showCode ? 'none' : '';
                    btnCode.textContent = showCode ? 'Page' : 'Code'; btnCode.classList.toggle('on', showCode);
                    btnEc.style.display = showCode ? 'none' : '';
                    if (showCode && typeof hljs !== 'undefined') hljs.highlightAll();
                }});
                // The page's own comment pill (injected by /raw) stays the single source of truth;
                // the bar button drives it and mirrors its state.
                function pill() {{ try {{ return frame.contentDocument.getElementById('lj-ec-toggle'); }} catch (e) {{ return null; }} }}
                function adopt() {{
                    var t = pill(); if (!t) return false;
                    t.style.setProperty('display', 'none', 'important');
                    new MutationObserver(function () {{ btnEc.classList.toggle('on', t.classList.contains('on')); }}).observe(t, {{ attributes: true, attributeFilter: ['class'] }});
                    return true;
                }}
                frame.addEventListener('load', function () {{ var n = 0; (function wait() {{ if (!adopt() && n++ < 40) setTimeout(wait, 100); }})(); }});
                btnEc.addEventListener('click', function () {{ var t = pill(); if (t) t.click(); }});
            }})();
            </script>'''
        else:
            lang = lang_for_ext(ext)
            escaped = html_mod.escape(text)
            edit_button, edit_area = _edit_chrome(p, ext)
            content = f'''<div class="file-content">
                <div class="edit-bar">
                    <span class="filename" style="margin-bottom:0; padding-bottom:0; border-bottom:none;">{p.name} &middot; <span id="file-stats" title="Tokens are estimated for Claude (typically within 10%)">{_text_stats(text)}</span></span>
                    {edit_button}
                </div>
                <script id="code-raw" type="text/plain">{raw_for_script}</script>
                <div id="code-view" class="code-body"><pre><code class="language-{lang}">{escaped}</code></pre></div>
                {edit_area}
            </div>'''

        return _render_page(str(p), content)

    # Video and audio play in the browser's own player. /raw answers
    # Range requests, so seeking works.
    if ext in ('.mp4', '.m4v', '.mov', '.webm', '.mp3', '.m4a', '.wav', '.ogg', '.aac', '.flac'):
        if _wants_document():
            raw_url = html_mod.escape('/raw' + urllib.parse.quote(str(p)), quote=True)
            tag = 'video' if ext in ('.mp4', '.m4v', '.mov', '.webm') else 'audio'
            player = f'<div class="media-player"><{tag} controls preload="metadata" src="{raw_url}"></{tag}></div>'
            return _render_page(str(p), _media_page(p, player))
        mime = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
        return send_file(str(p), mimetype=mime, conditional=True)

    # Everything else: a page about the file, with a download link. Handing the
    # browser an attachment mid-browse just drops a mystery file in Downloads.
    if _wants_document():
        return _render_page(str(p), _media_page(p, ''))
    mime = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
    return Response(
        p.read_bytes(),
        content_type=mime,
        headers={'Content-Disposition': f'attachment; filename="{p.name}"'}
    )


# ============================================================
# ENTRY POINT
# ============================================================

if __name__ == '__main__':
    from waitress import serve
    print(f"File Explorer running on port {PORT}")
    print(f"  Base directory: {BASE_DIR}")
    if TASK_PREFIXES:
        print(f"  Monitoring tasks: {', '.join(TASK_PREFIXES)}")
    serve(app, host="0.0.0.0", port=PORT, threads=8)
