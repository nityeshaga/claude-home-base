Get rid of the uncommitted changes, recoverably.

- Never delete work. Put everything uncommitted, including untracked files, into a stash whose message starts with "discarded via explorer" and includes the branch name and the date.
- The working tree must be clean afterwards.
- Report exactly what was set aside (file names) and the stash entry name so it can be recovered with `git stash pop` or `git stash apply`.
- If the tree is already clean, say so and report SUCCESS.
