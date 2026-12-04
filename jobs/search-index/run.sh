#!/bin/bash
# Nightly search re-index. No Claude call. Lives at ~/tasks/com.claude.search-index/run.sh.
{
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/logs/run.log"
mkdir -p "$DIR/logs"

# Where search/ from this repo lives, with its venv and config.yaml.
SEARCH_DIR="${SEARCH_DIR:-$HOME/claude-home-base/search}"

echo "$(date '+%F %T') index starting" >> "$LOG"
cd "$SEARCH_DIR" || { echo "$(date '+%F %T') FAILED: $SEARCH_DIR not found" >> "$LOG"; exit 1; }
venv/bin/python3 luoji_search.py index >> "$LOG" 2>&1
echo "$(date '+%F %T') index done (exit=$?)" >> "$LOG"
}
