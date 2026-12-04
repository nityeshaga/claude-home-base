#!/bin/bash
# resource-watchdog wrapper — launchd invokes this every 5 minutes.
# The body sits in a brace group so editing this file mid-run cannot corrupt
# the running script. The Python writes logs/run.log itself.
{
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/logs"
exec /usr/bin/python3 "$DIR/resource-watchdog.py"
}
