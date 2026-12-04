"""Pick which Claude subscription new sessions run on.

Accounts live in ~/.config/claude-tokens/accounts.json (CLAUDE_ACCOUNTS_DIR
moves the folder), in order of preference:

    {"threshold": 0.95,
     "accounts": [{"email": "first@example.com",  "token_file": "first.token"},
                  {"email": "second@example.com", "token_file": "second.token"}]}

Each token file sits in the same folder and holds a token made by
`claude setup-token` (chmod 600). "email" is only a label. The first account
under the threshold on both the 5-hour and weekly limits wins. With no
accounts.json nothing is picked and claude uses the machine's own /login.

Usage comes from the response headers of a one-token request per account
(setup-token tokens lack the scope for /api/oauth/usage). Results are cached
in status.json for CACHE_TTL so spawns don't probe every time.

    python claude_accounts.py status   # probe now, print a table
    python claude_accounts.py token    # print the picked token (for shell wrappers)
    python claude_accounts.py email    # print the picked account
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TOKEN_DIR = os.path.expanduser(
    os.environ.get("CLAUDE_ACCOUNTS_DIR") or "~/.config/claude-tokens")
CONFIG_PATH = os.path.join(TOKEN_DIR, "accounts.json")
STATUS_PATH = os.path.join(TOKEN_DIR, "status.json")
CACHE_TTL = 300  # seconds
# The model the one-token probe asks for. Some models have a weekly bucket of
# their own (7d_oi) that only shows on a request to that model, next to the
# overall one; if most of your sessions run on such a model, name it so the
# pick sees the bucket that actually binds. CLAUDE_ACCOUNTS_PROBE_MODEL wins,
# then "probe_model" in accounts.json (which scheduled jobs see too, unlike
# the bot's .env), then this small default.
PROBE_MODEL = "claude-haiku-4-5-20251001"

_lock = threading.Lock()


def _load_config() -> dict | None:
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _token(account: dict) -> str:
    with open(os.path.join(TOKEN_DIR, account["token_file"])) as f:
        return f.read().strip()


def _probe_model(config: dict | None) -> str:
    return (os.environ.get("CLAUDE_ACCOUNTS_PROBE_MODEL")
            or (config or {}).get("probe_model") or PROBE_MODEL)


def probe(account: dict, model: str = "") -> dict:
    """Send a one-token request and read the account's usage headers."""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps({
            "model": model or _probe_model(None),
            "max_tokens": 1,
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "messages": [{"role": "user", "content": "ok"}],
        }).encode(),
        headers={
            "Authorization": f"Bearer {_token(account)}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            headers, code = resp.headers, resp.status
    except urllib.error.HTTPError as e:  # 429 still carries the usage headers
        headers, code = e.headers, e.code
    except Exception as e:
        return {"email": account["email"], "error": str(e)[:200]}

    def h(name):
        return headers.get(f"anthropic-ratelimit-unified-{name}")

    if h("status") is None or h("7d-utilization") is None:
        return {"email": account["email"], "error": f"HTTP {code}, no usage headers"}
    status = h("status")  # "allowed", "allowed_warning" or "rejected"
    return {
        "email": account["email"],
        "status": "allowed" if status.startswith("allowed") else status,
        "5h": float(h("5h-utilization") or 0),  # no longer sent; kept if it returns
        "7d": max(float(h("7d-utilization") or 0), float(h("7d_oi-utilization") or 0)),
        "5h_reset": int(h("5h-reset") or 0),
        "7d_reset": int(h("reset") or h("7d-reset") or 0),  # reset of the binding bucket
    }


def refresh() -> list[dict]:
    config = _load_config() or {"accounts": []}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda a: probe(a, _probe_model(config)), config["accounts"]))
    # The cache is an optimisation. A failed write (a full disk, say) must
    # not stop pick() from returning a token, or sessions fall back to the
    # machine's /login, which expires.
    tmp = STATUS_PATH + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump({"checked_at": time.time(), "accounts": results}, f, indent=2)
        os.replace(tmp, STATUS_PATH)
    except OSError as e:
        print(f"claude_accounts: status cache not written: {e}", file=sys.stderr)
    return results


def _cached_status(force: bool) -> list[dict]:
    if not force:
        try:
            with open(STATUS_PATH) as f:
                cached = json.load(f)
            if time.time() - cached["checked_at"] < CACHE_TTL:
                return cached["accounts"]
        except (OSError, ValueError, KeyError):
            pass
    return refresh()


def pick(force: bool = False) -> dict | None:
    """The account new sessions should use, with its token.

    None when no accounts.json exists: callers then leave auth to the
    machine's /login, which is how things worked before this module.
    """
    config = _load_config()
    if not config or not config.get("accounts"):
        return None
    threshold = config.get("threshold", 0.95)
    with _lock:
        status = {s["email"]: s for s in _cached_status(force)}

    def rank(item):
        index, account = item
        s = status.get(account["email"], {})
        if "error" in s or not s:
            return (1, index)                           # unknown: after healthy ones
        if s["status"] == "allowed" and max(s["5h"], s["7d"]) < threshold:
            return (0, index)                           # healthy: preference order
        if s["status"] == "allowed":
            return (2, max(s["5h"], s["7d"]))           # over threshold: least used
        return (3, min(s["5h_reset"] or 1e12, s["7d_reset"] or 1e12))  # blocked: soonest reset

    _, best = min(enumerate(config["accounts"]), key=rank)
    return {**best, "token": _token(best), "usage": status.get(best["email"], {})}


def is_blocked(email: str) -> bool:
    """True if the cached status says this account is refusing requests."""
    with _lock:
        s = next((s for s in _cached_status(False) if s.get("email") == email), {})
    return s.get("status") == "rejected"


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        for s in refresh():
            if "error" in s:
                print(f"{s['email']:32} error: {s['error']}")
            else:
                print(f"{s['email']:32} {s['status']:9} 5h {s['5h']:.0%}  7d {s['7d']:.0%}")
        chosen = pick()
        print(f"picked: {chosen['email'] if chosen else '(no config; machine login)'}")
    elif cmd in ("token", "email"):
        chosen = pick()
        if chosen:
            print(chosen["token"] if cmd == "token" else chosen["email"])
    else:
        sys.exit(f"unknown command: {cmd}")
