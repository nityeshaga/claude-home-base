# Intent buttons

One file per button on the git strip. The file is the whole instruction the
spawned Claude session gets, after a fixed preamble (repo path, branch, status,
and the STATUS protocol) that lives in `server.py` (`_INTENT_PREAMBLE`).

Edit a file to change what the button means. Add a button by adding a file and
an entry to `INTENTS` in `server.py`.
