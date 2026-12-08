# Claude Home Base — Open Source AI Cofounder Framework

An open-source project that lets anyone turn a spare Mac into an always-on AI cofounder. DM it in Slack, it responds with full access to your codebase, tools, and context. $200/month flat.

## What this is

The generalized, open-source version of CC Home Base (Luo Ji's installation). This is what Nityesh's friends and the public use. It includes:
- `bot.py` — generic Slack bot (Flask + HTTP Events API)
- `bot_codex.py` — optional alternate backend: drives OpenAI's `codex app-server` for rooms with `"backend": "codex"` in model-config.json (imported lazily by bot.py)
- `bot_grok.py` — optional alternate backend: one headless `grok -p --resume` per turn for rooms whose model is `grok-*`. Backend is inferred from the model name (gpt-*/o* → codex, grok-* → grok, else claude), so the /models dropdown is the only switch. Both non-Claude backends run in $HOME and read `~/AGENTS.md` (symlink to CLAUDE.md) for identity.
- `bot_opencode.py` — optional alternate backend: one headless `opencode run --format json -s <session>` per turn for rooms whose model id contains a slash (opencode's `provider/model` form, e.g. `openrouter/deepseek/deepseek-v4-flash`). Open-weight models via OpenRouter, no subscription: needs OPENROUTER_API_KEY in the bot's environment (sourced from `~/.config/secrets/api-keys.env` by `~/scripts/env.sh`). Runs in $HOME with `--dir` set explicitly (without it opencode reuses the last project dir). No event reports the served model, so the notice names the requested one.
- `CLAUDE.md.example` — template operations manual
- `identity.md` / `about-you-and-how-you-came-to-life.md` — identity templates
- `plugins/` — marketplace of skills (coding, creative, more-ai, chief-of-staff)
- `search/` — hybrid keyword + vector search over local files and conversation history
- `home_tab.py` — the bot's Slack Home tab (imported by bot.py; a layout change needs a bot restart)
- `claude_accounts.py` / `claude-account-env.sh` — optional: pick which Claude subscription a session or scheduled job runs on
- `notepad/` — SQLite notepad behind a `notepad` command, plus a swipe-deck page whose taps call the bot's `POST /command-center/act`
- `jobs/` — scheduled jobs in the `~/tasks/<label>/` layout (see `jobs/README.md`)
- `hooks/` — Claude Code hooks for installs that work under more than one GitHub account
- `SETUP.md` — the setup path as an agent runbook; keep it in step with `index.html`
- `voice-bridge/` — voice front door (browser page or Telegram call → GPT-Live → a fresh Claude session per call, paired with a Slack thread)
- `index.html` — setup guide hosted at nityeshaga.github.io/claude-home-base

## Who cares about it

- **Nityesh** — maintainer, open-sourced this project
- **External users** — Nityesh's friends and anyone who finds the repo

## Relationship to cc-home-base

`cc-home-base` is Luo Ji's **production instance**. This repo is the **open-source template** generalized from it. When making changes:
- Luo Ji-specific changes → `cc-home-base`
- Changes that benefit all users → this repo (`claude-home-base`)

## How to work on it

- Repo is on GitHub: `nityeshaga/claude-home-base`
- Setup guide: `index.html` (GitHub Pages)
- Plugin versioning: bump version in both `plugin.json` and `marketplace.json`

## Gotchas

- This repo uses `bot.py`, not `luoji_bot.py` (that's the cc-home-base variant)
- The `CLAUDE.md.example` here is a template with placeholders — don't fill them in, they're for end users
- Plugin changes need version bumps or the auto-updater won't pick them up. Bump plugin and marketplace json files with a patch/minor/major version bump as required before making a PR.

Keep this CLAUDE.md up-to-date with the latest changes / decisions made in the project.
