Bring the latest main into the current branch.

- If you're already on the default branch (main or master), this is just a fast-forward pull. Do that and report what came in.
- Otherwise: fetch, then merge the default branch into this branch. Do not rebase, and do not switch branches.
- If there are uncommitted changes, stash them first with a message naming this branch and the time, merge, then pop the stash back. Say that you did.
- If the merge produces conflicts: resolve the ones that are mechanical (whitespace, lockfiles, generated files, non-overlapping edits git couldn't auto-merge). For anything that needs a judgment call, leave the conflict markers in place, list the files, explain the choice in a sentence each, and end with STATUS: NEEDS_INPUT. Never guess at conflicting logic.
- If the stash pop conflicts after the merge, leave the stash in place, say so, and end with STATUS: NEEDS_INPUT.
- Report what came in: number of commits and the subjects of the most recent few, and whether anything conflicted.
