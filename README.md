# Claude Home Base

An always-on AI cofounder running on your Mac. DM it in Slack, it responds with full access to your codebase, tools, and context. $200/month flat. You own the whole stack.

## What this is

A complete setup for turning a spare Mac (Mini, MacBook Air, whatever) into a dedicated AI server:

- **Slack bot** that wraps Claude Code's CLI — DM it or @mention it in channels
- **Cloudflare Tunnel** for production-grade Slack integration (HTTP Events API, not Socket Mode)
- **Plugin marketplace** with skills for creative direction, coding, image generation, brainstorming, and more
- **Identity system** — your AI writes its own personality, keeps a diary, compounds over time
- **Setup guide** — step-by-step, with dark mode, interactive checklists, and concept explainers

## What you need

- A Mac you can leave running (Mac Mini, old MacBook Air, etc.)
- [Claude Code Max subscription](https://claude.ai) ($200/month)
- A Slack workspace
- A domain whose DNS is on Cloudflare, for the tunnel (any domain works)
- A free [Tailscale](https://tailscale.com) account, to reach the Mac's pages from your own devices

## Quick start

1. **Follow the setup guide** at **[nityeshaga.github.io/claude-home-base](https://nityeshaga.github.io/claude-home-base/)** — it walks you through everything step by step. If your own coding agent is doing the setup, give it [`SETUP.md`](SETUP.md): the same path, with each step marked as yours or the agent's and a check after each one
2. **Set up hardware** — plug in your Mac, configure it for always-on use
3. **Deploy the Slack bot** — Cloudflare Tunnel + Flask, production-standard
4. **Install the starter kit** — Phase 4 of the guide has you paste one prompt into Claude Code. It clones this repo, installs plugins, asks you a few questions, and writes its own identity. You watch it come alive.

## What's in the box

```
bot.py                  # Slack bot (Flask + HTTP Events API)
bot_codex.py            # Optional Codex backend (drives `codex app-server` instead of Claude)
home_tab.py             # The bot's Home tab in Slack: model pickers, machine health, notepad summary
claude_accounts.py      # Optional: run on several Claude subscriptions, moving off one that hits its limit
claude-account-env.sh   # The same account pick for scheduled jobs (source it before `claude -p`)
SETUP.md                # The setup path as a runbook for an agent
index.html              # Setup guide (GitHub Pages)
CLAUDE.md.example       # Template for your AI's operations manual
identity.md             # Your AI's soul (principles + self-authored identity)
about-you-and-how-you-came-to-life.md  # Origin story template
.env.example            # Configuration template
model-config.json.example  # Per-channel/DM model + effort config template
settings.json.example   # Claude Code settings template (permissions, plugins)
requirements.txt        # Python dependencies

misc/file-explorer/     # Web file browser: edit and comment on files, read session transcripts, edit scheduled tasks, pick models
search/                 # Hybrid keyword + vector search over local files and conversation logs
jobs/                   # Scheduled (launchd) jobs, one folder per task: daily diary, resource watchdog, search index
notepad/                # What is waiting on each person: a `notepad` command with the rules in code, and a page to act from
hooks/                  # Claude Code hooks that block pushes and commits under the wrong person's identity
trust-battery/          # Nightly judge that sets how much autonomy your AI gets per person
voice-bridge/           # Call your AI: browser or Telegram voice → GPT-Live → the same Claude sessions (see voice-bridge/README.md)

plugins/
├── coding/             # Precision coding tools
│   └── skills/
│       └── make-precise-ui/  # Pixel-perfect UI from Figma designs
├── creative/           # Creative direction, writing, brainstorming
│   └── skills/
│       ├── creative-lead/    # Creative direction for any project
│       ├── explorable-explanations/  # Topic → tree of no-scroll, single-viewport interactive pages
│       ├── fried-ux-review/  # Adversarial UX review on Jason Fried's obvious / easy / possible rubric
│       ├── create-zine-comic/  # Comic-book-style zines that explain a concept
│       ├── demo-video/       # Product demo videos through a gated taste workflow
│       ├── lets-brainstorm/  # Timed coaching sessions
│       ├── help-me-write/    # Collaborative writing (keeps your voice)
│       ├── help-me-write-like-laura/  # An interview that pulls stories out of your work, written in your words
│       ├── video-explainer/  # Narrated explainer videos built on real material
│       ├── tutorial-to-booklet/  # HTML tutorial → print-ready PDF (A5 booklet or A4), playables captured as frames
│       └── interview-me/     # Timed discovery interviews
├── more-ai/            # Gemini and OpenAI image generation, thinking
│   └── skills/
│       ├── gemini-imagegen/
│       ├── openai-imagegen/
│       └── gemini-thinking/
└── chief-of-staff/     # Inboxes, daily briefs, action tracking
    └── skills/
        └── briefing/         # Email triage, brief delivery, notepads
```

## Architecture

```
You (anywhere) → Slack → Cloudflare Tunnel → Your Mac → Claude Code CLI
                                                          ↓
                                              CLAUDE.md + identity.md
                                              + plugins + skills
                                              + full filesystem access
```

## Voice (optional)

[`voice-bridge/`](voice-bridge/) adds a second medium into the same AI: a phone page in the browser, or a Telegram call, answered by OpenAI's GPT-Live in client-delegation mode with a Claude Code session as the brain. One call is one Slack DM thread and one fresh Claude session, so anything visual lands in the thread and replying there afterwards continues the call. See its README for the architecture, setup and the Telegram caveat.

## Codex backend (optional)

The bot's default brain is Claude Code. You can also point individual rooms at
OpenAI's Codex — same Slack UX, same full-access posture, a different engine
answering. It's per-room, so a Claude channel and a Codex channel can coexist
in one workspace (handy for side-by-side comparison).

**How it works:** `bot_codex.py` drives `codex app-server` over JSON-RPC on
stdio, mirroring the one-process-per-thread model of the Claude path. Threads
resume across messages, output streams to Slack, and mid-turn follow-ups steer
the running turn — exactly like the Claude backend. It starts no process until a
room is set to a Codex model, so if you never use Codex you pay nothing.

**Enable it:**

1. Install the [`codex` CLI](https://github.com/openai/codex) and sign in.
2. In `model-config.json`, add `"backend": "codex"` to any channel or DM entry,
   with a Codex `"model"`:
   ```json
   "channels": {
     "C0YOURCODEXROOM": { "name": "#codex", "backend": "codex", "model": "gpt-5.6-sol" }
   }
   ```
3. (Optional) Set `CODEX_HOME` in `.env` to isolate the bot's Codex threads/auth
   from your own interactive `codex`.

Picking a `gpt-*` / `o*` model for a room on the `/models` page is enough on its
own — the backend is inferred from the model, so there is no second control to
keep in sync. An explicit `"backend"` key still wins when you need it.

**Notes:** Codex runs with approvals off and no sandbox (`danger-full-access`) —
the equivalent of Claude's `--dangerously-skip-permissions` — because a
Slack-driven turn has no human to answer an approval prompt. Reasoning effort
comes from the room's `effort` in model-config, the same as a Claude room, and
is reread on every message.

## Bot features

- **HTTP Events API** via Flask — production-standard, stateless
- **Async processing** — responds to Slack within 3 seconds, runs Claude in background
- **Agentic channel behavior** — decides when to respond, stays silent when not relevant (SKIP)
- **Thread continuity** — session IDs persist per thread
- **File handling** — downloads attachments, auto-uploads files mentioned in responses
- **Proactive messaging** — send DMs, post to channels, reply in threads via CLI. Every post registers its thread against the session that sent it, so replying to a scheduled job's message resumes that job's session with its context
- **Rich posts** — `python bot.py --channel-blocks CHANNEL_ID < blocks.json` posts Block Kit (charts, cards, buttons) and registers the thread the same way; a post made through the raw Slack SDK is an orphan no reply can reach
- **Streaming output** — real-time responses as Claude generates
- **Native tables** — markdown tables in responses render as real Slack tables (Block Kit `markdown` block)
- **Per-room models** — `model-config.json` picks which model and reasoning effort answers in each channel or DM, plus an optional per-model system prompt; read fresh on every spawn (no restart), editable from the file explorer's `/models` page. Name a `default_model` there and the page's default row becomes a dropdown too, so you can move every unconfigured room to a different model in one pick
- **Per-room settings** — a room's entry in `model-config.json` can also set `cwd` (start sessions inside a project so its CLAUDE.md loads), `env` (variables set or unset for that room only) and `mcp_config` (an MCP servers file, e.g. so one person's DM uses their own login)
- **Prompt cadence** — a per-model prompt is in the system prompt at spawn; give it a cadence and it is also re-sent with every Nth message, so a standing instruction ("keep Slack replies short") doesn't decay over a long thread (Claude backend; Codex rooms take their instructions from Codex's own config)
- **Pluggable backend** — point any room at OpenAI's Codex instead of Claude by picking a `gpt-*` model for it on the `/models` page; same Slack UX, different engine (see [Codex backend](#codex-backend-optional))
- **Interactive buttons** — button clicks and menu picks route back into the thread's Claude session as messages, so your AI can offer approve/hold/snooze choices and act on the answer (requires Interactivity enabled in your Slack app config; Request URL = the same `/slack/events` endpoint)
- **In-thread stop** — type a bare `stop` in a thread where the bot is mid-run to interrupt it (like Esc in the terminal); the session survives with full context, so your next message steers it in the new direction
- **Mid-turn steering** — message a thread while the bot is mid-run and it sees your message at the next tool-call boundary, inside the same turn (like typing without Esc in the terminal); no more waiting for the whole task to finish before you can course-correct
- **Session notices** — small grey notes in the thread for the model actually serving it, each 100k tokens of context used, and each skill invoked; they never enter the model's context
- **No silent drops** — a turn that ends without a reply, a process that dies mid-turn, and a usage limit each get a message in the thread instead of nothing. With several subscriptions set up, an ask that hits a limit is first rerun on another account
- **Home tab** — the bot's Home tab in Slack shows a model picker for every room, machine health, and a short notepad summary. Each section appears only when its source is set up (`RESOURCE_WATCHDOG_PATH`, `HOME_TAB_BRIEFS`). Needs the Home Tab turned on and the `app_home_opened` event in your Slack app. `python home_tab.py [USER_ID]` republishes it without a restart
- **Several subscriptions** — list more than one Claude subscription in `~/.config/claude-tokens/accounts.json` and the bot runs each new session on the first one with room. A thread moves to another account between turns when its own is refusing, and the limit pause applies only when none has room. See below
- **Command-center entry point** — `POST /command-center/act` on localhost lets the [notepad](notepad/) page start or resume a session for an item. It answers 404 until the notepad is installed

## Several Claude subscriptions (optional)

One subscription has a weekly limit, and an always-on assistant with scheduled jobs can reach it. If you pay for more than one, [`claude_accounts.py`](claude_accounts.py) spreads the work.

1. On the Mac, run `claude setup-token` once per subscription and save each token to its own file in `~/.config/claude-tokens/` (`chmod 600`).
2. Write `~/.config/claude-tokens/accounts.json`, in order of preference:
   ```json
   {"threshold": 0.95,
    "accounts": [{"email": "first@example.com",  "token_file": "first.token"},
                 {"email": "second@example.com", "token_file": "second.token"}]}
   ```
3. Check it: `python claude_accounts.py status` prints each account's usage and which one is picked.

The bot and the voice bridge pick an account for each new session. Scheduled jobs do the same when their wrapper runs `source ~/claude-home-base/claude-account-env.sh` right before `claude -p`. With no `accounts.json`, everything uses the machine's own login, as before.

## License

MIT
