#!/usr/bin/env python3
"""Block a `git commit` whose author identity belongs to the wrong person.

Why this exists, and why it is not the sibling hook:
block-wrong-github-account.py asks `gh api user`. It gates the ACCOUNT a push
travels on. A commit never asks who is logged in. It asks a file:
`git config user.email`, resolved from the repo config, which every worktree of
that repo shares. So commits can be authored as one person on another person's
PR while the account hook is installed and passing.

Only useful if your assistant commits on behalf of more than one person.

Narrow by design. It blocks exactly one thing: committing as a KNOWN person who
is not the owner of the work. Unknown identity, unknown owner, no repo, no gh,
no network, no people.json: all fail open.

Owner resolution: the branch's open PR author if there is one, else the active
gh account.

People come from people.json next to this file (see people.json.example):
gh login -> name and the email addresses that legitimately sign that person's
commits, canonical address first. Read the addresses out of real git history
(`git log --format='%an <%ae>' | sort -u`); do not guess them.
"""
import json
import os
import re
import subprocess
import sys

def load_people():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "people.json")
    try:
        with open(path) as f:
            people = json.load(f)
    except (OSError, ValueError):
        return {}
    return {
        login: {"name": p.get("name", login), "emails": [e.lower() for e in p.get("emails", [])]}
        for login, p in people.items()
        if isinstance(p, dict) and p.get("emails")
    }


PEOPLE = load_people()


def run(args, cwd):
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=15)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def effective_email(cmd, cwd):
    """The address this specific command will actually sign with."""
    m = re.search(r"GIT_AUTHOR_EMAIL=([\"']?)([^\s\"']+)\1", cmd)
    if m:
        return m.group(2).lower()
    m = re.search(r"-c\s+user\.email=([\"']?)([^\s\"']+)\1", cmd)
    if m:
        return m.group(2).lower()
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        if os.environ.get(var):
            return os.environ[var].lower()
    val = run(["git", "config", "user.email"], cwd)
    return val.lower() if val else None


def owner_of(cwd, branch):
    """Whose work is this? The open PR's author, else the active gh account."""
    if branch and branch != "HEAD":
        raw = run(["gh", "pr", "view", branch, "--json", "author,number,state"], cwd)
        if raw:
            try:
                pr = json.loads(raw)
            except ValueError:
                pr = {}
            if pr.get("state") == "OPEN":
                login = (pr.get("author") or {}).get("login")
                if login in PEOPLE:
                    return login, f"PR #{pr.get('number')} on {branch} is theirs"
    active = run(["gh", "api", "user", "--jq", ".login"], cwd)
    if active in PEOPLE:
        return active, "they are the active gh account"
    return None, None


def main():
    if not PEOPLE:
        return
    payload = json.load(sys.stdin)
    cmd = payload.get("tool_input", {}).get("command", "")
    if not re.search(r"(^|[;&|(`]|\s)git\s+(-\S+\s+|--\S+(=\S+)?\s+)*commit\b", cmd):
        return
    if re.search(r"<<|\becho\b|\bgrep\b", cmd):
        return

    cwd = payload.get("cwd") or os.getcwd()
    if run(["git", "rev-parse", "--is-inside-work-tree"], cwd) != "true":
        return

    email = effective_email(cmd, cwd)
    if not email:
        return  # git will refuse on its own, loudly

    signer = next((k for k, v in PEOPLE.items() if email in v["emails"]), None)
    if not signer:
        return  # the assistant's own identity, a bot, anything unmapped: not this hook's business

    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd)
    owner, why = owner_of(cwd, branch)
    if not owner or owner == signer:
        return

    want = PEOPLE[owner]
    print(
        f"Blocked: this commit would be authored "
        f"{PEOPLE[signer]['name']} <{email}>, but the work belongs to {owner} -- "
        f"{why}.\n"
        f"The address comes from git config, not from `gh auth`, so switching "
        f"accounts will not change it.\n"
        f"Set it for this commit:\n"
        f"  git -c user.name='{want['name']}' -c user.email='{want['emails'][0]}' commit ...\n"
        f"or for this worktree:\n"
        f"  git config user.name '{want['name']}' && "
        f"git config user.email '{want['emails'][0]}'\n"
        f"Check the repo default with `git config user.email` before assuming it is right.",
        file=sys.stderr,
    )
    sys.exit(2)


main()
