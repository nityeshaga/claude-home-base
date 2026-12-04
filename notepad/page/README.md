# Notepad page

One page per person over the notepad, drawn as a deck of cards. Open it, see who is waiting on you, swipe.

What the controls do is in [`../README.md`](../README.md). This file covers running it, who can reach it, and what it sends the bot.

## Run

Needs Flask and Waitress, and the Slack bot from this repo running on the same machine.

```bash
pip install flask waitress
cp ../config.json.example ../config.json     # people, their Slack user IDs, your AI's name, your workspace
python3 server.py                            # http://<this-machine>:8950/<name>
```

| Setting | Default | What it is |
|---|---|---|
| `NOTEPAD_PAGE_PORT` | `8950` | Port to listen on |
| `BOT_ACT_URL` | `http://127.0.0.1:3000/command-center/act` | The bot's entry point. Use localhost, never the tunnel URL: the bot refuses relayed requests. |
| `BOT_SESSIONS_JSON` | `~/Projects/slack-bot/.sessions.json` | The bot's thread-to-session map, read only |
| `NOTEPAD_PAGE_HOSTS` | _(none)_ | Extra hostnames the page may be opened under, comma-separated |
| `NOTEPAD_TAP_PROMPT` | `tap-prompt.md` next to `server.py` | The template for a tap's first message |
| `UNDO_MS` | `5000` | How long "I handled it" and the cross can be undone |
| `NOTEPAD_DB`, `NOTEPAD_CONFIG` | next to `notepad.py` | Same as the command |

`/` redirects to the first person in the config. `/health` answers `{"ok": true}` when the database opens.

## Files

| File | What |
|---|---|
| `server.py` | Routes and the view model. Reads and writes only through `notepad.py`. |
| `templates/deck.html` | The shell, plus a plain form for every control when scripts are off |
| `static/deck.js`, `static/deck.css` | The deck: drawing, swipes, keys, undo |
| `tap-prompt.md` | The first message of the session a tap starts. Edit it freely. |

## Who can reach it

A tap starts a session with that person's full permissions, so the page is strict about who is asking:

- It answers only this machine and Tailscale addresses.
- It answers only under `localhost`, this machine's own name, or a name in `NOTEPAD_PAGE_HOSTS`.
- It refuses a form posted from another site.

There is no login. Anyone on your tailnet can open anyone's page.

## What a tap sends the bot

The page builds the whole first message from `tap-prompt.md` and sends it with `verbatim: true`. The bot passes it to the session as written. `display` is the one line the bot shows in Slack in its place.

```
POST http://127.0.0.1:3000/command-center/act
Content-Type: application/json

{ "user_id": "U0AAAAAAA", "item_id": 42,
  "instruction": "<tap-prompt.md, filled>", "verbatim": true,
  "display": "Alice clicked - Draft replies for me",
  "anchor_text": "Mom: Mom wrote three times about the trip dates",
  "thread_ts": null, "channel": null, "session_id": null, "fork": false, "dry_run": false }

-> 200 { "ok": true, "mode": "new" | "resumed", "channel": "D...", "thread_ts": "..." }
-> 400 / 403 / 502 { "ok": false, "error": "..." }
```

| Field | Type | Meaning |
|---|---|---|
| `user_id` | string | Slack user ID of the person, from `config.json` |
| `item_id` | integer | The notepad item |
| `instruction` | string, at most 20000 characters | The first message of the session |
| `verbatim` | boolean | Always `true` from this page: use `instruction` as written, add nothing |
| `display` | string | `<Name> clicked - <button label>` or `<Name> wrote - <their words>` |
| `anchor_text` | string | `<who is waiting>: <the item's line>`. The bot needs it for a new thread. |
| `thread_ts`, `channel` | string or null | Set together when the item already has a thread. The bot posts there and resumes its session. |
| `session_id` | string or null | With a thread: the session to restore if the thread has none. Without a thread: the item's own session, if it has one that is not shared. |
| `fork` | boolean | `true` only with a thread whose session is a job's shared one: copy it, never resume it |
| `dry_run` | boolean | Always `false` from this page |

The page treats the tap as started only when the answer is 200 with `ok`, `channel` and `thread_ts`. On anything else it changes nothing, logs an `act_failed` event, and shows "Could not start this. Nothing was changed." It waits at most 15 seconds, so the bot must answer before the session finishes.

A new tap never forks a job's shared session. The filled prompt carries the item, and the session starts clean.

## Run box

If a scheduled job records its runs with `notepad run start` and `notepad run finish`, the list shows one line about the last run and warns when it failed, is still running, or is more than 26 hours old. With no runs recorded, the page shows neither.

## Fonts

The page is set in Bricolage Grotesque when it is installed, and falls back to the system font. No font files ship here and nothing is fetched from the network.
