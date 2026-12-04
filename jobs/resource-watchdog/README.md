# Resource Watchdog

A launchd job that keeps an always-on AI Mac healthy without a human watching it. It runs every 5 minutes, makes no Claude calls, and costs nothing.

## What it does

Every 5 minutes (fast tick):

1. **Self-check.** If its own last heartbeat is more than 30 minutes old, it reports that it was dark.
2. **Memory.** Alerts when swap is over 90%, free memory is under 10%, or macOS reports critical memory pressure. The alert names the top five consumers, grouped by executable.
3. **Runaway browser tabs.** If any renderer in the assistant's Chrome profile is over 1.5 GB, it closes tabs whose URL has not changed for 30 minutes. Off unless `chrome_profile_marker` is set.
4. **Stalled sessions.** Logs Claude sessions that went quiet mid-tool for 30 to 120 minutes. Log only.
5. **Always-on services.** A `KeepAlive` service with no PID gets a `launchctl kickstart`. launchd defers these respawns while the display is off, and the job then looks identical to a healthy idle one.

Every 30 minutes (slow tick), it also:

6. **Prunes a temp dir** of files older than N days. Off unless `tmp_dir` is set.
7. **Checks launchd job health.** A watched job that is not running with a non-zero exit, or whose heartbeat file is stale, gets a kickstart, then a re-check. Jobs it cannot bring back for 6 hours are written to an escalation file.
8. **Writes one stats line** to the log.

## Safety properties

| Property | How |
|---|---|
| Ticks never queue | Non-blocking `flock`; a tick that finds the lock held logs and exits |
| No call can hang | Subprocess 10 s, CDP 5 s, Slack send 15 s |
| A tick cannot run away | 60 s `SIGALRM` ceiling on the whole tick |
| No alert storms | Each alert condition fires at most once per 3 hours |
| Revives are bounded | 3 kickstarts per job per day; 12 for always-on labels |
| Kills are narrow | Only an orphaned copy of a job's own program, holding that job's configured port, with parent PID 1 |
| Survives reboot | State is a JSON file, written atomically |
| Logs stay small | `run.log` rotates at 5 MB, one generation kept |

## Files

| File | Purpose |
|---|---|
| `task.plist` | launchd schedule: every 5 minutes, plus once at load |
| `run.sh` | Wrapper launchd invokes |
| `resource-watchdog.py` | The watchdog |
| `served-by-launchd.py` | Checks that the PID holding a port is the one launchd supervises. The watchdog uses it to name the cause when a revive keeps failing. Also runs standalone |
| `config.json.example` | Every config key, with example values |

## Setup

The job lives in one folder named after its launchd label.

```bash
LABEL=com.claude.resource-watchdog
mkdir -p ~/tasks/$LABEL/logs
cp jobs/resource-watchdog/{task.plist,run.sh,resource-watchdog.py,served-by-launchd.py} ~/tasks/$LABEL/
cp jobs/resource-watchdog/config.json.example ~/tasks/$LABEL/config.json
chmod +x ~/tasks/$LABEL/run.sh

# Replace YOUR_USERNAME in the plist with your macOS username
sed -i '' "s/YOUR_USERNAME/$(whoami)/g" ~/tasks/$LABEL/task.plist

# Edit config.json (see below), then check and load
bash -n ~/tasks/$LABEL/run.sh && plutil -lint ~/tasks/$LABEL/task.plist
ln -s ../../tasks/$LABEL/task.plist ~/Library/LaunchAgents/$LABEL.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/$LABEL.plist
launchctl list | grep $LABEL
tail ~/tasks/$LABEL/logs/run.log
```

`run.sh` calls `/usr/bin/python3`, which needs the Xcode Command Line Tools. The script uses only the standard library.

To remove it: `launchctl bootout gui/$(id -u)/com.claude.resource-watchdog`, then delete the symlink.

## Configuration

`config.json` sits next to the script. Every key is optional. With no file at all, the watchdog checks memory, scans sessions, watches `com.claude.*` jobs, and logs instead of alerting. A check whose config is absent is skipped silently.

`config.json.example` is safe to use as copied: alerts go to the log and the optional checks are off. Fill in a key to turn its check on. Paths may start with `~`.

| Key | Default | Meaning |
|---|---|---|
| `alert_user_ids` | `[]` | Slack user IDs to DM. Empty means alerts go to the log only |
| `bot_python` | `""` | Python that can run the bot, normally the bot's venv |
| `bot_script` | `""` | Path to `bot.py`. Alerts are sent as `bot_python bot_script --send USER_ID "msg"`. Empty means log only |
| `label_prefixes` | `["com.claude."]` | launchd label prefixes whose jobs are checked and revived. `[]` turns the exit-code check off |
| `always_on_labels` | `[]` | `KeepAlive` services that must always hold a PID. Checked every tick |
| `ports` | `{}` | `label: port` for jobs that exist to serve a port. Lets the watchdog free the port from an orphaned copy of the job, and diagnose a failed revive |
| `heartbeats` | `{}` | `label: {"file": name, "max_age_min": N}` for jobs that can stall while exiting 0. `file` is relative to `<state_dir>/heartbeats/` unless absolute. The job must touch it on each successful run |
| `chrome_profile_marker` | `""` | A string unique to the assistant's Chrome command line, normally its `--user-data-dir` path. Empty turns tab reaping off |
| `cdp_port` | `9222` | Chrome's remote debugging port |
| `tmp_dir` | `""` | Directory to prune recursively. Empty turns pruning off |
| `tmp_max_days` | `7` | Files older than this are deleted from `tmp_dir` |
| `session_log_dir` | `""` | Claude Code session log dir. Empty derives it from your home path the way Claude Code does: `/Users/alice` becomes `~/.claude/projects/-Users-alice` |
| `state_dir` | `~/.claude-home-base` | Where state and heartbeats are written |

Two things to know before turning on tab reaping. The profile marker only selects which renderers are measured. The tabs that get closed are whichever ones the browser on `cdp_port` reports, so point that port at the assistant's dedicated browser, never your own. And `tmp_dir` is deleted from recursively by age, so set it to a directory that holds nothing you want to keep.

## What it writes

| Path | Content |
|---|---|
| `~/tasks/<label>/logs/run.log` | Every action and one stats line per slow tick |
| `<state_dir>/state/resource-watchdog.json` | Rate limits, revive history, tab URL ages |
| `<state_dir>/heartbeats/resource-watchdog.jsonl` | One JSON line per tick |
| `<state_dir>/state/launchd-down.json` | Jobs currently down or just revived. Removed when all are healthy |
| `<state_dir>/state/job-health-escalation.md` | Jobs it failed to restart for 6 hours. Removed when clear. Have your daily brief read this |
| `<state_dir>/state/watchdog-active-alert.json` | The latest stalled-session flags |

## Use from the bot

The script is importable. Importing reads `config.json` and does nothing else: no lock, no file writes, no tick. A Home tab or health page can load it and call two functions.

```python
import importlib.util
spec = importlib.util.spec_from_file_location(
    "watchdog", "/path/to/resource-watchdog.py")
wd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wd)

wd.memory_snapshot()
# {"swap_used_mb": 1536.0, "swap_total_mb": 3072.0, "swap_pct": 50,
#  "free_pct": 62, "pressure": "normal"}     any value may be None

wd.consumer_totals()
# [("claude", 5452800, 5), ("Google Chrome Helper (Renderer)", 2101248, 9), ...]
# (executable name, RSS in KB summed across its processes, process count), largest first
```

## Lessons baked in

- A stalled job and a healthy idle job print the same line in `launchctl list`. Only a heartbeat file tells them apart.
- A URL that answers proves a process is listening, not that launchd is the one serving it. A hand-started copy holds the port, the real job can never bind, and the service dies at the next reboot.
- Detection without revival is narration. Unbounded revival is a retry storm. So: revive, verify, cap.
- Alerts people cannot act on train them to ignore alerts. Memory "warn" pressure, completed tab reaps and stalled-session guesses are log only.
- Rank memory consumers by executable, not by process. Seven agent sessions matter more than one brief spike.
