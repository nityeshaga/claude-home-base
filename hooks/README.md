# Hooks

Claude Code hooks are small scripts the harness runs before a tool call. A hook that exits with code 2 blocks the call and shows its message to the AI. A rule in `CLAUDE.md` can be forgotten in a long session. A hook cannot.

Both hooks here matter only if your AI works under more than one GitHub account, for example for two cofounders. With one account, skip this folder.

| Hook | Blocks |
|------|--------|
| `block-wrong-github-account.py` | A `git push` to a branch whose open PR was opened by a different account than the one signed in to `gh` |
| `block-wrong-git-identity.py` | A `git commit` authored as one known person on work that belongs to another |

They cover two different paths. A push uses the account `gh` is signed in to. A commit uses the name and email in git config. Fixing one does not fix the other.

Both fail open: no PR, no network, no `gh`, or an unknown person lets the command through.

## Install

```bash
mkdir -p ~/.claude/hooks
cp hooks/*.py ~/.claude/hooks/
cp hooks/people.json.example ~/.claude/hooks/people.json   # then edit it
```

`people.json` maps each GitHub login to that person's name and commit emails. Take the emails from real history (`git log --format='%an <%ae>' | sort -u`).

Add the hooks to `~/.claude/settings.json`:

```json
"hooks": {
  "PreToolUse": [
    {
      "matcher": "Bash",
      "hooks": [
        { "type": "command", "command": "python3 ~/.claude/hooks/block-wrong-github-account.py" },
        { "type": "command", "command": "python3 ~/.claude/hooks/block-wrong-git-identity.py" }
      ]
    }
  ]
}
```

## Check it works

```bash
echo '{"tool_input":{"command":"ls"},"cwd":"."}' | python3 ~/.claude/hooks/block-wrong-git-identity.py; echo "exit=$?"
```

That prints `exit=0`, because `ls` is not a commit. To see a block, commit in a test repo as one person from `people.json` while `gh` is signed in as the other. The commit is refused with a message that names both people.
