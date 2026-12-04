"""The bot's Slack App Home tab.

One published view per person: machine health, model routing, their brief.
Slack never pushes this — we re-publish it, on open and after any change.

Every section renders only when its source exists:

    Health   RESOURCE_WATCHDOG_PATH points at a resource-watchdog.py that is there
    Models   model-config.json exists next to this file and lists "models"
    Brief    HOME_TAB_BRIEFS has an entry for the person

    python home_tab.py [USER_ID ...]   # publish once, without restarting the bot
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

CONFIG_PATH = BASE / "model-config.json"

# Who gets a tab. Empty = anyone who opens it, the same rule the bot uses.
AUTHORIZED_USERS = set(
    u.strip() for u in os.environ.get("AUTHORIZED_USERS", "").split(",") if u.strip()
)

# Base URL of the file explorer (misc/file-explorer), as people's browsers reach
# it, e.g. http://your-mac:8888. Empty = no link buttons to its pages.
EXPLORER = os.environ.get("FILE_EXPLORER_URL", "").strip().rstrip("/")

# The resource watchdog (jobs/resource-watchdog) is the one place the memory
# and process numbers are measured; the tab imports it rather than copy it.
WATCHDOG_PATH = os.path.expanduser(os.environ.get("RESOURCE_WATCHDOG_PATH", "").strip())

# Base URL of the notepad page (notepad/page); a person's page is <base>/<name>.
NOTEPAD_PAGE_URL = os.environ.get("NOTEPAD_PAGE_URL", "").strip().rstrip("/")

MAX_ITEMS = 5
# A view takes at most 100 blocks. The rest of the tab uses about 25.
MAX_ROOMS = 60


def _parse_briefs(raw):
    """HOME_TAB_BRIEFS: "USER_ID=~/brief-alice.md,USER_ID=notepad:bob".

    A path is a markdown brief; "notepad:<name>" reads that person's notepad.
    """
    briefs = {}
    for pair in raw.split(","):
        user_id, _, source = pair.strip().partition("=")
        user_id, source = user_id.strip(), source.strip()
        if not user_id or not source:
            continue
        if source.startswith("notepad:"):
            briefs[user_id] = {"notepad": source[len("notepad:"):].strip()}
        else:
            briefs[user_id] = {"brief": Path(os.path.expanduser(source))}
    return briefs


BRIEFS = _parse_briefs(os.environ.get("HOME_TAB_BRIEFS", ""))


def is_authorized(user_id):
    return not AUTHORIZED_USERS or user_id in AUTHORIZED_USERS


def notepad_bin():
    """Path of the `notepad` command, or "" when the notepad is not installed.

    NOTEPAD_BIN, then PATH, then the copy that ships next to this file.
    """
    explicit = os.path.expanduser(os.environ.get("NOTEPAD_BIN", "").strip())
    if explicit:
        return explicit if os.path.isfile(explicit) else ""
    found = shutil.which("notepad")
    if found:
        return found
    local = BASE / "notepad" / "bin" / "notepad"
    return str(local) if local.is_file() else ""


# --- data ------------------------------------------------------------------

def _watchdog():
    spec = importlib.util.spec_from_file_location("resource_watchdog", WATCHDOG_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_brief(path):
    """Counts per section plus the headline of each open Needs Human item."""
    if not path.exists():
        return {"human": [], "assistant": 0, "missing": True}

    section, human, assistant = None, [], 0
    for line in path.read_text().splitlines():
        if line.startswith("### "):
            section = line[4:].strip()
        elif line.startswith("- [ ] "):
            if section == "Needs Human":
                bold = re.search(r"\*\*(.+?)\*\*", line)
                human.append(bold.group(1) if bold else line[6:120])
            elif section == "Assistant-handleable":
                assistant += 1
    return {"human": human, "assistant": assistant, "missing": False}


def read_notepad(person):
    """Same shape as read_brief, read from the notepad command."""
    command = notepad_bin()
    if not command:
        return {"human": [], "assistant": 0, "missing": True}
    try:
        out = subprocess.run([command, "list", "--for", person, "--json"],
                             capture_output=True, text=True, timeout=10)
        items = json.loads(out.stdout)
    except Exception:
        return {"human": [], "assistant": 0, "missing": True}
    if not isinstance(items, list):
        return {"human": [], "assistant": 0, "missing": True}
    human = [f"{i['waiting']}: {i['line']}" for i in items if i.get("status") == "open"]
    working = sum(1 for i in items if i.get("status") == "working")
    return {"human": human, "assistant": working, "missing": False}


def read_mac_battery():
    """Charge percent and state ('charging' / 'discharging' / 'charged') from pmset."""
    try:
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:
        return None
    m = re.search(r"(\d+)%;\s*([\w ]+?);", out)
    if not m:
        return None
    return {"pct": int(m.group(1)), "state": m.group(2).strip(),
            "ac": "AC Power" in out}


def load_config():
    """model-config.json, or {} when it is missing or unreadable."""
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError):
        return {}


def save_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2) + "\n")


# --- blocks ----------------------------------------------------------------

def _truncate(text, limit=150):
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link_button(label, url):
    return {"type": "button", "text": {"type": "plain_text", "text": label}, "url": url}


def brief_blocks(user_id):
    person = BRIEFS.get(user_id)
    if not person:
        return []
    brief = read_notepad(person["notepad"]) if person.get("notepad") else read_brief(person["brief"])
    blocks = [{"type": "header",
               "text": {"type": "plain_text", "text": "Today's brief"}}]

    if brief["missing"]:
        return blocks + [{"type": "section",
                          "text": {"type": "mrkdwn", "text": "_No notepad on file yet._"}}]

    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
        "text": f"*{len(brief['human'])}* need you · *{brief['assistant']}* on me"}]})

    for title in brief["human"][:MAX_ITEMS]:
        blocks.append({"type": "section",
                       "text": {"type": "mrkdwn", "text": f"• {_truncate(title)}"}})

    rest = len(brief["human"]) - MAX_ITEMS
    if rest > 0:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"_and {rest} more_"}]})

    if person.get("notepad") and NOTEPAD_PAGE_URL:
        blocks.append({"type": "actions", "elements": [
            _link_button("Open notepad", f"{NOTEPAD_PAGE_URL}/{person['notepad']}")]})
    elif person.get("brief") and EXPLORER:
        blocks.append({"type": "actions", "elements": [
            _link_button("Open full brief", f"{EXPLORER}/browse{person['brief']}")]})
    return blocks


def health_blocks():
    if not WATCHDOG_PATH or not os.path.isfile(WATCHDOG_PATH):
        return []
    wd = _watchdog()
    snap = wd.memory_snapshot()
    consumers = wd.consumer_totals()

    def dot(value, warn, crit, higher_is_worse=True):
        if value is None:
            return "⚪"
        bad = value > crit if higher_is_worse else value < crit
        mid = value > warn if higher_is_worse else value < warn
        return "🔴" if bad else "🟡" if mid else "🟢"

    swap, free = snap["swap_pct"], snap["free_pct"]

    def disk_text():
        # On macOS the Data volume is where everything lives; decimal GB, as Finder shows it.
        volume = "/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"
        try:
            usage = shutil.disk_usage(volume)
        except OSError:
            return "⚪ unknown"
        free_gb, total_gb = usage.free / 1e9, usage.total / 1e9
        # Red under 15% free, yellow under 40%.
        free_pct = 100 * usage.free / usage.total
        return f"{dot(free_pct, 40, 15, False)} {free_gb:.0f} GB free of {total_gb:.0f} GB"

    def battery_text():
        b = read_mac_battery()
        if not b:
            return "⚪ unknown"
        # Lid-closed server: what matters is whether it is on mains, then the charge.
        colour = "🔴" if b["pct"] < 20 and not b["ac"] else "🟡" if not b["ac"] else "🟢"
        return f"{colour} {b['pct']}% · {'on mains, ' + b['state'] if b['ac'] else b['state']}"

    fields = [
        {"type": "mrkdwn", "text": f"*Swap in use*\n{dot(swap, 70, 90)} {swap}%"},
        {"type": "mrkdwn", "text": f"*Memory free*\n{dot(free, 25, 10, False)} {free}%"},
        {"type": "mrkdwn", "text": f"*Disk space*\n{disk_text()}"},
        {"type": "mrkdwn", "text": f"*Battery*\n{battery_text()}"},
    ]

    top = consumers[0] if consumers else None
    # top[1] is RSS summed across every process sharing that executable name, so
    # name the process count too: "claude at 5325 MB" reads as one giant process
    # when it is five sessions of about 1 GB.
    if top:
        procs = f" across {top[2]} processes" if top[2] > 1 else ""
        note = f"largest consumer: {top[0]} at {top[1] // 1024} MB{procs}"
    else:
        note = "ps returned nothing"

    buttons = [{"type": "button", "action_id": "home_healthcheck",
                "text": {"type": "plain_text", "text": "Clean up resources"},
                "style": "primary"}]
    if EXPLORER:
        buttons.insert(0, _link_button("Open health page", f"{EXPLORER}/health"))

    return [
        {"type": "header", "text": {"type": "plain_text", "text": "Health"}},
        {"type": "section", "fields": fields},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": note}]},
        {"type": "actions", "elements": buttons},
    ]


def _model_select(action_id, models, current):
    def option(model):
        return {"text": {"type": "plain_text", "text": model}, "value": model}

    element = {"type": "static_select", "action_id": action_id,
               "options": [option(m) for m in models]}
    if current in models:
        element["initial_option"] = option(current)
    return element


def _default_model(config):
    """What a room with no override gets: the config's default_model, else the
    CLI default from ~/.claude/settings.json."""
    if config.get("default_model"):
        return config["default_model"]
    try:
        settings = json.loads((Path.home() / ".claude" / "settings.json").read_text())
        return settings.get("model") or ""
    except Exception:
        return ""


def _list_rooms(client):
    """Every DM and channel the bot lives in — (kind, id, label, dm_user_id)."""
    rooms = []
    try:
        ims = client.conversations_list(types="im", limit=200)["channels"]
        for im in ims:
            uid = im.get("user", "")
            if not uid or im.get("is_user_deleted"):
                continue
            try:
                u = client.users_info(user=uid)["user"]
            except Exception:
                continue
            if u.get("is_bot") or uid == "USLACKBOT":
                continue
            rooms.append(("dm", uid, u.get("real_name") or uid, uid))
    except Exception:
        pass

    try:
        chans = client.conversations_list(
            types="public_channel,private_channel", exclude_archived=True, limit=500)["channels"]
        for ch in chans:
            if ch.get("is_member"):
                rooms.append(("channel", ch["id"], f"#{ch['name']}", None))
    except Exception:
        pass

    rooms.sort(key=lambda r: (r[0] != "dm", r[2].lower()))
    return rooms


def model_blocks(user_id, client=None):
    config = load_config()
    # Slack takes at most 100 options in a select.
    models = [m for m in config.get("models") or [] if isinstance(m, str)][:100]
    if not models:
        return []
    default_model = _default_model(config)
    default_effort = config.get("default_effort") or "medium"
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": "Models"}}]

    rooms = _list_rooms(client) if client else []
    if not rooms:  # no client (CLI) — fall back to configured rooms only
        rooms = [("dm", uid, s.get("name") or uid, uid)
                 for uid, s in config.get("dm_users", {}).items()]
        rooms += [("channel", cid, s.get("name") or cid, None)
                  for cid, s in config.get("channels", {}).items()]

    for kind, room_id, label, dm_uid in rooms[:MAX_ROOMS]:
        scope = "dm_users" if kind == "dm" else "channels"
        settings = config.get(scope, {}).get(room_id, {})
        model = settings.get("model")
        effort = settings.get("effort") or default_effort
        tag = "override" if model else "default"
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*{label}*\n{effort} effort · {tag}"},
            "accessory": _model_select(f"home_model::{scope}::{room_id}", models,
                                       model or default_model),
        })

    note = "Applies to the next thread — a live thread keeps its model until it idles out."
    if len(rooms) > MAX_ROOMS:
        note += f" {len(rooms) - MAX_ROOMS} more rooms are not shown; edit model-config.json for those."
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": note}]})
    if EXPLORER:
        blocks.append({"type": "actions", "elements": [
            _link_button("Full model config", f"{EXPLORER}/models")]})
    return blocks


def build_view(user_id, client=None):
    now = datetime.now()
    blocks = [{"type": "context", "elements": [{"type": "mrkdwn",
        "text": f"Read at {now.strftime('%-H:%M')} on {now.strftime('%-d %B')} — reopen this tab for a fresh one."}]}]
    sections = (health_blocks, lambda: model_blocks(user_id, client), lambda: brief_blocks(user_id))
    for build in sections:
        try:
            section = build()
        except Exception:
            # One broken source (a watchdog that will not import, a corrupt
            # brief) must not blank the whole tab.
            section = []
        if section:
            blocks += [{"type": "divider"}] + section
    if len(blocks) == 1:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
            "text": "_Nothing to show yet. Add a model-config.json next to the bot to pick models here._"}})
    return {"type": "home", "blocks": blocks}


# --- publishing ------------------------------------------------------------

def publish(client, user_id):
    if not is_authorized(user_id):
        return
    client.views_publish(user_id=user_id, view=build_view(user_id, client))


def handle_model_change(client, user_id, action_id, model):
    """A dropdown on the Home tab picked a new model. Persist, then re-publish."""
    if not is_authorized(user_id):
        return
    _, scope, key = action_id.split("::")
    config = load_config()
    # Only write what the tab itself could have offered.
    if scope not in ("dm_users", "channels") or model not in (config.get("models") or []):
        return
    config.setdefault(scope, {}).setdefault(key, {})["model"] = model
    save_config(config)
    publish(client, user_id)


if __name__ == "__main__":
    import sys
    from slack_sdk import WebClient

    client = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    targets = sys.argv[1:] or sorted(AUTHORIZED_USERS)
    if not targets:
        sys.exit("usage: home_tab.py USER_ID [USER_ID ...]  (or set AUTHORIZED_USERS)")
    for target in targets:
        publish(client, target)
        print(f"published home tab for {target}")
