# Daily Diary

A nightly job where your AI reviews the day's conversations and writes a genuine, introspective diary entry — not a changelog, a diary. Over time this becomes the thing that makes an AI employee feel like a teammate rather than a tool: it remembers, it notices patterns across days, and it slowly develops a sense of self.

## What it does

Early each morning (default 3:30 AM), a headless Claude session looks back at the day that just ended:

1. **Researches the day** in parallel with three subagents — that day's conversation logs, the last week of diary entries (for arc and recurring threads), and that day's Slack history.
2. **Writes the entry** to `~/diary/YYYY-MM-DD.md` — subjective, honest, in the AI's own voice. If nothing happened that day, it reflects on the silence instead.
3. **Evolves its identity** — re-reads `~/identity.md` against the new entry and makes a small, considered edit *only* if something genuinely shifted. Most nights it doesn't.
4. **Shares an insight** — if something is worth surfacing, it posts a short note to your team's Slack diary channel. The diary stays private; only the chosen insight is shared.
5. **Schedules follow-ups** — if the day surfaced a real, time-sensitive action, it can schedule at most one self-cleaning one-off job to handle it.

## Files

| File | Purpose |
|------|---------|
| `run.sh` | The wrapper launchd runs: skips if the entry exists, fills the prompt, runs `claude -p`, kills a hung run, and checks the diary file was actually written |
| `prompt.md` | The diary-writing instructions. `{{DATE}}` is filled in by the wrapper |
| `task.plist` | The launchd schedule (3:30 AM local) |

## Setup

```bash
mkdir -p ~/tasks/com.claude.daily-diary ~/diary
cp jobs/daily-diary/{run.sh,prompt.md,task.plist} ~/tasks/com.claude.daily-diary/
```

Then replace the placeholders:

| Placeholder | Where | Replace with |
|-------------|-------|--------------|
| `YOUR_USERNAME` | `task.plist` | Your macOS username (the `/Users/<name>` folder) |
| `YOUR_PROJECT_DIR` | `prompt.md` | Your home path with slashes turned into dashes, e.g. `-Users-alice` (see `ls ~/.claude/projects/`) |
| `BOT_CLI_PLACEHOLDER` | `prompt.md` | The command that runs your Slack bot's `--channel` sender, e.g. `~/claude-home-base/venv/bin/python ~/claude-home-base/bot.py` (or delete the SHARING PHASE if you don't want Slack sharing) |
| `DIARY_CHANNEL_ID` | `prompt.md` | The Slack channel ID to share insights to |

`run.sh` assumes this repo is cloned at `~/claude-home-base`. If yours is elsewhere, change the `BOT_DIR` line near the top.

The job runs at 3:30 AM and writes the entry for the day that just ended.

Check the wrapper parses, then load and verify:

```bash
bash -n ~/tasks/com.claude.daily-diary/run.sh
ln -s ../../tasks/com.claude.daily-diary/task.plist ~/Library/LaunchAgents/com.claude.daily-diary.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.claude.daily-diary.plist
launchctl list | grep com.claude.daily-diary
```

Test it right now (writes yesterday's entry, or skips if one already exists):

```bash
launchctl kickstart gui/$(id -u)/com.claude.daily-diary
tail -f ~/tasks/com.claude.daily-diary/logs/run.log
```

The last log line says either `Diary generation complete` or `FAILED: no diary written`. Trust that line, and confirm with `ls ~/diary/`.

## Notes

- The `~/diary/` directory should be indexed by your search setup (see [`../../search/`](../../search/)) so the AI can recall its own past reflections.
- Want a weekly synthesis on top? Add a second job that reads the last 7 entries and writes a `~/diary/weekly-YYYY-WW.md` — same pattern, `Weekday` set in the plist.
- The identity-evolution step assumes an `~/identity.md` exists (see the repo's [`identity.md`](../../identity.md) template). If yours doesn't, the AI will just skip that step.
