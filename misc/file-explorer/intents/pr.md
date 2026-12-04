Open a pull request for the current branch.

- If there are uncommitted changes, commit them first (same rules as a plain commit: stage everything sensible, write the message from the diff).
- If you're on the main branch, stop and ask what branch name to use — do not open a PR from main.
- Push the branch, with `-u` if it has no upstream.
- Pick the GitHub account that owns the remote (`gh auth status` / `gh auth switch`) before creating anything.
- Create the PR against the repo's default branch with a title and a description that explain what changed and why, drawn from the commits. If a PR for this branch already exists, don't open another — report its URL.
- End with the PR URL on its own line.
