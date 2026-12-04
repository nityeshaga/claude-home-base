Commit the current changes.

- Stage everything that's uncommitted, including new files. Leave obvious junk out (editor swap files, `.DS_Store`, secrets that look accidentally added) and say so if you skipped anything.
- Read the diff and write the message yourself: a short imperative subject line, and a body only if the why isn't obvious from the diff.
- Do not push.
- If there is nothing to commit, say so and report SUCCESS.
