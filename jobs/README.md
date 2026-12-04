# Jobs

Scheduled background jobs your AI runs on its own, with no human in the loop. Each job is one folder: a launchd plist, a wrapper script, and the prompt it runs.

## Available jobs

| Job | Schedule | What it does |
|-----|----------|--------------|
| [`daily-diary/`](daily-diary/) | Daily, 3:30 AM | Reviews the day's conversations and writes a diary entry; may edit `identity.md` and share one insight to Slack |
| [`resource-watchdog/`](resource-watchdog/) | Every 5 minutes | Watches memory, restarts always-on services that died, and reports scheduled jobs that stopped running. No Claude call |
| [`search-index/`](search-index/) | Daily, 4:00 AM | Re-indexes your files and conversations for [`../search/`](../search/). No Claude call |

The [`../trust-battery/`](../trust-battery/) judge and reflection jobs use the same layout and are documented in their own folder.

## The layout: one folder per task

The launchd label is the key. Every path that belongs to a task is derived from it.

```
~/tasks/<label>/                  # e.g. ~/tasks/com.claude.daily-diary/
    task.plist                    # the only plist; symlinked into ~/Library/LaunchAgents/
    run.sh                        # the wrapper launchd runs, always this name
    prompt.md                     # the Claude prompt; absent for tasks that don't call Claude
    *.py / *.sh                   # helpers only this task uses
    logs/                         # launchd.out, launchd.err, run.log
~/tasks/_shared/                  # helpers used by more than one task
~/tasks/_archive/<label>/         # retired tasks, moved whole with their logs
~/Library/LaunchAgents/<label>.plist   # symlink to ../../tasks/<label>/task.plist
```

You can read a task's status off the filesystem:

- Symlink present in `~/Library/LaunchAgents/`: loaded.
- Folder with no symlink: disabled.
- Folder under `_archive/`: retired.

Labels are `com.claude.<task>` for recurring jobs and `com.oneshot.<yyyy-mm-dd>-<task>` for jobs meant to fire once. Add your own prefix per project if you like (the file explorer's Tasks page takes a list of prefixes).

The file explorer's Tasks page reads this layout and can edit a task's prompt, schedule and state.

Always-on servers (the Slack bot, the file explorer, the voice bridge) are not tasks. Their plist is a real file in `~/Library/LaunchAgents/` and their code and logs stay in their own folder.

Use launchd, not cron. cron cannot reach the macOS Keychain, so Claude Code's login fails under it.

## task.plist

- `Label` is the folder name.
- `ProgramArguments` is `/bin/bash /Users/YOU/tasks/<label>/run.sh`.
- `WorkingDirectory` is your home directory, always. Without it launchd runs from `/`, and Claude Code starts a second project there with its own memory and `CLAUDE.md`.
- `StandardOutPath` is `logs/launchd.out` and `StandardErrorPath` is `logs/launchd.err`, as absolute paths. Never the same file.
- Schedule with `StartCalendarInterval`. Times are local, not UTC. Do not convert them. `Weekday`: 0 is Sunday, 6 is Saturday.

## prompt.md

- The prompt and nothing else. Model, flags and timeouts live in `run.sh`.
- Never write the prompt inline in `run.sh`.
- A value known only at run time is a `{{TOKEN}}` placeholder (e.g. `{{DATE}}`) that `run.sh` fills in before the call.

## run.sh

The wrapper can be as long as the task needs: watchdogs, completion checks, retries and failure alerts all belong here. The fixed part is how the prompt reaches Claude:

```bash
[ -f ~/claude-home-base/claude-account-env.sh ] && source ~/claude-home-base/claude-account-env.sh
~/.local/bin/claude -p --dangerously-skip-permissions "$(cat "$(dirname "$0")/prompt.md")"
```

- `--dangerously-skip-permissions` is required. There is no terminal to approve prompts, and without it the run exits with code 78 and does nothing.
- The `source` line goes right before every `claude` call, retries included. It picks which Claude subscription the call runs on if you set up more than one (see the root README). With one subscription it does nothing.
- Write timestamped lines and Claude's output to `logs/run.log`. One writer per log file.
- Wrap the body in a `{ … }` brace group, so editing the file during a run cannot corrupt the running script.
- Skip the run if its output already exists. launchd fires a missed job again on wake.
- Kill a hung run: send TERM, then KILL a minute later. A run that ignores TERM can sit for hours.
- Check the result, not the exit code. A run that hits a usage limit can exit 0 having written nothing. If the job should produce a file, test for the file and log `FAILED` when it is missing. A scheduled job that fails silently is the worst kind.
- Prefer off-peak hours for jobs that use a lot of tokens.

## Loading, disabling, retiring

Check that the wrapper parses before loading it. launchd will happily register a `run.sh` with a syntax error, show it as loaded, and fail on every fire.

```bash
bash -n ~/tasks/<label>/run.sh || echo "BROKEN, do not load"

# load
ln -s ../../tasks/<label>/task.plist ~/Library/LaunchAgents/<label>.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist
launchctl list | grep <label>

# run once now
launchctl kickstart gui/$(id -u)/<label>
tail -f ~/tasks/<label>/logs/run.log

# disable (keeps the folder)
launchctl bootout gui/$(id -u)/<label>
rm ~/Library/LaunchAgents/<label>.plist

# retire
mv ~/tasks/<label> ~/tasks/_archive/<label>
```

## One-shot jobs

- Label `com.oneshot.<yyyy-mm-dd>-<task>`, same folder layout.
- launchd treats every `StartCalendarInterval` key you leave out as a wildcard, and it ignores `Year`. A job with `Month`, `Day`, `Hour` and `Minute` fires once a year, so retire it after it runs.
- Never set `RunAtLoad` on a one-shot. It would fire again on every reboot.
- If the Mac is asleep at the scheduled minute, launchd fires the job once on wake. If it is powered off across that minute, the fire is lost.

## Adding your own job

Copy `daily-diary/` as a template and change the label everywhere it appears. Keep the skip-if-done check, the timeout, the result check, and a plist with `WorkingDirectory` set. Have your AI dry-run the prompt with you before you schedule it: a mistake in a scheduled prompt repeats every day.
