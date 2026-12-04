# File Explorer

A self-contained file browser for your AI employee's machine. Browse, edit, move and trash files, render markdown, comment on documents, read every Claude Code session, and steer launchd scheduled tasks — from any browser on your Tailscale network.

Two Python files (`server.py`, plus `calls.py` for voice-call transcripts). Dependencies: Flask and Waitress.

## Quick start

```bash
pip install flask waitress
python3 fetch_vendor.py   # optional, once: fonts and JS libraries into ./vendor
python3 server.py
# → File Explorer running on port 8888
```

Open `http://<machine-name>:8888` from any device on your tailnet.

`fetch_vendor.py` downloads the fonts, highlight.js, marked, Turbo and CodeMirror into `./vendor` (git-ignored, about 1.6 MB) so pages load without any CDN. Skip it and the server falls back to CDN tags and says so on stderr. To change a library version or add a font, edit `fetch_vendor.py`, run it, restart.

## Who gets in

The server only answers this machine and Tailscale addresses; everything else gets a 403. It serves your whole home directory with no login, so keep it that way unless you know who is on the network. To let another range in, set `FILE_EXPLORER_ALLOWED_NETS`.

Inside the tailnet, visitors are sorted into rings by Tailscale IP. Copy `users.json.example` to `users.json` next to `server.py` and put your own addresses in it (`tailscale ip -4` on each device):

```json
{
  "100.x.x.x": {"name": "You",      "ring": 1},
  "100.x.x.x": {"name": "Teammate", "ring": 2}
}
```

`users.json` is git-ignored, so updating the server never overwrites it. Restart the server after editing it.

**Until you add your own IP there, you are an unlisted visitor.** Unlisted visitors and ring 2+ can browse and edit files (minus `~/.claude`, the memory folder and the bot folder). Conversations, Tasks, Health, Models, the git buttons and the transcript Fork button answer 403 for them. Those are supervisor-only (ring 0 or 1): transcripts contain whatever a session read, and the rest change how the machine runs or start a Claude session.

## Configuration

All settings are environment variables:

| Variable | Default | Description |
|---|---|---|
| `FILE_EXPLORER_BASE_DIR` | `~` (home dir) | Root directory to browse. Every file read and write is confined to it |
| `FILE_EXPLORER_PORT` | `8888` | Port to listen on |
| `FILE_EXPLORER_ALLOWED_NETS` | _(none)_ | Extra networks allowed in besides localhost and Tailscale, comma-separated CIDRs (e.g. `192.168.1.0/24`) |
| `FILE_EXPLORER_NAME` | `Your AI Employee` | Display name shown in the UI (the desk reads "<name>'s Mac") |
| `FILE_EXPLORER_ASSISTANT_NAME` | `FILE_EXPLORER_NAME` | What to call the assistant in transcripts, on the desk and in git-button prompts |
| `FILE_EXPLORER_TASK_PREFIXES` | `com.claude.,com.oneshot.` | Comma-separated launchd label prefixes shown on the Tasks page |
| `FILE_EXPLORER_TASKS_DIR` | `<base>/tasks` | The tasks folder, one sub-folder per label (see "Tasks") |
| `FILE_EXPLORER_LAUNCH_AGENTS_DIR` | `~/Library/LaunchAgents` | Where task plists are linked |
| `FILE_EXPLORER_SELF_LABEL` | `com.claude.file-explorer` | This server's own launchd label; the Tasks page will not pause or restart it |
| `FILE_EXPLORER_EVENT_TRIGGERED_LABELS` | _(none)_ | Labels of jobs that only speak when something is wrong, so silence is not flagged |
| `FILE_EXPLORER_HEARTBEAT_DIR` | _(none)_ | Optional folder of `<task>.touch` / `<task>.jsonl` files that count as a job's last activity |
| `FILE_EXPLORER_CONVERSATIONS_DIR` | `~/.claude/projects/<home path, dashed>` | The Claude Code session-log folder to show on Conversations |
| `FILE_EXPLORER_SCHEDULED_PHRASES` | _(none)_ | Prompt phrases that mark a session as a scheduled run |
| `FILE_EXPLORER_BOT_DIR` | `~/Projects/slack-bot` | Slack bot directory: `bot.py`, `model-config.json`, `.env`, `audit.log`, `.sessions.json` (Models page, Slack deep links, Fork) |
| `FILE_EXPLORER_BOT_PYTHON` | `<bot dir>/venv/bin/python` | Interpreter that can run `bot.py` (Fork posts through it) |
| `FILE_EXPLORER_DM_USERS` | _(none)_ | DM rows on the `/models` page, `U0AAAAAAA:Alice,U0BBBBBBB:Bob` |
| `FILE_EXPLORER_SLACK_USERS` | _(none)_ | Slack IDs shown as names in transcripts, `U0AAAAAAA:Alice` |
| `FILE_EXPLORER_SLACK_TEAM` | _(none)_ | Slack subdomain, for deep links from a transcript back to its thread |
| `FILE_EXPLORER_COMMENT_AUTHORS` | _(none)_ | Names in the comment author picker, `Alice,Bob` |
| `FILE_EXPLORER_TRUST_BATTERY_DIR` | `<base>/trust-battery` | One `<name>.json` per person; the desk shows a battery for each and `/trust` the detail. No files, no batteries, and `/trust` is a 404 |
| `FILE_EXPLORER_CLAUDE_BIN` | `~/.local/bin/claude`, then `PATH` | The Claude Code CLI the git buttons run. Not found: no buttons |
| `FILE_EXPLORER_SEARCH_DB` | _(none)_ | The SQLite file built by this repo's `search/` tool (`database:` in its `config.yaml`). Adds its full-text index to "search inside files" |
| `FILE_EXPLORER_VOICE_URL` | _(none)_ | The voice bridge's call page, e.g. `https://<machine-name>:9443`. Puts a telephone at the foot of the sidebar |
| `FILE_EXPLORER_VOICE_BRIDGE_DIR` | `../../voice-bridge` (this repo's copy) | The voice bridge folder. Its `calls/*.jsonl` records become the Calls tab on Conversations; no folder, no tab |

Example:

```bash
FILE_EXPLORER_NAME="Jarvis" \
FILE_EXPLORER_PORT=9000 \
FILE_EXPLORER_BOT_DIR=~/claude-home-base \
python3 server.py
```

## Pages

| Page | What it is |
|---|---|
| `/` | **The desk.** A sheet listing what changed recently (one row per project), a lamp that is lit while a session is running, and the trust batteries |
| `/browse/<path>` | Directory listings and file views. `/browse` alone is the base directory |
| `/raw/<path>` | The file itself. `?download=1` forces a download; audio and video can be seeked |
| `/new` | Creates a note in `<base>/notes` and opens it in the editor. `/new?title=Pricing` names it. A note left blank deletes itself when you leave |
| `/conversations` | Every Claude Code session, with People / Automated / Calls tabs, 200 rows at a time |
| `/conversations/<id>` | One transcript. `/conversations/call/<thread_ts>` is one voice call |
| `/tasks`, `/tasks/<label>` | Scheduled tasks: a list of what stopped and what runs next, a 24-hour "Day view" dial, and a page per task (supervisors) |
| `/health` | Swap, free memory, kernel pressure and memory by executable, read once per page load (supervisors) |
| `/models` | Which model and effort answers in each Slack channel and DM (supervisors) |
| `/trust` | Trust battery cards with the reasoning behind the latest change |

## Features

### Files

- **Directory listings** with a filter box, name/size/modified sort, and a checkbox per row. A folder's "modified" is the newest change anywhere inside it, not the folder's own mtime. Hidden entries fold into one "N hidden items · show" line.
- **New file** button above every listing (key `n`). A bare name gets `.md`; the file opens in the editor.
- **Move and trash.** Select rows (`x`, shift-click for a range), then `m` to move with a folder picker or `#` to trash. Collisions are refused, never overwritten. Trash is a move to `<base>/.Trash`, so with the default base it is the macOS Trash.
- **Every text file is editable**, not just markdown, in a CodeMirror editor that loads on first use. If a file changes on disk while you edit, Save offers "Overwrite anyway / Reload file". Writes are atomic and refuse read-only files.
- **Markdown** renders with a frontmatter drawer, syntax-highlighted code, scrollable tables and a table-of-contents rail. The header shows lines, characters and an estimated Claude token count.
- **HTML files** open full-window under one slim bar, with a Render/Code toggle. Select text on the rendered page and click the pencil to edit it in place; the server rewrites only the changed characters in the source file.
- **Images, video and audio** show on the page; anything else gets a page with size, date and a Download link.
- **Git strip** above listings inside a repository: branch (click to switch), ahead/behind, changed-file count, last commit, and a badge per changed row. Supervisors also get intent buttons (commit, make a PR, pull from main, update from main, discard changes, and a free-text "tell it…"). Each starts a `claude -p --dangerously-skip-permissions` session in the repo with the instruction from `intents/<name>.md` and streams its progress into the page. Edit those files to change what a button means.
- **Search** (Cmd+K): a background index of every file name under the base directory, rebuilt every 5 minutes, plus conversations. "Search inside files" greps the newest text files in `work`, `notes`, `briefs` and `tasks`, and reads the `search/` index when `FILE_EXPLORER_SEARCH_DB` is set.

### Comments

- **On markdown**: select prose in a rendered `.md` file and leave a note in the margin rail. Comments can be replied to, resolved and reopened, and can be added while the file is open in the editor. On narrow screens the rail becomes numbered markers and a bottom sheet. Comments whose text was edited away are shown as "text changed", not dropped.
- **On rendered HTML**: open any `.html` file, hit **Comment**, and click an element to pin a note to it.
- Both kinds live in a `<file>.comments.json` sidecar (the file itself is never touched) and share one endpoint, so your AI can address them. Worth putting in its `CLAUDE.md`:

```bash
curl -s "http://<host>:8888/comments?path=/abs/file.md"
curl -s -X POST "http://<host>:8888/comments" -H "Content-Type: application/json" \
  -d '{"path":"/abs/file.md","action":"reply","id":"<id>","comment":"...","author":"<name>"}'
curl -s -X POST "http://<host>:8888/comments" -H "Content-Type: application/json" \
  -d '{"path":"/abs/file.md","action":"resolve","id":"<id>"}'   # or "delete", "delete_reply" with "reply_id"
```

### Conversations

- **Index** opens on People (Slack threads and terminal sessions); Automated and Calls are tabs. Automated runs are titled by their job's name. Live sessions carry a dot. Rows load 200 at a time as you scroll.
- **Transcripts** render thinking, tool calls with diffs, skill loads and tool results by kind; full tool input and output load when you expand them. An `Agent` call links to the subagent's own transcript. Long sessions load older messages as you scroll, and a running session streams new messages in.
- **Session stats** in the header: tokens in and out (deduplicated, subagents included), cache share, active time, tool calls, files and lines written.
- **Fork** (supervisors): hover a human turn and click `fork`. The session is copied up to just before that message under a new id, and `bot.py --channel <id> <text> --session-id <new id>` posts a message in the original Slack channel; replying there resumes the copy. Needs `FILE_EXPLORER_BOT_DIR` to point at the bot and a line for the session in its `audit.log`; otherwise the button is not drawn.
- **Voice calls**: each `calls/<thread_ts>.jsonl` the voice bridge writes becomes a row under Calls and a timeline page showing the caller, the voice model, and the Claude session's turns and tool calls. A recording saved beside the record plays on the page if the bridge folder is inside the base directory.

### Tasks

The page reads the layout in [`jobs/README.md`](../../jobs/README.md): one folder per launchd label under `~/tasks`.

```
~/tasks/<label>/
    task.plist     # symlinked into ~/Library/LaunchAgents/ when loaded
    run.sh         # the wrapper launchd runs
    prompt.md      # the claude prompt, verbatim
    logs/          # launchd.out, launchd.err, run.log
~/tasks/_archive/<label>/   # retired tasks
```

- A folder with a LaunchAgents symlink that `launchctl list` knows is loaded; a symlink launchd does not know is paused; a folder with no symlink is disabled; a folder under `_archive` is retired. Real (non-symlink) plists in LaunchAgents with a task prefix are shown as always-on services.
- **List view**: what has stopped, what is left over, what runs next. **Day view**: every job on a 24-hour dial.
- **Task page**: schedule, state, a 14-day record, the prompt, each run's outcome with tokens, model and duration, and log tails. Runs are matched to sessions by the opening of the prompt.
- **Steering** (supervisors): edit `prompt.md`, edit the schedule (rewrites only `StartCalendarInterval` / `StartInterval` in `task.plist`, then reloads the job if it was loaded), and pause, resume, load or restart through `launchctl`. Times are local and written exactly as typed.
- Descriptions come from `TASK_DESCRIPTIONS` in `server.py`, else the wrapper's header comment, else the first sentence of the prompt.

Jobs still in the older `~/scripts/<job>.sh` + plist layout appear when their label has a configured prefix, but only tasks in a `~/tasks` folder can be edited.

### Models

Which model and effort answers in each Slack channel and DM, plus an optional per-model prompt with a repeat cadence. Edits the bot's `model-config.json` (autosaving, validated, backed up to `.model-config-history/`); the bot picks changes up on the next spawn. The default row is a dropdown once `model-config.json` names a `default_model`.

### Navigation & power-user features

- **Cmd+K / Ctrl+K search palette** — jump to any file, folder or conversation; arrow keys to move, Enter to open, Esc to close
- **Keyboard navigation** — `j`/`k` to move between rows, Enter to open, `h`/Backspace to go up a directory, `g`-chords (`gh` home, `gt` tasks, `gc` conversations, `gd` diary), and `?` for a shortcuts overlay
- **Minimap & table-of-contents rails** — on wide screens, a right-hand rail lists the user turns in a conversation (or the headings in a long markdown doc) with scroll-spy highlighting
- **Per-page browser titles** and an amber open-book favicon
- **Collapsible sidebar** — click its right edge; collapsed it is a rail of icons. File pages start collapsed, other pages open, each remembered
- **Mobile** — every page fits a 390px screen; the sidebar becomes a drawer
- **No full page reloads** — Turbo Drive swaps pages in place; shared CSS and JS are sent once and responses are gzipped

## Routes

Pages are listed above. The JSON endpoints, for scripts and for your AI:

| Route | Method | Purpose |
|---|---|---|
| `/save` | POST | Write a text file `{path, content, expected_mtime?}` |
| `/api/fs/new` | POST | Create an empty file `{dir, name}` |
| `/api/fs/move` | POST | Move `{paths: [...], dest}` |
| `/api/fs/trash` | POST | Move `{paths: [...]}` to the trash |
| `/api/fs/dirs` | GET | Subfolders of `?path=`, for the move picker |
| `/api/html/edit` | POST | Splice text edits into an `.html` source file |
| `/api/notes/discard` | POST | Delete a blank `/new` note |
| `/comments` | GET, POST | Read and change a file's comments |
| `/api/search`, `/api/search/inside` | GET | File-name and in-file search, `?q=` |
| `/api/conversations/rows` | GET | The next page of the conversations index |
| `/api/conversations/<id>/messages`, `/live`, `/block/<msg>/<block>`, `/stats` | GET | Transcript pages, live tail, one full block, session totals |
| `/api/conversations/<id>/fork/<msg>` | POST | Fork a session at a message (supervisors) |
| `/tasks/<label>/prompt`, `/schedule`, `/state` | POST | Edit a task's prompt or schedule; pause, resume, restart (supervisors) |
| `/api/git/branches`, `/api/git/run`, `/api/git/intent*` | GET, POST | Branch list, branch switch, intent buttons (supervisors) |
| `/models` | POST | Save the bot's model config (supervisors) |
| `/api/trust-battery` | GET | Trust battery state as JSON |
| `/_s/<name>` | GET | The shared CSS and JS, content-hashed and cached for a year |

File writes resolve symlinks first and refuse anything outside `FILE_EXPLORER_BASE_DIR`.

## Run it under launchd

The server is an always-on service, not a task: its plist is a real file in `~/Library/LaunchAgents` with `KeepAlive`, labelled to match `FILE_EXPLORER_SELF_LABEL` (default `com.claude.file-explorer`). Set `WorkingDirectory` to your home directory and put the environment variables above in the plist's `EnvironmentVariables`.

## Task descriptions

To add human-readable descriptions for your scheduled tasks, edit the `TASK_DESCRIPTIONS` dict in `server.py`:

```python
TASK_DESCRIPTIONS = {
    'com.claude.morning-brief': 'Sends a morning briefing to the team',
    'com.claude.daily-diary': 'Writes an introspective diary entry',
}
```
