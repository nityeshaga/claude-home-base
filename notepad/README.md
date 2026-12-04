# Notepad

One record of what each person needs to see from your AI, with the rules enforced in code.

An AI that runs all day produces more than anyone wants to read. Left to judgment, the list of "things you should know" grows until it is ignored. The notepad is a small SQLite database with a `notepad` command in front of it. The command refuses an item that does not earn its place, so the list stays short without anyone having to remember to keep it short.

There are three parts:

| Part | Where | What it does |
|---|---|---|
| The command | `bin/notepad`, `notepad.py`, `schema.sql` | Every read and write. The rules live here. |
| The page | `page/` | A deck of cards over the notepad, one URL per person. A tap starts a Claude session in Slack. |
| The bot's entry point | `POST /command-center/act` in `bot.py` | What the page calls to start or resume that session. |

The command works on its own. The page needs the Slack bot from this repo.

## Install the command

Python 3, standard library only.

```bash
ln -s ~/claude-home-base/notepad/bin/notepad ~/.local/bin/notepad
cp ~/claude-home-base/notepad/config.json.example ~/claude-home-base/notepad/config.json   # then edit the names
notepad list --for alice
```

The database is created on first use at `notepad/notepad.db`. Set `NOTEPAD_DB` to put it elsewhere. Never write to it with raw SQL: the command logs every change, and raw SQL does not.

`config.json` lists who has a notepad. Without the file, the command accepts any name.

| Key | Used by | What it is |
|---|---|---|
| `people.<name>` | command, page | Who has a notepad |
| `people.<name>.slack_user_id` | page | Whose DM a tap opens a thread in |
| `assistant_name` | page | What the page calls your AI |
| `slack_workspace` | page | The subdomain in `<workspace>.slack.com`. Turns threads into links. |
| `closed_ledger` | command | Path of the closed-topics ledger. Default `~/closed-items.md`. |
| `hooks_dir` | command | Optional. See "Close hooks". |

## Use

Something needs a person, and someone is waiting on them:

```bash
notepad add --for alice --by agent:email --waiting "Mom" \
  --line "Mom wrote three times about the trip dates" \
  --action "Draft replies for me::Draft a reply to each of Mom's three emails about the trip dates. Do not send."
```

The person asked for something to be remembered:

```bash
notepad add --for alice --by alice --line "Look at the pricing page copy" --quote "put the pricing copy on my notepad"
notepad add --for alice --by alice --line "Try the new search index" --quote "someday" --someday
```

They handled it, or want it gone:

```bash
notepad done 42 --how handled
notepad dismiss 42
```

What is on it:

```bash
notepad list --for alice          # open items, most important first
notepad list --for alice --all    # everything: open and closed, someday items tagged
notepad show 42
notepad log --item 42             # every change ever made to it
```

Every command takes `--json`. Exit codes: 0 ok, 2 refused (the reason is printed), 1 error. `notepad --help` lists the rest: `update`, `promote`, `attach`, `seen`, `dismissals`, `prefs`, `event`, `run`.

On Python older than 3.12, `notepad prefs` wants its options last: `notepad prefs set dm_time 08:00 --for alice`.

## The seven rules

These live in `notepad.py`. An agent cannot talk its way past them.

1. **Entry test.** An item added by an agent is refused unless it names who is waiting, one short line, a button label, and the full instruction behind the button. If nobody is waiting, it does not go on the notepad.
2. **A person's own item needs only a line.** A session adding it for them must pass their words with `--quote`.
3. **Closed topics stay closed.** An item is refused if it matches a row for that person in the closed-topics ledger. See below.
4. **Kill switch.** With `NOTEPAD_READONLY_FOR=alice` in its environment, a job cannot write to Alice's notepad at all. Use it for cleanup and maintenance jobs.
5. **Every change is logged.** Each write appends one row to `events` in the same transaction. Events cannot be updated or deleted.
6. **One open item per source.** Adding again with the same `--source` updates the open item instead of creating a second one.
7. **Closing records how and why.** `handled`, `dismissed`, `evidence`, `superseded`, `stale`.

When the command refuses, do not rephrase the item to get it through. The refusal is the answer.

## Closed topics

A person says "this is done, stop bringing it up." Deleting the item does not make that true. It still sits in old notes and the search index, and the next session that reads one of those has no way to know.

The ledger is a markdown table at `~/closed-items.md` (or `closed_ledger` in config):

```markdown
| date | user | match terms | their words |
|---|---|---|---|
| 2026-01-15 | alice | vendor + renewal | "That is settled. Stop bringing it up." |
```

Match terms are AND-ed and matched as lowercase substrings. Keep them narrow. `user` is a name, or `both` for everyone. To close a topic, append a row. Nothing is ever removed.

## Close hooks

Optional. A job that feeds the notepad may want to react the moment a person closes one of its items, for example to put the next one up. Set `hooks_dir` in `config.json`. When a person marks an item handled or dismisses it, the notepad runs `<hooks_dir>/<department>/on-close <item id> <handled|dismissed>` if that file exists and is executable. `<department>` is the item's `--dept`.

The hook runs detached, with `NOTEPAD_DB` set. Its output goes to `<hooks_dir>/on-close.log`. A hook that fails never fails the close.

## The page

`page/` is a deck of cards over the notepad, one URL per person: `http://<this-machine>:8950/<name>`.

Each card has four controls:

| Control | Phone | Keyboard | Effect |
|---|---|---|---|
| The suggested action | Swipe right | → | Starts a Claude session in a Slack thread, in that person's DM |
| "I handled it" | Swipe left | ← | Closes the item as handled. Can be undone for five seconds. |
| Your own instruction | The box under the card | / | Starts a session with what you typed |
| The cross | Top right of the card | X | Dismisses the item. Can be undone for five seconds. |

"Later" (↓) moves to the next card and decides nothing. The list behind the deck shows what needs you, what is in progress, what you have read and left open, what closed since you last looked, and your someday items. A line typed into "Add a note to your notepad" becomes a someday item.

```bash
pip install flask waitress
python3 ~/claude-home-base/notepad/page/server.py
```

Settings, who can reach the page, and the request it sends the bot are in [`page/README.md`](page/README.md).

### Keep the page running (launchd)

Save as `~/Library/LaunchAgents/com.example.notepad-page.plist`. Replace `YOU` and the Python path, then run `launchctl load ~/Library/LaunchAgents/com.example.notepad-page.plist`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.notepad-page</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOU/claude-home-base/venv/bin/python</string>
    <string>/Users/YOU/claude-home-base/notepad/page/server.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/YOU</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>NOTEPAD_PAGE_PORT</key>
    <string>8950</string>
    <key>BOT_ACT_URL</key>
    <string>http://127.0.0.1:3000/command-center/act</string>
    <key>BOT_SESSIONS_JSON</key>
    <string>/Users/YOU/claude-home-base/.sessions.json</string>
    <key>PATH</key>
    <string>/Users/YOU/.local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>/Users/YOU/Library/Logs/notepad-page.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOU/Library/Logs/notepad-page.err.log</string>
</dict>
</plist>
```

The port in `BOT_ACT_URL` is the bot's `PORT`. `BOT_SESSIONS_JSON` is the `.sessions.json` next to `bot.py`. Restart the page after changing `server.py` or `deck.html`: `launchctl kickstart -k gui/$(id -u)/com.example.notepad-page`.

## How the bot uses it

There are two directions.

**Your AI writes to the notepad.** Any session or scheduled job runs the `notepad` command. Tell it how in your `CLAUDE.md`: when something needs a person and someone is waiting, `notepad add`; when the person says they handled it, `notepad done`; when the command refuses, stop.

**The page starts sessions through the bot.** On a tap, the page fills `page/tap-prompt.md` from the item's row and posts it to the bot at `POST /command-center/act`. The bot opens the person's DM, posts one anchor message, and starts a Claude session in that thread with the filled prompt as its first message. The item becomes "in progress" and links to the thread. A second instruction on the same item goes to the same thread and resumes the same session.

The prompt ends by telling the session to run `notepad update <id> --standing "..."` when it stops, and `notepad done <id> --how handled` if the work resolves the item. That is how the card shows where the work stands.

`page/tap-prompt.md` is yours to edit. It is read on every tap. The placeholders are `{{PERSON_NAME}}`, `{{ITEM_ID}}`, `{{ITEM_DETAILS}}` and `{{CLICKED}}`.

## Tests

```bash
cd notepad
python3 -m unittest discover -s tests      # the command and the rules; standard library only
python3 tests/page_e2e.py                  # the page in a real browser, against a stub bot
```

The page test needs `flask`, `waitress` and `playwright` (`playwright install chromium`). It uses ports 8951 and 8961; set `E2E_PAGE_PORT` and `E2E_STUB_PORT` if they are taken.

Every test uses a temporary database, config and ledger, and invented people.
