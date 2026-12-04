#!/usr/bin/env python3
"""resource-watchdog — one watchdog for an always-on AI Mac.

launchd fires every 5 min (fast tick). Every tick whose last slow run is >=30 min
old additionally runs the slow chores (slow tick).

Fast tick:  critical memory check (swap>90% / free<10% / pressure critical) -> alert
            renderer reap (RSS>1.5GB smell + URL static>=30m)              -> log
            AFK session scan (top-level JSONL quiet 30-120m mid-tool)      -> log
            always-on services that lost their PID                         -> kickstart
Slow tick:  stats log line (swap/free/tabs/max renderer)
            temp dir prune: >N days old, recursive
            launchd job health: find down jobs, revive (bounded), escalate to a file

Safety: non-blocking lock (a stuck tick is skipped, never queued), hard timeouts on
every external call (CDP 5s, subprocess 10s, Slack 15s), 60s ceiling on the whole
tick, per-condition 3h alert rate-limits, persisted state (survives reboot),
log rotation at 5MB, prior-heartbeat gap self-report.

Everything specific to one installation lives in config.json next to this file
(see config.json.example). A check whose config is absent is skipped silently.

Importable: the bot's Home tab imports this file and calls memory_snapshot() and
consumer_totals(). Importing reads config.json and nothing else — no lock, no
writes, no argv, no tick. log() is a no-op until main() starts a tick, so an
importer never writes to this job's log.
"""

import errno
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
HERE = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    "alert_user_ids": [],          # Slack user IDs to DM; empty = log only
    "bot_python": "",              # python that can run the bot (its venv)
    "bot_script": "",              # path to bot.py; empty = log only
    "label_prefixes": ["com.claude."],
    "always_on_labels": [],        # KeepAlive services that must always hold a PID
    "ports": {},                   # label -> TCP port the job exists to serve
    "heartbeats": {},              # label -> {"file": name, "max_age_min": N}
    "chrome_profile_marker": "",   # empty = tab reaping off
    "cdp_port": 9222,
    "tmp_dir": "",                 # empty = pruning off
    "tmp_max_days": 7,
    "session_log_dir": "",         # empty = derive from the home path
    "state_dir": "~/.claude-home-base",
}


def load_config(path=None):
    """Defaults overlaid with config.json. A missing or broken file means defaults
    (everything optional off) — a watchdog that dies on a typo watches nothing."""
    cfg = dict(DEFAULT_CONFIG)
    try:
        loaded = json.loads(Path(path or HERE / "config.json").read_text())
        if isinstance(loaded, dict):
            cfg.update({k: v for k, v in loaded.items() if k in DEFAULT_CONFIG})
    except (OSError, ValueError):
        pass
    return cfg


def _path(value):
    return Path(os.path.expanduser(str(value)))


CONFIG = load_config()

STATE_DIR = _path(CONFIG["state_dir"] or DEFAULT_CONFIG["state_dir"])
STATE_PATH = STATE_DIR / "state/resource-watchdog.json"
LOCK_PATH = STATE_DIR / "state/resource-watchdog.lock"
HEARTBEAT_DIR = STATE_DIR / "heartbeats"
HEARTBEAT_PATH = HEARTBEAT_DIR / "resource-watchdog.jsonl"
LOG_PATH = HERE / "logs/run.log"

LOG_MAX_BYTES = 5 * 1024 * 1024
TICK_CEILING_SEC = 60          # whole-run hard ceiling
CDP_TIMEOUT = 5                # every CDP HTTP call
SUBPROC_TIMEOUT = 10           # ps / sysctl / memory_pressure
SLACK_TIMEOUT = 15             # bot send
SLOW_TICK_MIN = 30             # slow chores at most every 30 min
RATE_LIMIT_SEC = 3 * 3600      # per-condition alert floor
HEARTBEAT_GAP_ALERT_MIN = 30   # self-report if the watchdog itself was dark this long
LAUNCHD_DOWN_ALERT_HOURS = 6   # a job must be down this long before it is worth escalating
LAUNCHD_PREFIXES = tuple(str(p) for p in CONFIG["label_prefixes"] or ())
LAUNCHD_REVIVE_MAX_PER_DAY = 3       # bounded: detection without revival is just narration
# KeepAlive services that must ALWAYS hold a PID. launchd defers their respawn
# while the display is off ("pended nondemand spawn = inefficient"), and
# `launchctl list` then shows "-  0  label" — identical to a healthy idle job, so
# detector A never fires. Checked every fast tick; a kickstart is a demand spawn
# and is never deferred. Without this, a lid-closed Mac's bot can sit dead until
# someone wakes the screen.
LAUNCHD_ALWAYS_ON = tuple(str(l) for l in CONFIG["always_on_labels"] or ())
LAUNCHD_ALWAYS_ON_MAX_PER_DAY = 12   # 5-min ticks already bound the storm; allow self-restarts
# label -> TCP port, for jobs whose whole purpose is to serve that port.
# Detector D exists because of this failure: a copy of a server started by hand
# gets reparented to launchd, unsupervised, and keeps holding the port — so every
# KeepAlive respawn of the real job dies on EADDRINUSE and exits 1. The job reads
# as "down" for hours while the page serves 200 the whole time. Killing the orphan
# is the fix; silencing the alarm on a live port is NOT, because that leaves the
# job unsupervised and it will not survive a reboot.
LAUNCHD_PORTS = {}
for _label, _port in (CONFIG["ports"] or {}).items():
    try:
        LAUNCHD_PORTS[str(_label)] = int(_port)
    except (TypeError, ValueError):
        pass
# label -> (heartbeat file, minutes before it counts as stalled). For jobs that
# exit 0 when they stall, so the exit code alone cannot see them.
LAUNCHD_HEARTBEATS = {}
for _label, _hb in (CONFIG["heartbeats"] or {}).items():
    try:
        LAUNCHD_HEARTBEATS[str(_label)] = (str(_hb["file"]), float(_hb["max_age_min"]))
    except (TypeError, KeyError, ValueError):
        pass

TMP_DIR = _path(CONFIG["tmp_dir"]) if CONFIG["tmp_dir"] else None
try:
    TMP_MAX_DAYS = float(CONFIG["tmp_max_days"])
except (TypeError, ValueError):
    TMP_MAX_DAYS = 7

try:
    CDP_PORT = int(CONFIG["cdp_port"])
except (TypeError, ValueError):
    CDP_PORT = 9222
CDP_LIST = f"http://localhost:{CDP_PORT}/json/list"
CDP_CLOSE_FMT = f"http://localhost:{CDP_PORT}/json/close/{{tid}}"
CHROME_PROFILE_MARKER = os.path.expanduser(str(CONFIG["chrome_profile_marker"] or ""))
RSS_KILL_MB = 1500
STATIC_KILL_MIN = 30

# Claude Code names a project's log dir after its working directory with every
# non-alphanumeric character replaced by "-": /Users/alice -> -Users-alice.
SESSION_DIR = (_path(CONFIG["session_log_dir"]) if CONFIG["session_log_dir"]
               else HOME / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(HOME)))
AFK_MIN_QUIET_MIN = 30
AFK_MAX_QUIET_MIN = 120

ALERT_USER_IDS = [str(u) for u in CONFIG["alert_user_ids"] or [] if u]
BOT_PY = _path(CONFIG["bot_python"]) if CONFIG["bot_python"] else None
BOT_SCRIPT = _path(CONFIG["bot_script"]) if CONFIG["bot_script"] else None

# Refreshed by main() at the start of each tick; an importer never needs them.
NOW = time.time()
NOW_ISO = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
_IN_TICK = False   # log() writes only inside a tick, so importing stays side-effect free


def rotate_log():
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            LOG_PATH.rename(LOG_PATH.with_suffix(".log.1"))  # keep one generation
    except OSError:
        pass


def log(msg):
    if not _IN_TICK:
        return
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, "a") as f:
        f.write(f"[{NOW_ISO}] {msg}\n")


def heartbeat(payload):
    HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(HEARTBEAT_PATH, "a") as f:
        f.write(json.dumps({"ts": NOW_ISO, "epoch": NOW, **payload}) + "\n")


def load_state():
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.rename(STATE_PATH)


def run_cmd(args):
    """Subprocess with hard timeout; returns stdout or ''. Never raises."""
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=SUBPROC_TIMEOUT, check=False).stdout
    except Exception as e:
        log(f"cmd {args[0]} failed: {e}")
        return ""


def alert(text, state, condition):
    """Rate-limited (per condition, 3h), best-effort Slack DM to every configured
    recipient. With no recipients or no bot configured the alert is logged
    instead, under the same rate limit. Never raises."""
    alerts = state.setdefault("alerts", {})
    last = alerts.get(condition, 0)
    if NOW - last < RATE_LIMIT_SEC:
        log(f"alert '{condition}' suppressed (sent {round((NOW-last)/60)}m ago)")
        return False
    if not ALERT_USER_IDS or not BOT_PY or not BOT_SCRIPT:
        alerts[condition] = NOW
        log(f"alert '{condition}' (log only, no recipients/bot configured): {text}")
        return False
    sent = False
    for user_id in ALERT_USER_IDS:
        try:
            r = subprocess.run([str(BOT_PY), str(BOT_SCRIPT), "--send", user_id, text],
                               capture_output=True, text=True, timeout=SLACK_TIMEOUT, check=False)
            if r.returncode == 0:
                sent = True
                log(f"alert '{condition}' sent to {user_id}")
            else:
                # A send that exited non-zero is not "sent"; say so rather than
                # recording a delivery nobody received.
                log(f"alert '{condition}' to {user_id} failed: bot exit {r.returncode}: "
                    f"{(r.stderr or '').strip()[-200:]}")
        except Exception as e:
            log(f"alert failed ({condition}) to {user_id}: {e}")
    if sent:
        alerts[condition] = NOW
    return sent


# ---------- memory (critical check every tick; stats line on slow tick) ----------

def memory_snapshot():
    snap = {"swap_used_mb": None, "swap_total_mb": None, "swap_pct": None,
            "free_pct": None, "pressure": None}
    out = run_cmd(["sysctl", "-n", "vm.swapusage"])
    try:  # "total = 3072.00M  used = 1536.00M  free = 1536.00M"
        parts = out.split()
        snap["swap_total_mb"] = float(parts[2].rstrip("M"))
        snap["swap_used_mb"] = float(parts[5].rstrip("M"))
        snap["swap_pct"] = round(100 * snap["swap_used_mb"] / max(snap["swap_total_mb"], 1))
    except Exception:
        pass
    out = run_cmd(["memory_pressure", "-Q"])
    for line in out.splitlines():
        if "free percentage" in line:
            try:
                snap["free_pct"] = int(line.split(":")[1].strip().rstrip("%"))
            except Exception:
                pass
    # OS pressure state catches thrash that the ratios miss
    lvl = run_cmd(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    snap["pressure"] = {"1": "normal", "2": "warn", "4": "critical"}.get(lvl, lvl or None)
    return snap


def consumer_totals():
    """[(name, rss_kb, process_count)] descending, aggregated by *executable* rather
    than by process. Ranking by single process names the loudest process, not the
    heaviest load: one 700MB grep spike outranks seven agent sessions holding
    1.8GB between them. Also read by the bot's Home tab; keep this the only place
    the grouping rule lives."""
    totals, counts = {}, {}
    for line in run_cmd(["ps", "-axo", "rss=,comm="]).splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        # basename, not full path: a mid-update Chrome runs two version dirs at once
        # and full-path keys would split one browser into two half-sized entries.
        comm = parts[1].strip().rsplit("/", 1)[-1]
        totals[comm] = totals.get(comm, 0) + int(parts[0])
        counts[comm] = counts.get(comm, 0) + 1
    return sorted(((c, kb, counts[c]) for c, kb in totals.items()),
                  key=lambda t: t[1], reverse=True)


def top_consumers(n=5):
    return "\n".join(
        f"{kb // 1024}MB {comm}" + (f" ×{count}" if count > 1 else "")
        for comm, kb, count in consumer_totals()[:n])


def memory_critical_check(snap, state, tab_count, max_rss_mb):
    crit = []
    if snap["swap_pct"] is not None and snap["swap_pct"] > 90:
        crit.append(f"swap {snap['swap_pct']}% used")
    if snap["free_pct"] is not None and snap["free_pct"] < 10:
        crit.append(f"free memory {snap['free_pct']}%")
    # "warn" is normal life on a small-RAM box — alerting on it is all noise and
    # nothing actionable. Only "critical" pressure is alert-worthy.
    if snap["pressure"] == "critical":
        crit.append(f"OS memory pressure: {snap['pressure']}")
    if not crit:
        return False
    top5 = top_consumers()
    alert(f":rotating_light: Resource watchdog: {', '.join(crit)}. "
          f"{tab_count} Chrome tabs, largest renderer {max_rss_mb}MB. Top consumers:\n```\n{top5}\n```",
          state, "memory_critical")
    return True


# ---------- tab reap (off unless chrome_profile_marker is configured) ----------

def cdp_get(url):
    with urllib.request.urlopen(url, timeout=CDP_TIMEOUT) as resp:
        return resp.read().decode()


def chrome_tabs():
    try:
        return json.loads(cdp_get(CDP_LIST))
    except Exception:
        return []


def renderer_rss_kb():
    out = run_cmd(["ps", "-axwwo", "pid=,rss=,command="])
    result = {}
    for line in out.splitlines():
        if "Google Chrome Helper (Renderer)" not in line or CHROME_PROFILE_MARKER not in line:
            continue
        parts = line.strip().split(None, 2)
        try:
            result[int(parts[0])] = int(parts[1])
        except (ValueError, IndexError):
            continue
    return result


def sweep_tabs(state):
    """Close tabs only on RAM smell (any renderer > RSS_KILL_MB) AND staleness
    (URL static >= STATIC_KILL_MIN). Deliberately conservative."""
    if not CHROME_PROFILE_MARKER:
        return {"skipped": True}
    rss = renderer_rss_kb()
    max_rss_mb = max((kb // 1024 for kb in rss.values()), default=0)
    over = max_rss_mb > RSS_KILL_MB

    tabs = chrome_tabs()
    closed = []
    tab_urls = state.setdefault("tab_urls", {})
    seen = set()
    for tab in tabs:
        if tab.get("type") != "page":
            continue
        tid, url = tab.get("id"), tab.get("url", "")
        if not tid or url.startswith("chrome://") or url.startswith("about:"):
            continue
        seen.add(tid)
        entry = tab_urls.get(tid)
        if entry and entry.get("url") == url:
            entry["last_change_ts"] = entry.get("last_change_ts", NOW)
        else:
            tab_urls[tid] = {"url": url, "last_change_ts": NOW}
            continue
        static_min = (NOW - entry["last_change_ts"]) / 60
        if not over or static_min < STATIC_KILL_MIN:
            continue
        try:
            cdp_get(CDP_CLOSE_FMT.format(tid=tid))
            closed.append({"id": tid, "url": url, "static_min": round(static_min)})
            tab_urls.pop(tid, None)
            log(f"reaped tab {tid} {url[:80]} ({round(static_min)}m static, max renderer {max_rss_mb}MB)")
        except Exception as e:
            log(f"close failed for {tid}: {e}")
    for tid in list(tab_urls):
        if tid not in seen:
            tab_urls.pop(tid)
    if closed:
        names = ", ".join(f"{c['url'][:60]} ({c['static_min']}m stale)" for c in closed)
        # Log only: a completed reap needs nothing from a human.
        log(f"reap summary: {len(closed)} tab(s): {names}")
    return {"closed": len(closed), "ram_smell": over, "tabs_seen": len(seen),
            "max_rss_mb": max_rss_mb}


# ---------- tmp prune (slow tick; recursive; off unless tmp_dir is configured) ----------

def prune_tmp():
    if TMP_DIR is None:
        return {"skipped": True}
    if not TMP_DIR.exists():
        return {"deleted": 0, "bytes": 0}
    cutoff = NOW - TMP_MAX_DAYS * 86400
    deleted = freed = 0
    for p in sorted(TMP_DIR.rglob("*"), reverse=True):  # files before their dirs
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                freed += p.stat().st_size
                p.unlink()
                deleted += 1
            elif p.is_dir() and not any(p.iterdir()):
                p.rmdir()
        except OSError:
            continue
    if deleted:
        log(f"tmp prune: deleted {deleted} files ({freed // 1024 // 1024}MB) older than {TMP_MAX_DAYS:g}d")
    return {"deleted": deleted, "bytes": freed}


# ---------- AFK scan (log only) ----------

def find_recent_session_jsonls():
    """Top-level session JSONLs only — subagent transcripts naturally go quiet and
    scanning them produces a flood of false positives."""
    if not SESSION_DIR.exists():
        return []
    return list(SESSION_DIR.glob("*.jsonl"))


def last_line(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            chunk = max(2048, min(size, 16384))
            f.seek(max(0, size - chunk))
            tail = f.read().decode("utf-8", errors="replace")
        for line in reversed(tail.splitlines()):
            if line.strip():
                return line
    except OSError:
        return None
    return None


def looks_mid_tool(line):
    if not line:
        return False
    try:
        obj = json.loads(line)
    except Exception:
        return False
    blob = json.dumps(obj)
    return "tool_use" in blob and "tool_result" not in blob


def afk_check(state):
    """Flag sessions that went quiet mid-tool; re-fire if a flagged session
    resumed and went quiet again."""
    pinged = state.setdefault("afk_pinged", {})
    primed = state.get("primed", False)
    flagged = []
    for path in find_recent_session_jsonls():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        quiet_min = (NOW - mtime) / 60
        if not (AFK_MIN_QUIET_MIN <= quiet_min <= AFK_MAX_QUIET_MIN):
            continue
        sid = str(path.relative_to(SESSION_DIR))
        prev = pinged.get(sid)
        if prev and mtime <= prev.get("pinged_mtime", 0.0) + 60:
            continue
        if not looks_mid_tool(last_line(path)):
            continue
        pinged[sid] = {"pinged_mtime": mtime, "pinged_at": NOW_ISO}
        if primed:
            flagged.append({"sid": sid, "quiet_min": round(quiet_min)})
    state["primed"] = True
    if flagged:
        # Log-only on purpose. From mtime alone a long-running tool, an abandoned
        # session and a permission prompt look identical to a wedged session; as
        # DMs this was nearly all false positives. The file is there for anything
        # that wants to read it.
        log("afk (log-only): " + ", ".join(f"{f['sid']} {f['quiet_min']}m quiet" for f in flagged))
        alert_path = STATE_DIR / "state/watchdog-active-alert.json"
        alert_path.parent.mkdir(parents=True, exist_ok=True)
        alert_path.write_text(json.dumps({"ts": NOW_ISO, "flagged": flagged}, indent=2))
    cutoff_day = NOW - 86400
    for sid in list(pinged):
        try:
            if datetime.fromisoformat(pinged[sid]["pinged_at"]).timestamp() < cutoff_day:
                pinged.pop(sid)
        except Exception:
            pinged.pop(sid, None)
    return {"flagged": len(flagged)}


# ---------- self-check: was I dark? ----------

def heartbeat_gap_check(state):
    """Compare NOW against the previous heartbeat; if the watchdog itself was dark
    beyond HEARTBEAT_GAP_ALERT_MIN, say so (once per 3h). Self-reporting: catches
    crashes/reboots/stuck ticks without a second watcher job."""
    prev = None
    try:
        with open(HEARTBEAT_PATH, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 4096))
            lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
        if lines:
            prev = json.loads(lines[-1]).get("epoch")
    except (OSError, ValueError):
        pass
    if prev is None:
        return {"gap_min": None}
    gap_min = round((NOW - prev) / 60)
    if gap_min > HEARTBEAT_GAP_ALERT_MIN:
        log(f"SELF: watchdog was dark for {gap_min}m (expected ~5m tick)")
        alert(f":warning: Resource watchdog self-report: I was dark for {gap_min} minutes "
              f"(expected a 5-min tick). Monitoring resumed; check launchd if this repeats.",
              state, "watchdog_gap")
    return {"gap_min": gap_min}


# ---------- launchd job health ----------
# A job in a bind-failure crash loop can restart tens of thousands of times over
# days, growing a huge log, with nothing anywhere saying so. A job that fails
# silently is the worst kind of failure, so this makes it loud.

def heartbeat_age_min(name):
    """Age in minutes of a job's heartbeat touch file, or None if absent.
    `name` is relative to <state_dir>/heartbeats/ unless absolute."""
    p = _path(name)
    if not p.is_absolute():
        p = HEARTBEAT_DIR / name
    try:
        return (NOW - p.stat().st_mtime) / 60
    except OSError:
        return None


def job_program_path(label):
    """Last ProgramArguments entry from the job's own plist, or None.

    Used as an allowlist: detector D will only ever kill a process whose
    command line contains this exact path, i.e. another copy of the job itself.
    """
    plist = HOME / "Library/LaunchAgents" / f"{label}.plist"
    if not plist.exists():
        return None
    out = run_cmd(["/usr/libexec/PlistBuddy", "-c", "Print :ProgramArguments", str(plist)])
    entries = [ln.strip() for ln in out.splitlines()
               if ln.strip() and ln.strip() not in ("Array {", "}")]
    return entries[-1] if entries else None


def reclaim_port(label, port):
    """Kill an UNSUPERVISED duplicate of `label` squatting on `port`.

    Narrow on purpose. A process is only killed when all three hold:
      - it is listening on the job's port,
      - its command line contains the job's own ProgramArguments path,
      - its parent is launchd (ppid 1) and it is not the job's current PID,
        i.e. nothing is supervising it and nothing else will restart it.
    Returns True if the port was freed.
    """
    prog = job_program_path(label)
    if not prog:
        return False
    pids = [p for p in (run_cmd(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]) or "").split()
            if p.isdigit()]
    if not pids:
        return False

    out = run_cmd(["launchctl", "list"]) or ""
    live_pid = None
    for line in out.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3 and parts[2].strip() == label:
            live_pid = parts[0].strip()

    killed = []
    for pid in pids:
        if pid == live_pid:
            continue
        info = run_cmd(["ps", "-o", "ppid=,command=", "-p", pid]).strip()
        if not info:
            continue
        ppid, _, command = info.partition(" ")
        # A hand-started copy often ran as `python3 serve.py` from the job's own
        # directory. Resolve the relative script name against the process's cwd
        # before comparing — same match, not looser.
        if prog not in command:
            cwd = (run_cmd(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"]) or "").splitlines()
            cwd = cwd[-1][1:] if cwd and cwd[-1].startswith("n") else ""
            if cwd and os.path.dirname(prog) == cwd and os.path.basename(prog) in command.split():
                command = f"{command} {prog}"
        if ppid.strip() != "1" or prog not in command:
            log(f"LAUNCHD: {label} port {port} held by pid {pid} that is NOT an orphan of this job — leaving it alone")
            continue
        try:
            os.kill(int(pid), signal.SIGTERM)
            killed.append(pid)
        except OSError as e:
            log(f"LAUNCHD: could not kill orphan {pid} on port {port}: {e}")
    if not killed:
        return False
    time.sleep(2)
    still = [p for p in (run_cmd(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]) or "").split()
             if p.isdigit() and p != live_pid]
    freed = not still
    log(f"LAUNCHD: {label} reclaimed port {port} from orphan(s) {','.join(killed)} -> "
        f"{'FREE' if freed else 'STILL HELD'}")
    return freed


def why_stuck(label):
    """Name the cause when revive keeps failing, instead of giving up silently.

    The recurring one is an ad-hoc server started by hand holding the port, so
    the launchd unit can never bind and every kickstart dies on EADDRINUSE.
    Giving up repeatedly without naming that is how "the URL answers" gets
    reported as "runs under launchd".
    """
    if label not in LAUNCHD_PORTS:
        return "No port configured for this label, so the cause was not diagnosed."
    try:
        import importlib.util
        s = importlib.util.spec_from_file_location("sbl", str(HERE / "served-by-launchd.py"))
        m = importlib.util.module_from_spec(s)
        s.loader.exec_module(m)
        for r in m.check({label: LAUNCHD_PORTS[label]}):
            if r["verdict"] != "OK":
                return f"Cause: {r['detail']}"
        return "Cause not identified by served-by-launchd."
    except Exception as e:
        return f"(could not diagnose: {e})"


def revive(label, state, max_per_day=None):
    """Bounded kickstart, then VERIFY. Returns True only if the job came back.

    Bounded because an unbounded revive loop is a retry storm wearing a
    different hat — and a job whose script is broken will fail identically
    every time it is kicked.
    """
    cap = max_per_day or LAUNCHD_REVIVE_MAX_PER_DAY
    tries = state.setdefault("launchd_revives", {})
    hist = [t for t in tries.get(label, []) if NOW - t < 24 * 3600]
    if len(hist) >= cap:
        log(f"LAUNCHD: {label} revive skipped — {len(hist)} attempts in last 24h. {why_stuck(label)}")
        tries[label] = hist
        return False
    hist.append(NOW)
    tries[label] = hist

    run_cmd(["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"])
    time.sleep(3)

    out = run_cmd(["launchctl", "list"]) or ""
    running = False
    for line in out.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) == 3 and parts[2].strip() == label:
            running = parts[0].strip() not in ("-", "")
    hb = LAUNCHD_HEARTBEATS.get(label)
    fresh = False
    if hb:
        age = heartbeat_age_min(hb[0])
        fresh = age is not None and age < 2

    ok = running or fresh
    log(f"LAUNCHD: revive {label} -> {'RECOVERED' if ok else 'STILL DOWN'} "
        f"(attempt {len(hist)}/{cap})")
    return ok


def always_on_check(state):
    """Fast-tick detector C: a KeepAlive service with no PID is down, full stop."""
    if not LAUNCHD_ALWAYS_ON:
        return {"skipped": True}
    out = run_cmd(["launchctl", "list"])
    if not out:
        return {"error": "launchctl list failed"}
    result = {}
    for line in out.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pid, status, label = (p.strip() for p in parts)
        if label in LAUNCHD_ALWAYS_ON and pid == "-":
            log(f"LAUNCHD: {label} has no PID (KeepAlive respawn deferred, last exit {status})")
            result[label] = revive(label, state, LAUNCHD_ALWAYS_ON_MAX_PER_DAY)
    return result


def launchd_health_check(state):
    """Find our launchd jobs that are down, try to bring them back, and only
    then tell a human — via a file a daily brief can pick up, not a DM.

    Two detectors, because one of them was blind:
      A. not running AND last exit non-zero.
      B. heartbeat gone stale, WHATEVER the exit code says. `launchctl list`
         will report a job as exit 0 while it has not fired for hours. A
         stalled job and a healthy idle job print the identical line; only the
         heartbeat tells them apart.
    """
    if not LAUNCHD_PREFIXES and not LAUNCHD_HEARTBEATS:
        return {"skipped": True}
    out = run_cmd(["launchctl", "list"])
    if not out:
        return {"error": "launchctl list failed"}

    down = {}
    for line in out.splitlines()[1:]:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pid, status, label = (p.strip() for p in parts)
        if not LAUNCHD_PREFIXES or not label.startswith(LAUNCHD_PREFIXES):
            continue
        if pid == "-" and status not in ("0", "-") and not status.startswith("-"):
            down[label] = f"exit {status}"

    # Detector B: stalled despite a clean exit code.
    for label, (fname, max_age) in LAUNCHD_HEARTBEATS.items():
        age = heartbeat_age_min(fname)
        if age is None:
            down.setdefault(label, "no heartbeat file")
        elif age > max_age:
            down.setdefault(label, f"heartbeat stale {age:.0f}m (max {max_age:g}m)")

    seen = state.setdefault("launchd_down_since", {})
    for label in list(seen):
        if label not in down:
            seen.pop(label, None)          # recovered — forget it

    revived, still_down = [], {}
    for label, why in sorted(down.items()):
        seen.setdefault(label, NOW)
        hours = (NOW - seen[label]) / 3600
        log(f"LAUNCHD: {label} down ({why}) for {hours:.1f}h")
        # Detector D: a port-serving job that cannot bind is usually losing a
        # race to an orphan of itself, and no number of kickstarts will win it.
        port = LAUNCHD_PORTS.get(label)
        if port and reclaim_port(label, port):
            state.setdefault("launchd_revives", {}).pop(label, None)  # the cap was spent on an unwinnable retry
        if revive(label, state):
            revived.append(label)
            seen.pop(label, None)
            continue
        still_down[label] = why

    # Escalation: a job we could not bring back. Goes to a file and the log,
    # NOT a DM — these are the assistant's own jobs failing, and a siren in
    # someone's DMs for each one is noise people learn to ignore.
    esc_path = STATE_DIR / "state/job-health-escalation.md"
    hard = {l: w for l, w in still_down.items()
            if (NOW - seen.get(l, NOW)) / 3600 >= LAUNCHD_DOWN_ALERT_HOURS}
    if hard:
        lines = ["## Scheduled jobs I could not restart", ""]
        for label, why in sorted(hard.items()):
            hrs = (NOW - seen[label]) / 3600
            lines.append(f"- `{label}` — {why}, down {hrs:.0f}h, "
                         f"{len(state.get('launchd_revives', {}).get(label, []))} "
                         f"restart attempts failed")
        lines.append("")
        lines.append(f"Log: `{LOG_PATH}`")
        esc_path.parent.mkdir(parents=True, exist_ok=True)
        esc_path.write_text("\n".join(lines) + "\n")
    else:
        esc_path.unlink(missing_ok=True)

    alert_path = STATE_DIR / "state/launchd-down.json"
    if still_down or revived:
        alert_path.parent.mkdir(parents=True, exist_ok=True)
        alert_path.write_text(json.dumps(
            {"ts": NOW_ISO, "down": still_down, "revived_this_tick": revived,
             "down_since": {k: seen[k] for k in still_down if k in seen}}, indent=2))
    else:
        alert_path.unlink(missing_ok=True)

    return {"down": still_down, "revived": revived}


# ---------- main ----------

def main():
    global NOW, NOW_ISO, _IN_TICK
    NOW = time.time()
    NOW_ISO = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    _IN_TICK = True

    rotate_log()

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_f = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EACCES):
            log("previous tick still holds the lock — skipping this tick")
            return 0
        raise

    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(TimeoutError("tick ceiling")))
    signal.alarm(TICK_CEILING_SEC)

    state = load_state()
    summary = {}
    try:
        summary["gap"] = heartbeat_gap_check(state)

        # fast tick
        try:
            summary["tabs"] = sweep_tabs(state)
        except Exception as e:
            log(f"sweep_tabs error: {e}")
            summary["tabs"] = {"error": str(e)}
        snap = memory_snapshot()
        summary["mem"] = snap
        try:
            summary["critical"] = memory_critical_check(
                snap, state, summary["tabs"].get("tabs_seen", "?"),
                summary["tabs"].get("max_rss_mb", 0))
        except Exception as e:
            log(f"memory check error: {e}")
        try:
            summary["afk"] = afk_check(state)
        except Exception as e:
            log(f"afk_check error: {e}")
        try:
            summary["always_on"] = always_on_check(state)
        except Exception as e:
            log(f"always_on_check error: {e}")

        # slow tick
        if NOW - state.get("last_slow", 0) >= SLOW_TICK_MIN * 60:
            state["last_slow"] = NOW
            try:
                summary["tmp"] = prune_tmp()
            except Exception as e:
                log(f"prune_tmp error: {e}")
            try:
                summary["launchd"] = launchd_health_check(state)
            except Exception as e:
                log(f"launchd_health_check error: {e}")
            log(f"stats swap={snap['swap_used_mb']}M/{snap['swap_total_mb']}M ({snap['swap_pct']}%) "
                f"mem_free={snap['free_pct']}% pressure={snap['pressure']} "
                + ("tab_reap=off" if summary["tabs"].get("skipped") else
                   f"chrome_tabs={summary['tabs'].get('tabs_seen')} "
                   f"max_renderer={summary['tabs'].get('max_rss_mb')}MB"))
            summary["slow_tick"] = True
    except TimeoutError:
        log(f"TICK ABORTED: exceeded {TICK_CEILING_SEC}s ceiling")
        summary["aborted"] = True
    finally:
        signal.alarm(0)
        save_state(state)
        heartbeat(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
