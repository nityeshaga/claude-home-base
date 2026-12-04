# Trust Battery

A system for measuring and improving the trust relationship between your AI employee and each team member. Inspired by [Tobi Lütke's trust battery concept](https://fs.blog/tobi-lutke/) — every relationship starts at 50% charge, and every interaction either charges or drains it.

## How it works

Two scheduled jobs run back-to-back each night:

1. **Battery Judge** (3:00 AM) — An independent evaluator agent that reviews the day's interactions and assigns a trust charge delta to each team member. It reads conversation logs, Slack history, scheduled job outcomes, and memory files to find specific evidence of good work and friction.

2. **Self-Reflection** (4:00 AM) — The AI employee reads the judge's verdict, identifies patterns, and takes corrective action. This is where behavioral change actually happens — fixing prompts, updating memory files, adjusting workflows, or reaching out to team members.

## Autonomy tiers

The trust battery charge maps to how much autonomy the AI gets with each person:

| Charge | Tier | Behavior |
|--------|------|----------|
| 0–25% | Propose and Wait | Draft actions, ask before executing |
| 25–50% | Routine Execution | Handle routine tasks, ask on judgment calls |
| 50–75% | Judgment Calls | Make non-trivial decisions, report afterward |
| 75–100% | Full Autonomy | Act independently, brief on outcomes |

The bot injects current battery state into every Claude session, so the AI adjusts its behavior based on earned trust with whoever it's talking to.

## Setup

### 1. Create battery files

Create a JSON file for each team member in a directory (e.g., `~/trust-battery/`):

```bash
mkdir -p ~/trust-battery/reflections
```

See `example.json` for the schema. Initialize each team member at 50%:

```json
{
  "team_member": "Alice",
  "slack_id": "U0XXXXXXXXX",
  "current_charge": 50.0,
  "last_updated": "2025-01-01",
  "last_interaction_date": null,
  "history": []
}
```

### 2. Set up the two jobs

Both jobs use the one-folder-per-task layout described in [`../jobs/README.md`](../jobs/README.md). Read that first.

```bash
for job in trust-battery trust-battery-reflect; do
  mkdir -p ~/tasks/com.claude.$job/logs
done
cp trust-battery/battery-judge-prompt.md   ~/tasks/com.claude.trust-battery/prompt.md
cp trust-battery/self-reflection-prompt.md ~/tasks/com.claude.trust-battery-reflect/prompt.md
```

Give each folder this `run.sh`. The reflection job's copy keeps the weekend check; delete those four lines from the judge's copy.

```bash
#!/bin/bash
{
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/logs/run.log"
mkdir -p "$DIR/logs"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# Reflection only: skip weekends
if [ "$(date +%u)" -ge 6 ]; then
  echo "$(date '+%F %T') SKIP weekend" >> "$LOG"; exit 0
fi

echo "$(date '+%F %T') START" >> "$LOG"
[ -f ~/claude-home-base/claude-account-env.sh ] && source ~/claude-home-base/claude-account-env.sh
claude -p --dangerously-skip-permissions "$(cat "$DIR/prompt.md")" >> "$LOG" 2>&1
echo "$(date '+%F %T') DONE (exit=$?)" >> "$LOG"
}
```

### 3. Schedule with launchd

Copy [`../jobs/daily-diary/task.plist`](../jobs/daily-diary/task.plist) into each folder and change three things: the label (every place `com.claude.daily-diary` appears), `YOUR_USERNAME`, and the time. The judge runs at 3:00 AM and the reflection at 4:00 AM, so the reflection reads the judge's fresh entries.

Load each one:

```bash
for job in trust-battery trust-battery-reflect; do
  bash -n ~/tasks/com.claude.$job/run.sh
  ln -s ../../tasks/com.claude.$job/task.plist ~/Library/LaunchAgents/com.claude.$job.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.claude.$job.plist
done
launchctl list | grep trust-battery
```

### 5. Enable in bot

Set `TRUST_BATTERY_DIR` in your `.env`:

```
TRUST_BATTERY_DIR=/Users/YOUR_USERNAME/trust-battery
```

The bot will now inject trust battery context into every Claude session.

## Files

| File | Purpose |
|------|---------|
| `battery-judge-prompt.md` | Instructions for the nightly judge agent |
| `self-reflection-prompt.md` | Instructions for the nightly reflection agent |
| `example.json` | Schema example for per-user battery files |
| `reflections/` | Daily reflection logs (created by the reflection job) |

## Why this works

The trust battery creates a feedback loop that most AI setups lack. Without it, an AI employee repeats the same mistakes because there's no durable signal about what's working and what isn't. The judge provides the signal; the reflection provides the correction.

The autonomy tiers make the feedback actionable — a low battery doesn't just mean "do better," it means "ask before acting." A high battery means earned independence. This mirrors how human trust works: you don't give someone full autonomy on day one, you let them earn it.
