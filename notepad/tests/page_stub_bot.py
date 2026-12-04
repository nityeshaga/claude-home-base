"""A stand-in for the bot's POST /command-center/act (see page/README.md).

Never starts a session or posts to Slack. Records every request to STUB_LOG (JSON lines).
POST /stub/mode {"fail": bool, "delay": seconds} changes behaviour for the next calls.
Run: python3 tests/page_stub_bot.py 8961
"""
import json
import os
import re
import sys
import time

from flask import Flask, jsonify, request

app = Flask(__name__)
LOG = os.environ.get("STUB_LOG", "/tmp/notepad-page-stub.jsonl")
MODE = {"fail": False, "delay": 0.0}
TS = re.compile(r"^\d{9,}\.\d{1,9}$")
SID = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{35}$")


@app.post("/stub/mode")
def mode():
    MODE.update(request.get_json(force=True))
    return jsonify(MODE)


@app.post("/command-center/act")
def act():
    d = request.get_json(force=True, silent=True) or {}
    with open(LOG, "a") as f:
        f.write(json.dumps({"at": time.time(), "body": d, "mode": dict(MODE)}) + "\n")
    time.sleep(float(MODE.get("delay") or 0))
    if MODE.get("fail"):
        return jsonify({"ok": False, "error": "stub told to fail"}), 502
    err = None
    if not (isinstance(d.get("item_id"), int) and d.get("user_id") and (d.get("instruction") or "").strip()):
        err = "user_id, item_id, instruction required"
    elif bool(d.get("thread_ts")) != bool(d.get("channel")):
        err = "thread_ts and channel go together"
    elif d.get("thread_ts") and not TS.match(d["thread_ts"]):
        err = "thread_ts is not a Slack timestamp"
    elif d.get("session_id") and not SID.match(d["session_id"]):
        err = "session_id is not a Claude session ID"
    elif any(d.get(k) is not None and not isinstance(d.get(k), bool) for k in ("fork", "dry_run", "verbatim")):
        err = "fork, dry_run and verbatim must be true or false"
    elif len(d.get("instruction") or "") > 20000:
        err = "instruction is longer than 20000 characters"
    elif d.get("fork") and not d.get("session_id"):
        err = "fork=true needs session_id"
    elif not d.get("thread_ts") and not (d.get("anchor_text") or "").strip():
        err = "anchor_text is required for a new thread"
    if err:
        return jsonify({"ok": False, "error": err}), 400
    if d.get("thread_ts"):
        return jsonify({"ok": True, "mode": "resumed", "channel": d["channel"], "thread_ts": d["thread_ts"]})
    return jsonify({"ok": True, "mode": "new", "channel": "D0STUBDM01", "thread_ts": f"{time.time():.6f}"})


if __name__ == "__main__":
    from waitress import serve
    serve(app, host="127.0.0.1", port=int(sys.argv[1] if len(sys.argv) > 1 else 8961))
