"""The notepad page: one page a person opens to unblock the people and agents waiting on them.
A deck of cards: swipe left is "I handled it", swipe right is the suggested action.

Every read and write goes through notepad.py; this file never touches the database directly.
Run: python3 page/server.py  (NOTEPAD_PAGE_PORT env, default 8950). See README.md.
"""
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

from flask import Flask, abort, jsonify, redirect, render_template, request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import notepad  # noqa: E402

# Call the bot directly on localhost, never through the tunnel: it refuses relayed requests.
BOT_ACT_URL = os.environ.get("BOT_ACT_URL", "http://127.0.0.1:3000/command-center/act")
SESSIONS_JSON = os.path.expanduser(os.environ.get("BOT_SESSIONS_JSON", "~/Projects/slack-bot/.sessions.json"))
# Extra names this page may be opened under, besides localhost and this machine's own name.
EXTRA_HOSTS = [h.strip().lower() for h in os.environ.get("NOTEPAD_PAGE_HOSTS", "").split(",") if h.strip()]
# The first message of the session a tap starts. Edit the file; it is read on every tap.
TAP_PROMPT = os.environ.get("NOTEPAD_TAP_PROMPT") or os.path.join(HERE, "tap-prompt.md")
STALE_AFTER = timedelta(hours=26)
DOUBLE_TAP_WINDOW = timedelta(seconds=30)   # a second act within this window returns the first thread
EMAIL_EVENTS = ("email_archived", "email_would_archive")
UNDO_MS = int(os.environ.get("UNDO_MS", "5000"))   # how long "I handled it" and the cross can be undone
URGENT_RANK = 12                                   # rank at or under this shows as Urgent
NOT_A_PERSON = ("curl", "headless", "python", "playwright", "wget", "go-http")   # user agents that are not the person looking
STANDING_AT = re.compile(r"^(\d{1,2} [A-Z][a-z]{2} \d{1,2}:\d{2}): (.+)$", re.S)
ERROR_NOT_STARTED = "Could not start this. Nothing was changed."

app = Flask(__name__, template_folder=os.path.join(HERE, "templates"),
            static_folder=os.path.join(HERE, "static"))
_item_locks = {}
_locks_guard = threading.Lock()


# ---------- small helpers ----------

def _lock_for(item_id):
    with _locks_guard:
        return _item_locks.setdefault(item_id, threading.Lock())


def people():
    """{name: slack_user_id} from the notepad config, read fresh so an edit needs no restart."""
    return {name: (info or {}).get("slack_user_id") for name, info in (notepad.config().get("people") or {}).items()}


def _person_or_404(person):
    if person not in people():
        abort(404)
    return person


def assistant_name():
    return notepad.config().get("assistant_name") or "Your AI"


def _caller_allowed(addr):
    """This machine or a Tailscale address (100.64.0.0/10). Not the local network."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10") \
        or ip in ipaddress.ip_network("fd7a:115c:a1e0::/48")


def _host_allowed(host):
    name = (host or "").rsplit(":", 1)[0].strip("[]").lower()
    own = socket.gethostname().split(".")[0].lower()
    for ok in ["localhost", own, *EXTRA_HOSTS]:
        if name == ok or name.startswith(ok + "."):
            return True
    return _caller_allowed(name)


@app.before_request
def _guard():
    # A tap here starts a full-permission session, so the page answers only to this machine
    # and the tailnet, only under its own name, and never to a form posted by another site.
    if not _caller_allowed(request.remote_addr or ""):
        abort(403)
    if not _host_allowed(request.host):
        abort(403)
    if request.method == "POST":
        if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            abort(403)
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            abort(403)


def _actor(person):
    return f"page:{person}"


def _wants_json():
    return request.headers.get("X-Requested-With") == "fetch" or request.accept_mimetypes.best == "application/json"


def _item_or_404(item_id):
    try:
        return notepad.get_item(item_id)
    except LookupError:
        abort(404)


def thread_url(channel, thread_ts):
    workspace = notepad.config().get("slack_workspace")   # the subdomain in <workspace>.slack.com
    if not (channel and thread_ts and workspace):
        return None
    return f"https://{workspace}.slack.com/archives/{channel}/p{thread_ts.replace('.', '')}"


def _parse_day(s):
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _parse_ts(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.astimezone()
    except (TypeError, ValueError):
        return None


NUM_WORDS = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten"]


def duration(seconds):
    if seconds is None:
        return None
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m} min {s:02d} s" if s else f"{m} min"
    h, m = divmod(m, 60)
    return f"{h} h {m} min"


def tokens(n):
    if n is None:
        return None
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k" if n >= 10_000 else f"{n / 1_000:.1f}k"
    return str(n)


def clock(ts):
    dt = _parse_ts(ts)
    return dt.strftime("%-I:%M %p").lower().replace(" ", " ") if dt else None


def day_label(d):
    return f"{d.day} {d.strftime('%b')}"


# ---------- the view model ----------

def split_who(who):
    """'Acme Hosting (the staging server)' -> ('Acme Hosting', 'the staging server')."""
    m = re.match(r"^(.*?)\s*\((.*)\)$", who or "")
    if m and m.group(1):
        return m.group(1), m.group(2)
    if ", " in (who or ""):
        name, note = who.split(", ", 1)
        return name, note
    return who or "", ""


def _cap(text):
    if not text or re.match(r"^\S*[.@]\S", text):   # a domain or an address stays as written
        return text
    return text[0].upper() + text[1:]


def view(item, person):
    """One item as the deck needs it. Plain data; the page script draws the card."""
    since = _parse_day(item["waiting_since"])
    days = max(0, (date.today() - since).days) if since else None
    mine = item["added_by"] == person and item["waiting"] == person
    name, note = ("You", "") if mine else split_who(item["waiting"])
    working = item["status"] == "working"
    standing = None
    if item["standing"] and item["standing"].strip():
        m = STANDING_AT.match(item["standing"].strip())
        standing = {"at": m.group(1), "text": _cap(m.group(2))} if m else {"at": None, "text": item["standing"].strip()}
    elif working:
        standing = {"at": None, "text": f"{assistant_name()} is working on it."}
    link = None
    if item["link_url"]:
        link = {"url": item["link_url"], "label": "Open link"}
    some = item["kind"] == "someday" and not working
    return {
        "id": item["id"], "dept": item["department"], "mine": mine, "some": some,
        "state": "moving" if working else "someday" if some else "open" if item["seen_at"] else "new",
        "name": name, "note": _cap(note), "line": item["line"], "quote": item["quote"],
        "action": item["action_label"], "link": link, "standing": standing,
        "thread": thread_url(item["slack_channel"], item["slack_thread_ts"]),
        "days": days, "age": (None if days is None else "today" if days == 0 else "1 day" if days == 1 else f"{days} days"),
        "since": day_label(since) if since else None,
        "urgent": item["rank"] <= URGENT_RANK and not working and not some,
    }


def headline(n_new, n_moving, n_open):
    """The same sentence the page script writes; this copy is for the title and the no-script page.
    The count is everything open on the notepad. The second line splits it."""
    def word(n):
        return NUM_WORDS[n] if n < len(NUM_WORDS) else str(n)

    def some(n, what):
        return ("one is" if n == 1 else f"{word(n).lower()} are") + " " + what
    total = n_new + n_moving + n_open
    if not total:
        return "All clear.", "Nobody is waiting on you."
    parts = []
    if n_new and n_new < total:
        parts.append(some(n_new, "new"))
    if n_moving:
        parts.append(some(n_moving, "in progress"))
    if n_open:
        parts.append(some(n_open, "still open"))
    sub = (", ".join(parts[:-1]) + " and " + parts[-1]) if len(parts) > 2 else " and ".join(parts)
    sub = sub[0].upper() + sub[1:] + "." if sub else ""
    return f"{word(total)} {'thing needs' if total == 1 else 'things need'} you.", sub


def _is_a_person(req):
    ua = (req.headers.get("User-Agent") or "").lower()
    return bool(ua) and not any(x in ua for x in NOT_A_PERSON)


def last_look(person, log):
    """When they last opened the page before this visit. Logs this visit if it is a new one."""
    now_ = datetime.now().astimezone()
    opens = [_parse_ts(e["at"]) for e in notepad.events(action="page_opened", limit=200) if e["actor"] == _actor(person)]
    opens = [t for t in opens if t]
    earlier = [t for t in opens if now_ - t > timedelta(minutes=30)]
    floor = now_ - timedelta(days=7)
    since = max(max(earlier), floor) if earlier else now_ - timedelta(hours=36)
    if log and (not opens or now_ - max(opens) > timedelta(minutes=10)):
        notepad.log_event("page_opened", actor=_actor(person))
    return since


def since_last_look(person, since):
    """Items that closed without them since they last looked: on evidence, in a thread, or as stale."""
    out = []
    for it in notepad.list_items(person, status=("dealt_with", "superseded", "stale")):
        closed = _parse_ts(it["closed_at"])
        if not closed or closed < since or it["closed_how"] == "dismissed":
            continue
        ev = notepad.events(item_id=it["id"], action="item_closed", limit=1)
        actor = ev[-1]["actor"] if ev else ""
        if actor.startswith("page:") or actor in people():
            continue
        how = it["closed_how"]
        ai = assistant_name()
        label = (f"Closed by {ai} on the evidence" if how == "evidence" else
                 "Dropped as stale" if how == "stale" or it["status"] == "stale" else
                 "Replaced by a newer item" if it["status"] == "superseded" else
                 "Finished in its Slack thread" if it["slack_thread_ts"] else f"Closed by {ai}")
        mine = it["added_by"] == person and it["waiting"] == person
        out.append({"id": it["id"], "who": it["line"] if mine else split_who(it["waiting"])[0],
                    "text": (it["closed_why"] or "").strip(), "label": label, "at": it["closed_at"],
                    "thread": thread_url(it["slack_channel"], it["slack_thread_ts"])})
    out.sort(key=lambda r: r["at"], reverse=True)
    return out[:6]


def run_line(run, foot):
    """One plain sentence about the last run."""
    if not run or not foot:
        return None
    ended = _parse_ts(run["finished_at"]) or _parse_ts(run["started_at"])
    if not ended:
        return None
    when = (f"Ran at {clock(run['started_at'])}." if ended.date() == date.today()
            else f"Last run {ended.strftime('%A')} {clock(run['started_at'])}.")
    n, left = foot["email_count"], foot["email_left"]
    if n is None:      # nothing on this install records email work
        return when
    mail = f" {n} email{'' if n == 1 else 's'} {foot['email_verb']}"
    mail += "." if left is None else f", {'none' if left == 0 else left} left in your inbox."
    return when + mail


def _sessions_map():
    try:
        with open(SESSIONS_JSON) as f:     # read-only; the bot owns this file
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def adopt_thread_sessions(items, person):
    """A working item whose session is still the shared one gets its thread's own session,
    once the bot has saved it."""
    candidates = [i for i in items if i["status"] == "working" and i["slack_thread_ts"]
                  and (i["session_is_shared"] or not i["session_id"])]
    if not candidates:
        return items
    sessions = _sessions_map()
    out = []
    for i in items:
        own = sessions.get(i["slack_thread_ts"]) if i in candidates else None
        if own and own != i["session_id"]:
            try:
                i = notepad.attach_session(i["id"], session_id=own, session_is_shared=False, actor=_actor(person))
            except notepad.Refused as e:
                app.logger.warning("could not adopt session for item %s: %s", i["id"], e)
        out.append(i)
    return out


def run_status(run):
    """One plain line when the last run cannot be trusted, else None."""
    if not run:
        return None   # nothing records runs on this install; there is no run to be stale
    started = _parse_ts(run["started_at"])
    ended = _parse_ts(run["finished_at"]) or started
    if run["status"] == "running":
        return f"A run started at {clock(run['started_at'])} and has not finished. These items are from before it."
    if run["status"] == "failed":
        return f"The last run failed at {clock(run['finished_at'] or run['started_at'])}. These items may be out of date."
    if ended and datetime.now().astimezone() - ended > STALE_AFTER:
        return f"The last run finished on {day_label(ended.date())}. These items may be out of date."
    return None


def footer(run):
    if not run:
        return None
    emails, left = [], None
    for e in notepad.events(run_id=run["id"], limit=2000):
        if e["action"] == "email_left":
            left = (left or 0) + 1
        if e["action"] in EMAIL_EVENTS:
            d = e["detail"] if isinstance(e["detail"], dict) else {}
            emails.append({"from": d.get("from") or "", "subject": d.get("subject") or "(no subject)",
                           "reason": d.get("reason") or "", "listed": e["action"] == "email_would_archive"})
    listed = any(m["listed"] for m in emails) or run.get("mode") == "list-only"
    # A job that handles email may log these events (`notepad event email_archived --run N --detail
    # '{"from": ..., "subject": ..., "reason": ...}'`). With none, the run box leaves email out.
    count = len(emails) if emails else run.get("emails_archived")
    if not emails and not count and left is None and not listed:
        count = None
    started = _parse_ts(run["started_at"])
    return {
        "when": f"{started.strftime('%a')} {day_label(started.date())}, {clock(run['started_at'])}" if started else "",
        "status": run["status"],
        "time": duration(run.get("seconds")),
        "tokens_in": tokens(run.get("tokens_in")),
        "tokens_out": tokens(run.get("tokens_out")),
        "subagents": run.get("subagents"),
        "email_count": count,
        "email_left": left,
        "email_verb": "listed for archiving" if listed else "archived",
        "emails": emails,
    }


@app.template_filter("tokens")
def _tokens_filter(n):
    return tokens(n)


# ---------- routes ----------

@app.get("/")
def root():
    names = list(people())
    if not names:
        return ("No people configured. Copy notepad/config.json.example to notepad/config.json "
                "and list who has a notepad.\n", 404, {"Content-Type": "text/plain"})
    return redirect(f"/{names[0]}")


@app.get("/health")
def health():
    try:
        notepad.last_run()
        return jsonify({"ok": True, "db": notepad.db_path()})
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500


@app.get("/<person>")
def page(person):
    _person_or_404(person)
    items = adopt_thread_sessions(notepad.list_items(person), person)
    views = [view(i, person) for i in items]
    deck = [v for v in views if not v["some"]]          # needs_you, plus anything being worked on
    someday = [v for v in views if v["some"]]
    count = {k: sum(1 for v in deck if v["state"] == k) for k in ("new", "moving", "open")}
    sentence, sub = headline(count["new"], count["moving"], count["open"])
    run = notepad.last_run(person=person)
    foot = footer(run)
    warning = run_status(run)
    today = date.today()
    data = {
        "person": person, "assistant": assistant_name(), "date": f"{today.strftime('%A')}, {today.day} {today.strftime('%B')}",
        "short_date": f"{today.strftime('%a')} {today.day} {today.strftime('%b')}",
        "items": deck, "someday": someday,
        "since": since_last_look(person, last_look(person, log=_is_a_person(request))),
        "warning": warning, "undo_ms": UNDO_MS,
        "run": None if not foot else {"line": run_line(run, foot), "bad": bool(warning), **foot},
    }
    asset = max(int(os.path.getmtime(os.path.join(HERE, "static", f))) for f in ("deck.css", "deck.js"))
    return render_template("deck.html", person=person, name=person.capitalize(), data=data, v=asset,
                           sentence=sentence, sub=sub, today=data["date"], warning=warning, assistant=assistant_name(),
                           plain=deck + someday)


@app.post("/<person>/items")
def add(person):
    _person_or_404(person)
    line = " ".join((request.form.get("line") or (request.get_json(silent=True) or {}).get("line") or "").split())
    if not line:
        return _reply(person, False, "Write one line first.", 400)
    if len(line) > 500:
        return _reply(person, False, "Keep it to one line, under 500 characters.", 400)
    try:
        item = notepad.add_item(person, line, added_by=person, kind="someday", actor=_actor(person))
    except notepad.Refused as e:
        return _reply(person, False, f"Not added. {e}", 409)
    return _reply(person, True, None, 200, id=item["id"], item=view(item, person))


@app.post("/items/<int:item_id>/handled")
def handled(item_id):
    return _close(item_id, "handled")


@app.post("/items/<int:item_id>/dismiss")
def dismiss(item_id):
    return _close(item_id, "dismissed")


def _close(item_id, how):
    item = _item_or_404(item_id)
    person = item["person"]
    try:
        notepad.close_item(item_id, how, why="from the notepad page", actor=_actor(person))
    except notepad.Refused as e:
        # already closed (for example a double tap): the outcome they asked for already holds
        if item["status"] in ("open", "working"):
            return _reply(person, False, str(e), 409)
    return _reply(person, True, None, 200, id=item_id, how=how)


@app.post("/items/<int:item_id>/seen")
def seen(item_id):
    item = _item_or_404(item_id)
    # a tap can close the item inside the one-second seen timer; a closed item is not "seen"
    if not item["seen_at"] and item["status"] in ("open", "working"):
        notepad.mark_seen(item_id, actor=_actor(item["person"]))
    return jsonify({"ok": True})


@app.post("/items/<int:item_id>/act")
def act(item_id):
    item = _item_or_404(item_id)
    person = item["person"]
    actor = _actor(person)
    body = request.get_json(silent=True) or {}
    typed = " ".join((request.form.get("text") or body.get("text") or "").split())
    if item["status"] not in ("open", "working"):
        return _reply(person, False, "This item is already closed.", 409)
    instruction = typed or (item["action_instruction"] or "").strip()
    if not instruction:
        return _reply(person, False, f"Write what {assistant_name()} should do first.", 400)

    lock = _lock_for(item_id)
    if not lock.acquire(blocking=False):
        # the first tap is still talking to the bot; it will answer for both
        return _reply(person, False, "Already starting.", 409, busy=True)
    try:
        item = notepad.get_item(item_id)
        recent = _recent_start(item_id)
        if recent and item["slack_thread_ts"]:
            notepad.log_event("act_repeat_ignored", actor=actor, item_id=item_id,
                              detail={"first_at": recent["at"], "typed": bool(typed)})
            return _reply(person, True, None, 200, id=item_id, started=True, repeat=True,
                          thread=thread_url(item["slack_channel"], item["slack_thread_ts"]))

        user_id = people().get(person)
        if not user_id:
            return _reply(person, False, f"No slack_user_id for {person} in the notepad config.", 409)
        try:
            prompt, clicked = tap_prompt(item, typed)
        except OSError as e:
            notepad.log_event("act_failed", actor=actor, item_id=item_id,
                              detail={"error": f"tap prompt: {e}", "typed": bool(typed)})
            return _reply(person, False, ERROR_NOT_STARTED, 500)
        payload = {
            "user_id": user_id, "item_id": item_id,
            "instruction": prompt, "verbatim": True, "display": clicked,
            "anchor_text": f"{item['waiting']}: {item['line']}",
            "thread_ts": None, "channel": None, "session_id": None, "fork": False, "dry_run": False,
        }
        if item["slack_thread_ts"]:
            # If the thread never saved a session of its own, the item still holds the job's
            # shared one. It must be forked, never resumed: other items share it.
            payload.update(thread_ts=item["slack_thread_ts"], channel=item["slack_channel"],
                           session_id=item["session_id"], fork=bool(item["session_is_shared"]))
        # No thread yet: a clean session. The prompt carries the item; a job's shared session is not forked in.
        elif item["session_id"] and not item["session_is_shared"]:
            payload.update(session_id=item["session_id"], fork=False)

        result, error = _call_bot(payload)
        if error:
            notepad.log_event("act_failed", actor=actor, item_id=item_id,
                              detail={"error": error, "typed": bool(typed), "bot_url": BOT_ACT_URL})
            return _reply(person, False, ERROR_NOT_STARTED, 502)

        if (item["slack_channel"], item["slack_thread_ts"], item["status"]) != (
                result["channel"], result["thread_ts"], "working"):
            notepad.attach_session(item_id, channel=result["channel"], thread_ts=result["thread_ts"],
                                   status="working", actor=actor)
        notepad.log_event("act_started", actor=actor, item_id=item_id,
                          detail={"mode": result.get("mode"), "typed": bool(typed), "fork": payload["fork"],
                                  "instruction": instruction[:500]})
        if item["kind"] == "someday":
            # they acted on it, so it is no longer for someday; if the thread hands it back it shows under Needs you
            try:
                notepad.promote_item(item_id, actor=actor)
            except notepad.Refused as e:
                app.logger.warning("could not promote item %s: %s", item_id, e)
        return _reply(person, True, None, 200, id=item_id, started=True,
                      thread=thread_url(result["channel"], result["thread_ts"]))
    finally:
        lock.release()


def tap_prompt(item, typed=None):
    """The first message of the session a tap starts: the template in tap-prompt.md, filled
    from the item's row. -> (the message, the one line Slack shows for it)."""
    person = item["person"]
    details = [("Heading", item["waiting"]), ("Description", item["line"]),
               ("Department", item["department"]), ("Where it stands", item["standing"]),
               ("Waiting since", item["waiting_since"]), ("Link", item["link_url"]),
               ("Thread", thread_url(item["slack_channel"], item["slack_thread_ts"])),
               ("Their own words", item["quote"]),
               ("Suggested action", item["action_label"]),
               ("Instruction for the suggested action", item["action_instruction"])]
    body = "\n".join(f"{k}: {v}" for k, v in details if v and str(v).strip())
    name = person.capitalize()
    clicked = f"{name} wrote - {typed}" if typed else f"{name} clicked - {item['action_label']}"
    with open(TAP_PROMPT, encoding="utf-8") as f:
        text = f.read()
    for k, v in (("PERSON_NAME", name), ("ITEM_ID", str(item["id"])), ("ITEM_DETAILS", body), ("CLICKED", clicked)):
        text = text.replace("{{" + k + "}}", v)
    return text.strip(), clicked


def _recent_start(item_id):
    for e in reversed(notepad.events(item_id=item_id, action="act_started", limit=1)):
        at = _parse_ts(e["at"])
        if at and datetime.now().astimezone() - at < DOUBLE_TAP_WINDOW:
            return e
    return None


def _call_bot(payload):
    """-> (result, None) on success, (None, reason) on any failure."""
    req = urllib.request.Request(BOT_ACT_URL, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("error")
        except ValueError:
            detail = None
        return None, f"bot answered {e.code}: {detail or e.reason}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, f"bot unreachable: {e}"
    if not (isinstance(data, dict) and data.get("ok") and data.get("channel") and data.get("thread_ts")):
        return None, f"bot answered without a thread: {str(data)[:200]}"
    return data, None


def _reply(person, ok, error, code, **extra):
    if _wants_json():
        return jsonify({"ok": ok, "error": error, **extra}), code
    return redirect(f"/{person}", code=303)


if __name__ == "__main__":
    from waitress import serve
    port = int(os.environ.get("NOTEPAD_PAGE_PORT", "8950"))
    print(f"notepad page on 0.0.0.0:{port}, db {notepad.db_path()}, bot {BOT_ACT_URL}", flush=True)
    serve(app, host="0.0.0.0", port=port, threads=8)
