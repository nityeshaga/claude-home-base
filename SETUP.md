# SETUP.md — the setup path as a runbook

This is the same path as the [setup guide](https://nityeshaga.github.io/claude-home-base/), written for a coding agent that has been told "set this up for me". The guide explains why. This file says who does each step, where, with which commands, and how to check it worked.

**Status: this runbook has not yet been run end to end on a freshly erased Mac.** The commands match the guide and the files in this repo. Where a step is known to be less certain, it says so.

## Stop conditions — read before doing anything

1. **Find out which machine you are on.** Ask the human: "Is this the dedicated Mac that will be the always-on server, or your main computer?" Do not guess from the hostname.
2. **If this is not the dedicated Mac, do nothing in Parts 1, 3, 4, 5 and 6.** Those parts erase the machine, turn off sleep, grant passwordless admin rights, install services and reboot. On the human's main computer you may only read this file and help with Part 2 (the Slack app, in a browser).
3. **Never run a step marked HUMAN yourself.** Tell the human what to do, wait, then run the check.
4. **Never invent a value.** Tokens, IDs, the domain, the username and the tunnel UUID come from the human or from a command's output. If you do not have one, ask.
5. **Run the check after every step.** If a check fails, stop and report the output. Do not continue to the next step.
6. **Secrets stay in `.env`.** Do not print tokens back into the chat, and do not commit `.env`.

## Placeholders

| Placeholder | Meaning | Where it comes from |
|---|---|---|
| `YOUR_USERNAME` | macOS username on the dedicated Mac | `whoami` on that Mac |
| `your-mac` | The Mac's Tailscale machine name | Tailscale dashboard |
| `bot.yourdomain.com` | The public hostname for the bot | The human chooses it; the domain must be on Cloudflare |
| `TUNNEL-UUID` | The tunnel's ID | Printed by `cloudflared tunnel create` |
| `my-bot` | The tunnel's name | Keep as is, or the human's choice |

## What the human needs before starting

- A Mac to leave running, which will be erased.
- A Claude Max subscription.
- A Slack workspace with admin access.
- A domain whose nameservers point to Cloudflare.
- A Tailscale account.

If the domain is not on Cloudflare yet, the human should start that first.

---

## Part 1 — Prepare the Mac

Machine: the dedicated Mac, for every step in this part.

### 1.1 Factory reset — HUMAN

The human backs up anything worth keeping, then runs System Settings → General → Transfer or Reset → Erase All Content and Settings. In the setup wizard they create a user account with a short name, and skip FileVault so the Mac can boot unattended after a power cut.

Check (HUMAN confirms): the Mac shows a fresh desktop, logged in as the new user.

### 1.2 System Settings — HUMAN

| Pane | Setting | Value |
|---|---|---|
| Energy / Battery | Prevent automatic sleeping when the display is off | On |
| Energy / Battery | Wake for network access | On |
| Energy / Battery | Optimized Battery Charging | On |
| General → Sharing | Remote Login | On |
| General → Sharing | Screen Sharing | On |
| Users & Groups | Automatic login | The new user |
| Lock Screen | Require password after screen saver | Never |

Check (AGENT, from the human's main machine, once 1.3 is done): `ssh YOUR_USERNAME@your-mac hostname` prints the Mac's name.

### 1.3 Tailscale — HUMAN

The human installs Tailscale from the Mac App Store on the dedicated Mac and on their main machine, signs in to the same account on both, and turns on "Start Tailscale when I log in" on the dedicated Mac.

Check: both devices appear in the Tailscale dashboard. Note the dedicated Mac's machine name: that is `your-mac`.

### 1.4 Keep it awake with the lid closed — AGENT

```bash
sudo pmset -a disablesleep 1
```

Check: `pmset -g | grep -i sleep` shows `SleepDisabled 1`.

To reverse: `sudo pmset -a disablesleep 0`.

### 1.5 Core tools — AGENT, then HUMAN for the login

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
eval "$(/opt/homebrew/bin/brew shellenv)"
brew install git python3 tmux node
npm install -g @anthropic-ai/claude-code
```

Check: `brew --version`, `git --version`, `python3 --version`, `node --version` and `claude --version` each print a version.

HUMAN: run `claude` once and sign in with the Anthropic account that has the Max subscription. It prints a URL to open in any browser.

Check: `claude -p "say ok"` prints a reply.

### 1.6 Passwordless sudo — AGENT, only after the human says yes

Ask the human first. This lets any process running as this user run admin commands without a password.

```bash
echo "YOUR_USERNAME ALL=(ALL) NOPASSWD: ALL" | sudo tee /etc/sudoers.d/YOUR_USERNAME
sudo visudo -cf /etc/sudoers.d/YOUR_USERNAME
```

Check: `visudo` prints `parsed OK`. Then `sudo -k && sudo -n true && echo ok` prints `ok`.

### 1.7 Full Disk Access for Terminal — HUMAN

System Settings → Privacy & Security → Full Disk Access → add Applications → Utilities → Terminal.app and turn it on. Without it, background services cannot read files and macOS shows prompts nobody is there to click.

Check (HUMAN confirms): Terminal is listed and switched on.

### 1.8 Physical placement — HUMAN

Plug into power, connect to Wi-Fi or ethernet, close the lid.

Check (AGENT, from the main machine): `ssh YOUR_USERNAME@your-mac hostname` still answers with the lid closed.

---

## Part 2 — Create the Slack app

Machine: any browser. Every step in this part is HUMAN. The agent's job is to give the human the lists below and collect four values.

### 2.1 Create the app

At <https://api.slack.com/apps> → Create New App. Either path works. They ask for the same scopes and events.

**Path A: from a manifest.** Choose "From an app manifest" and paste the JSON from the guide's "Shortcut: App Manifest" box, with the bot's name and `bot.yourdomain.com` replaced.

**Path B: from scratch.**

1. OAuth & Permissions → Bot Token Scopes, add all 17: `app_mentions:read`, `channels:history`, `channels:join`, `channels:read`, `chat:write`, `files:read`, `files:write`, `groups:history`, `groups:read`, `im:history`, `im:read`, `im:write`, `mpim:history`, `mpim:read`, `reactions:read`, `reactions:write`, `users:read`.
2. App Home → turn on **Home Tab**. Turn on **Messages Tab** and tick "Allow users to send Slash commands and messages from the messages tab".
3. Leave Event Subscriptions and Interactivity for Part 3, when the bot is running.

### 2.2 Install it and collect four values

1. Install to workspace.
2. Bot Token: OAuth & Permissions → `xoxb-...`.
3. Signing Secret: Basic Information.
4. The human's own member ID: their Slack profile → ⋮ → Copy member ID.
5. The name they gave the app.

Check: the human has all four. Do not ask them to paste the token into chat if they can type it into `.env` themselves in step 3.2.

Changing scopes later means reinstalling the app, which issues a new `xoxb-...` token. Put the new token in `.env`.

---

## Part 3 — Install the bot and the tunnel

Machine: the dedicated Mac.

### 3.1 Clone and install — AGENT

```bash
mkdir -p ~/Projects
cd ~/Projects
git clone https://github.com/nityeshaga/claude-home-base.git slack-bot
cd slack-bot
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp model-config.json.example model-config.json
```

Use `~/Projects/`, not Documents or Desktop: macOS restricts what launchd services can read there.

Check: `venv/bin/python -c "import flask, slack_bolt; print('ok')"` prints `ok`.

### 3.2 Fill in `.env` — HUMAN types the secrets, AGENT sets the rest

Set these six values. Leave everything else as shipped.

| Variable | Value |
|---|---|
| `SLACK_BOT_TOKEN` | The `xoxb-...` token |
| `SLACK_SIGNING_SECRET` | The Signing Secret |
| `AUTHORIZED_USERS` | The human's member ID. More people: comma-separated |
| `PROJECT_DIR` | `/Users/YOUR_USERNAME` with the real username |
| `BOT_USER_ID` | The bot's own member ID (command below) |
| `BOT_DISPLAY_NAME` | The app's name |

Get `BOT_USER_ID` (the `user_id` field in the answer):

```bash
curl -s -H "Authorization: Bearer xoxb-..." https://slack.com/api/auth.test
```

Do not leave `AUTHORIZED_USERS` empty. Empty means anyone in the workspace can use the bot. With it set, people not listed are refused in DMs, but are still answered in channels the bot is in, with fewer permissions. Tell the human this rule.

Check: `grep -c YOUR_USERNAME .env` prints `0`, and `grep -E '^(AUTHORIZED_USERS|BOT_USER_ID)=U' .env` prints two lines.

### 3.3 Create the tunnel — HUMAN for the login, AGENT for the rest

```bash
brew install cloudflared
```

HUMAN: `cloudflared tunnel login` opens a browser. The human picks the domain.

```bash
cloudflared tunnel create my-bot          # prints the tunnel UUID
cloudflared tunnel route dns my-bot bot.yourdomain.com

cat > ~/.cloudflared/config.yml << 'EOF'
tunnel: TUNNEL-UUID
credentials-file: /Users/YOUR_USERNAME/.cloudflared/TUNNEL-UUID.json

ingress:
  - hostname: bot.yourdomain.com
    service: http://localhost:3000
  - service: http_status:404
EOF

cloudflared tunnel --config ~/.cloudflared/config.yml ingress validate
```

Check: `ingress validate` prints `OK`. The file `~/.cloudflared/TUNNEL-UUID.json` exists.

### 3.4 Test the tunnel in the foreground — AGENT

`cloudflared tunnel run my-bot` does not return. Run it in the background or in a second terminal, never as a blocking call.

```bash
nohup cloudflared tunnel run my-bot > /tmp/tunnel-test.log 2>&1 &
sleep 8
curl -s -o /dev/null -w "%{http_code}\n" https://bot.yourdomain.com/health
pkill -f "cloudflared tunnel run"
```

Check: the `curl` prints `502`. That means the tunnel reaches the Mac and nothing is listening on port 3000 yet. The `pkill` stops the test tunnel; confirm with `pgrep -f "cloudflared tunnel run"` printing nothing.

Less certain: `502` is what a connected tunnel with no origin is expected to return. It was not re-tested for this runbook. An error page from Cloudflare with a different code means the tunnel is not connected: read `/tmp/tunnel-test.log`.

### 3.5 Install the tunnel as a system service — AGENT

The system service runs as root and reads `/etc/cloudflared`, not the user's home folder.

```bash
sudo mkdir -p /etc/cloudflared
sudo cp ~/.cloudflared/config.yml ~/.cloudflared/TUNNEL-UUID.json /etc/cloudflared/
sudo sed -i '' 's|/Users/YOUR_USERNAME/.cloudflared/|/etc/cloudflared/|' /etc/cloudflared/config.yml
cloudflared tunnel --config /etc/cloudflared/config.yml ingress validate
sudo cloudflared service install
```

Check: `curl -s -o /dev/null -w "%{http_code}\n" https://bot.yourdomain.com/health` prints `502` (it becomes `200` in the next step).

Less certain: this layout is what the author's machine runs, with a service whose arguments are `tunnel --config /etc/cloudflared/config.yml run`. A fresh `service install` was not re-run for this runbook. If the check fails, read `/Library/Logs/com.cloudflare.cloudflared.err.log`, compare the arguments in `/Library/LaunchDaemons/com.cloudflare.cloudflared.plist` with the ones above, and report both to the human before changing anything.

### 3.6 Run the bot in the foreground — AGENT

`python bot.py` does not return. Run it in the background.

```bash
cd ~/Projects/slack-bot
nohup venv/bin/python bot.py > /tmp/bot-test.log 2>&1 &
sleep 5
curl -s http://localhost:3000/health
curl -s https://bot.yourdomain.com/health
```

Check: both `curl` commands print `{"bot":"ai-employee","status":"ok"}`. The bot's log line reads `<BOT_DISPLAY_NAME> starting on port 3000`.

### 3.7 Finish the Slack wiring — HUMAN

The bot must be running (3.6) for Slack to verify the URL. Skip steps 1 to 4 if the app was made from the manifest, and do only step 5.

1. Event Subscriptions → Enable Events.
2. Request URL: `https://bot.yourdomain.com/slack/events`. Wait for **Verified**.
3. Subscribe to these 9 bot events, then Save Changes: `app_mention`, `message.im`, `message.channels`, `message.groups`, `message.mpim`, `member_joined_channel`, `reaction_added`, `file_shared`, `app_home_opened`.
4. Interactivity & Shortcuts → on, with the same Request URL → Save Changes.
5. Manifest path only: open Event Subscriptions and press Retry until the URL shows **Verified**.

Check (HUMAN): DM the bot in Slack. It answers in a thread.

If it does not answer, check in this order:

1. `tail -50 ~/Projects/slack-bot/bot.log`. If the message never appears, Slack is not reaching the bot.
2. Event Subscriptions shows **Verified**, and the bot events are saved.
3. `curl -s https://bot.yourdomain.com/health` answers.
4. The human's member ID is in `AUTHORIZED_USERS`. If not, the bot replies "I only respond to authorized users."
5. App Home has the Messages Tab on, with the allow-messages box ticked.
6. After any scope change: the app was reinstalled and the new token is in `.env`.

### 3.8 Stop the test bot — AGENT

```bash
pkill -f "bot.py"
lsof -nP -iTCP:3000 -sTCP:LISTEN
```

Check: `lsof` prints nothing. Port 3000 must be free before Part 4.

---

## Part 4 — Make it always on

Machine: the dedicated Mac.

### 4.1 Write the launchd plist — AGENT

Write `~/Library/LaunchAgents/com.claude.homebase.plist` with the content from Phase 3 of the guide, replacing `YOUR_USERNAME`. It runs `venv/bin/python bot.py` from `~/Projects/slack-bot`, sets `PATH` so the service can find `claude`, and has `RunAtLoad` and `KeepAlive` true. Its `StandardOutPath` is `bot-stdout.log`, not `bot.log`, because `bot.py` writes and rotates `bot.log` itself.

Check: `plutil -lint ~/Library/LaunchAgents/com.claude.homebase.plist` prints `OK`, and `grep -c YOUR_USERNAME ~/Library/LaunchAgents/com.claude.homebase.plist` prints `0`.

### 4.2 Load and verify — AGENT

```bash
launchctl load ~/Library/LaunchAgents/com.claude.homebase.plist
launchctl list | grep homebase
lsof -nP -iTCP:3000 -sTCP:LISTEN
curl -s http://localhost:3000/health
```

Check: the first column of `launchctl list` is a process ID, not `-`, and the second is `0`. `lsof` shows that same process ID on port 3000. `curl` prints the health JSON.

### 4.3 Test a restart — AGENT

```bash
launchctl kickstart -k gui/$(id -u)/com.claude.homebase
sleep 3 && curl -s http://localhost:3000/health
```

Check: the health JSON prints again. Always restart the bot this way. Do not `kill` it and wait: with the display off, launchd can hold a dead service for many minutes.

### 4.4 Test a reboot — AGENT, only after the human says yes

Dedicated Mac only. This ends your own session if you are running on that Mac.

```bash
sudo reboot
```

Check (from another device, after 2 to 3 minutes): `curl -s https://bot.yourdomain.com/health` prints the health JSON, and the human's DM to the bot gets an answer.

---

## Part 5 — Bring it to life

Machine: the dedicated Mac. AGENT does the work; HUMAN answers four questions.

### 5.1 Files and folders

```bash
ln -s ~/Projects/slack-bot ~/claude-home-base      # do not clone a second time
cp ~/claude-home-base/CLAUDE.md.example ~/CLAUDE.md
ln -s CLAUDE.md ~/AGENTS.md
cp ~/claude-home-base/identity.md ~/claude-home-base/about-you-and-how-you-came-to-life.md ~/
mkdir -p ~/projects ~/work ~/diary ~/bookmarks ~/discoveries ~/tasks
```

Check: `ls -l ~/claude-home-base ~/CLAUDE.md ~/AGENTS.md ~/identity.md ~/about-you-and-how-you-came-to-life.md` lists all five.

### 5.2 Plugins

```bash
claude plugin marketplace add nityeshaga/claude-home-base
claude plugin install coding@claude-home-base
claude plugin install creative@claude-home-base
claude plugin install more-ai@claude-home-base
claude plugin install chief-of-staff@claude-home-base
```

Check: `claude plugin list` shows the four plugins as enabled.

### 5.3 Ask the human — HUMAN answers

Ask these before writing anything about the AI:

1. What should I call you? (the AI's name)
2. Why did you bring me to life? (what it is here to do)
3. How do you want me to behave? (personality and style)
4. Who is on the team, and what are their Slack user IDs?

### 5.4 Fill in the templates — AGENT

Fill in every placeholder in `~/CLAUDE.md`: the name, the team, Slack user IDs, this Mac's Tailscale name, the environment. Delete every section about something not installed on this machine; comments in the file say which are optional. Write `~/identity.md` and `~/about-you-and-how-you-came-to-life.md` from the human's answers.

Check: `grep -nE "\[[A-Z_]+\]" ~/CLAUDE.md` prints nothing. Every placeholder in the template is an all-caps name in square brackets.

### 5.5 Settings — AGENT, last, with the human's yes

Do this after 5.4. The deny list in `settings.json.example` limits what you may edit afterwards.

Merge `~/claude-home-base/settings.json.example` into `~/.claude/settings.json`, keeping anything already there. Replace `YOUR_USERNAME` with the real username and `YOUR_ORG` with `nityeshaga`. Show the human the deny list and say which of the actions in this runbook it will block from now on. Save only after they agree.

Check: `python3 -m json.tool ~/.claude/settings.json > /dev/null && echo valid` prints `valid`.

### 5.6 Report

Confirm each file exists, the four plugins are enabled, and `curl -s http://localhost:3000/health` answers. Tell the human what was set up, what was skipped, and what failed.

---

## Part 6 — Optional pieces

Each one has its own README with its own steps and checks. Install one only when the human asks for it. For any scheduled job, show the human the prompt and wait for a yes before loading it.

| Piece | What it is | Read |
|---|---|---|
| Google Workspace | Gmail, Drive, Calendar access. Needs a Google Cloud project and a browser login, both HUMAN | Phase 5 of the [guide](https://nityeshaga.github.io/claude-home-base/#phase-5) |
| File explorer | A page to read and comment on the Mac's files, tailnet only | [`misc/file-explorer/README.md`](misc/file-explorer/README.md) |
| Notepad | A short list of what is waiting on each person, with a page to act from | [`notepad/README.md`](notepad/README.md), [`notepad/page/README.md`](notepad/page/README.md) |
| Voice calls | Call the AI from a browser or Telegram | [`voice-bridge/README.md`](voice-bridge/README.md) |
| Search | Keyword and meaning search over files and past conversations | [`search/README.md`](search/README.md) |
| Scheduled jobs | The `~/tasks/<label>/` layout every job uses | [`jobs/README.md`](jobs/README.md) |
| Daily diary | A daily job that writes a diary entry | [`jobs/daily-diary/README.md`](jobs/daily-diary/README.md) |
| Search re-index | A nightly job for search | [`jobs/search-index/README.md`](jobs/search-index/README.md) |
| Resource watchdog | Every 5 minutes: memory, dead services, stalled jobs | [`jobs/resource-watchdog/README.md`](jobs/resource-watchdog/README.md) |
| Trust battery | A per-person charge that sets how much the AI does without asking | [`trust-battery/README.md`](trust-battery/README.md) |
| Slack Home tab | Model dropdowns, health and notepad in the app's Home tab | The header of [`home_tab.py`](home_tab.py) and the Home tab block of [`.env.example`](.env.example) |
| Several Claude subscriptions | Use more than one subscription in turn | The header of [`claude_accounts.py`](claude_accounts.py) |
| Hooks | Stop pushes and commits under the wrong person's name | [`hooks/README.md`](hooks/README.md) |
| Codex backend | Answer a room with OpenAI's Codex | "Codex backend" in [`README.md`](README.md) |

## Updating later

```bash
cd ~/Projects/slack-bot && git pull && venv/bin/pip install -r requirements.txt
launchctl kickstart -k gui/$(id -u)/com.claude.homebase
curl -s http://localhost:3000/health
```

Check: the health JSON prints.
