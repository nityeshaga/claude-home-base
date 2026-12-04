#!/usr/bin/env python3
"""Verify each long-lived local server is actually served BY launchd.

Why. The recurring mistake: a server started by hand (`python -m http.server`,
a dev server in a terminal) holds the port, the launchd unit can therefore
never bind, and "the URL answers" gets reported as proof that it "runs under
launchd so it survives reboots". A URL answering is a real measurement of the
wrong quantity — it says a process is listening, not whose process it is. On
reboot the hand-started one is gone and the link is dead.

The right quantity: the PID launchd reports for the label is the PID holding the
port (or an ancestor of it). This checks that, and only calls a service healthy
when it is true.

Registry: the "ports" map in config.json next to this file  {label: port}
usage: served-by-launchd.py [--json] [--learn]
       --learn  print a "ports" map built from what launchd owns right now,
                to paste into config.json (it never writes the config)

resource-watchdog.py imports this file and calls check() to name the cause
when a revive keeps failing.
"""
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TIMEOUT = 10


def load_config():
    try:
        cfg = json.loads((HERE / "config.json").read_text())
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT).stdout
    except Exception:
        return ""


def launchd_pids():
    """-> {label: pid} for every loaded job that is currently running."""
    pids = {}
    for line in _run(["launchctl", "list"]).splitlines()[1:]:
        f = line.split("\t")
        if len(f) >= 3 and f[0].isdigit():
            pids[f[2]] = int(f[0])
    return pids


def listeners():
    """-> {port: pid} for every LISTEN socket we own."""
    m = {}
    for line in _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]).splitlines()[1:]:
        f = line.split()
        if len(f) < 9:
            continue
        p = re.search(r":(\d+)$", f[8])
        if p:
            m.setdefault(int(p.group(1)), int(f[1]))
    return m


def descendants(pid):
    """launchd's child may fork the actual server (a shell wrapper does)."""
    kids = {}
    for line in _run(["ps", "-eo", "pid=,ppid="]).splitlines():
        try:
            a, b = line.split()
            kids.setdefault(int(b), []).append(int(a))
        except ValueError:
            continue
    seen, stack = set(), [pid]
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        stack += kids.get(p, [])
    return seen


def learn(prefixes):
    """Print which port each launchd-owned job holds right now."""
    pids, lis = launchd_pids(), listeners()
    reg = {}
    for label, pid in pids.items():
        if not prefixes or not label.startswith(tuple(prefixes)):
            continue
        fam = descendants(pid)
        for port, lpid in lis.items():
            if lpid in fam:
                reg[label] = port
    print(json.dumps({"ports": reg}, indent=2, sort_keys=True))


def check(ports):
    """ports: {label: port}. -> [{"label", "port", "verdict", "detail"}], verdict
    one of OK / DOWN / IMPOSTOR / SICK."""
    pids, lis = launchd_pids(), listeners()
    rows = []
    for label, port in sorted(ports.items()):
        port = int(port)
        pid = pids.get(label)
        holder = lis.get(port)
        if pid is None:
            verdict, why = "DOWN", "launchd reports no running process for this label"
            if holder is not None:
                why += f"; port {port} is held by pid {holder}, which launchd does not supervise"
        elif holder is None:
            verdict, why = "DOWN", f"nothing is listening on {port}"
        elif holder not in descendants(pid):
            verdict, why = "IMPOSTOR", (
                f"port {port} is held by pid {holder}, which is not launchd's pid {pid} "
                f"or a child of it -- the URL answers but the unit is not serving it")
        else:
            try:
                code = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).status
                verdict, why = ("OK", f"pid {pid} serves {port}, HTTP {code}") if code < 400 \
                    else ("SICK", f"HTTP {code}")
            except Exception as e:
                verdict, why = "SICK", f"launchd owns {port} but it did not answer: {e}"
        rows.append({"label": label, "port": port, "verdict": verdict, "detail": why})
    return rows


def main():
    cfg = load_config()
    if "--learn" in sys.argv:
        learn(cfg.get("label_prefixes") or ["com.claude."])
        return 0
    ports = cfg.get("ports") or {}
    if not ports:
        print('no "ports" in config.json -- run with --learn to see what launchd serves now')
        return 2
    rows = check(ports)
    if "--json" in sys.argv:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['verdict']:<9} {r['label']:<40} {r['detail']}")
    return 1 if any(r["verdict"] != "OK" for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
