#!/usr/bin/env python3
"""Block a git push when the branch's open PR was authored by another account.

Why this exists: `gh auth switch` sets the ACTIVE account for the whole machine,
and an always-on assistant runs several sessions at once. Session A switches to
one person's account, session B switches to another's, session A pushes, and
the push lands under the wrong name on someone else's PR. That is shared mutable
state, not a discipline problem, so a reminder in CLAUDE.md cannot fix it.

Only useful if your assistant works under more than one GitHub account.

Narrow by design: it only fires when the branch already has an OPEN PR whose
author differs from the account that is about to push. Everything else (no PR,
no network, not a repo, gh missing) fails open and lets the push through.
"""
import json
import os
import re
import subprocess
import sys


def run(args, cwd):
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def main():
    payload = json.load(sys.stdin)
    cmd = payload.get("tool_input", {}).get("command", "")
    # A real push, not the word inside a heredoc, an echo or a grep.
    if not re.search(r"(^|[;&|(`]|\s)git\s+(-\S+\s+|--\S+(=\S+)?\s+)*push\b", cmd):
        return
    if re.search(r"<<|\becho\b|\bgrep\b", cmd):
        return

    cwd = payload.get("cwd") or os.getcwd()
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd)
    if not branch or branch == "HEAD":
        return

    raw = run(["gh", "pr", "view", branch, "--json", "author,number,state"], cwd)
    if not raw:
        return  # no PR for this branch yet -- nothing to contradict
    try:
        pr = json.loads(raw)
    except ValueError:
        return
    if pr.get("state") != "OPEN":
        return
    pr_author = (pr.get("author") or {}).get("login")
    if not pr_author:
        return

    active = run(["gh", "api", "user", "--jq", ".login"], cwd)
    if not active or active == pr_author:
        return

    print(
        f"Blocked: you are signed in as {active}, but PR #{pr.get('number')} on "
        f"branch {branch} is authored by {pr_author}. Pushing now would attribute "
        f"the commits to the wrong person.\n"
        f"Run `gh auth switch --user {pr_author}`, confirm with `gh api user --jq .login`, "
        f"then push again. Another session can flip the active account between the "
        f"check and the push, so re-check right before pushing.",
        file=sys.stderr,
    )
    sys.exit(2)


main()
