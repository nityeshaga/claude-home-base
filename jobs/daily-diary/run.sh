#!/bin/bash
# Daily diary. launchd runs this once a day; it writes YESTERDAY's entry.
# Install: see README.md in this folder. Lives at ~/tasks/com.claude.daily-diary/run.sh.
{
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/logs/run.log"
mkdir -p "$DIR/logs"

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# Where the Slack bot from this repo lives (for the account picker below).
BOT_DIR="${BOT_DIR:-$HOME/claude-home-base}"

DATE=$(date -v-1d +%Y-%m-%d)   # the day being written about
DIARY_DIR="$HOME/diary"
DIARY_FILE="$DIARY_DIR/$DATE.md"
TIMEOUT=2700  # 45 minutes

mkdir -p "$DIARY_DIR"

# Idempotency guard: launchd re-fires a missed job on wake.
if [ -f "$DIARY_FILE" ]; then
    echo "[$(date '+%F %T')] [$DATE] Diary already exists, skipping." >> "$LOG"
    exit 0
fi

echo "[$(date '+%F %T')] [$DATE] Starting diary generation..." >> "$LOG"

# The prompt lives in prompt.md; {{TOKEN}} placeholders are filled here.
PROMPT="$(cat "$DIR/prompt.md")"
fill() { local k="{{$1}}"; PROMPT="${PROMPT//"$k"/$2}"; }
fill DATE "$DATE"

# Picks the Claude subscription this run uses, if you set up more than one.
# Without accounts.json it changes nothing and the machine's own login is used.
[ -f "$BOT_DIR/claude-account-env.sh" ] && source "$BOT_DIR/claude-account-env.sh"

(claude -p --dangerously-skip-permissions "$PROMPT" >> "$LOG" 2>&1) &
CLAUDE_PID=$!
(
  # TERM, then KILL 60s later. TERM alone is a request: a hung run can ignore it
  # and sit for hours while the log says "killed". Children are killed before the
  # parent, because once the parent dies they reparent to launchd and
  # `pkill -P` matches nothing.
  sleep $TIMEOUT
  if kill -0 $CLAUDE_PID 2>/dev/null; then
    kill -TERM $CLAUDE_PID 2>/dev/null
    echo "[$(date '+%F %T')] [$DATE] TIMEOUT: TERM sent after ${TIMEOUT}s" >> "$LOG"
    sleep 60
    if kill -0 $CLAUDE_PID 2>/dev/null; then
      echo "[$(date '+%F %T')] [$DATE] TIMEOUT: TERM ignored, sending KILL" >> "$LOG"
      pkill -KILL -P $CLAUDE_PID 2>/dev/null
      kill -KILL $CLAUDE_PID 2>/dev/null
    fi
  fi
) &
WATCHDOG_PID=$!
wait $CLAUDE_PID 2>/dev/null
CLAUDE_EXIT=$?
kill $WATCHDOG_PID 2>/dev/null
wait $WATCHDOG_PID 2>/dev/null

# Artifact gate. Ground truth is the diary FILE, not the exit code: a run that
# dies on a usage limit can exit cleanly having written nothing.
if [ -s "$DIARY_FILE" ]; then
  echo "[$(date '+%F %T')] [$DATE] Diary generation complete (exit=$CLAUDE_EXIT)." >> "$LOG"
else
  echo "[$(date '+%F %T')] [$DATE] FAILED: no diary written (exit=$CLAUDE_EXIT)." >> "$LOG"
  # Optional: tell someone. Set ALERT_CHANNEL to a Slack channel or user ID.
  if [ -n "$ALERT_CHANNEL" ] && [ -f "$BOT_DIR/bot.py" ]; then
    "$BOT_DIR/venv/bin/python" "$BOT_DIR/bot.py" --channel "$ALERT_CHANNEL" \
      "Diary for $DATE did not run (exit=$CLAUDE_EXIT, no file written)." >> "$LOG" 2>&1
  fi
fi
}
