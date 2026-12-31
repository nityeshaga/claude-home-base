# Claude Home Base

> This branch is Cargo Chief's hardened fork. It is not ready for Slack traffic yet.
> The first safety gate permits only explicitly configured Claude rooms using
> `--permission-mode auto` and refuses startup when user/approver allowlists are empty.

## Cargo Chief safety gate

Before every Claude spawn, the harness verifies that the configured workspace has clean
`agent-kit` and `docs` shared clones on `master`, a tracked non-empty autonomous overlay, a current
generated `AGENTS.md`, and a `CLAUDE.md` symlink to it. Room entries must explicitly provide the
root, permission mode, overlay, private escalation channel, primary model/effort, explicit OpenAI
fallback, and role.

The `docs` clone keeps itself current. At startup and then every 15 minutes
(`DOCS_FETCH_INTERVAL`) the bot fetches `origin master` for each root a valid room entry names,
through the GitHub App wrapper (`with_github_app_token.py`) with a read-only token request. It skips
a root whose wrapper does not downscope tokens. SSH GitHub remotes are rewritten to https so the
wrapper's token is used, never an ambient SSH key. After that fetch, and at each preflight, it
fast-forwards local `master` to the local `origin/master` (`fast_forward_shared_clone`). A
fast-forward runs only on a clean `master` whose HEAD is an ancestor of `origin/master`, holds
`docs-ff.lock` in the clone's git dir (preflight's clean check runs under the same lock), and never
resets, rebases, stashes or fetches. Harness git runs without repo hooks or fsmonitor and with only
`PATH`, `HOME` and `LANG` from the bot's environment. A failed fetch or fast-forward logs a warning
and the session starts anyway. `agent-kit` is never fast-forwarded: installed skills symlink into
it, so updating it stays an operator step, and preflight only warns when it is behind.

The bot executes the wrapper from the root's `docs` tree, as it already does for review and
quick-lane lookups, so a merged change to `docs/scripts/ops/` runs in the bot within about 15
minutes.

A top-level `default_channel` entry, with the same required keys, serves every channel the app is
invited to that has no `channels` entry of its own. It never applies to DMs, which use `dm_users`,
and a default marked `review_only` is ignored. In a default-served channel the agent acts only on
an authorized sender's mention, and on that sender's plain replies in a thread the agent already
works in (an existing thread workspace for that channel and thread). It never acts on plain
channel posts, so it does not talk over people it was not asked to join. Without `default_channel`,
an unlisted channel refuses with "not Cargo Chief configured", as before.

A room entry may add `"review_only": true` (for example `#pr-reviews`, with
`autonomous_overlay` pointing at the kit's `modes/review-only.md`). Plain posts there are ignored;
a mention from any human member, or from a bot listed in `peer_review.peer_bot_user_ids`, carrying
exactly one `https://github.com/Cargo-Chief/<repo>/pull/<n>` link starts a fresh, harness-built
`cc-code-review high` turn. The sender is marked `review_requester` with no approver
authority, and the turn gets a read/PR-write GitHub token request, no AWS variables or Slack
secrets, and extra deny rules. It never resumes, steers, escalates or registers a reply route, and
`bot.py --escalate`, `--forward-to` and `/internal/forward` refuse review-only rooms server-side.
`/internal/forward` answers only the same-machine CLI: a loopback peer with a loopback `Host`, and none
of `Cf-Connecting-Ip`, `Cf-Ray`, `X-Forwarded-For` or `Origin`, so tunnel, proxy and browser traffic
gets 403 (`_is_direct_local_request`).
Before the turn the harness refuses the agent's own PRs (`peer_review.self_github_login`), PRs that
are not open, PRs it cannot look up, a GitHub wrapper too old to downscope its token, an unreadable
cap record, and PRs past twice `peer_review.max_reviews_per_pr` (default 3, range 1–10) started
turns in 24 hours. At most two requests are admitted at once and each requester may make ten an hour; a
redelivered mention is handled once. Each request writes one `REVIEW_REQUEST` audit line; a peer's
hand-back writes one with outcome `review_ended` or `review_ended_unmatched` instead. A
review-only room without a valid `peer_review.self_github_login` is refused.

Each request for the same PR is the next pass. `review_post.py` stamps every review body with a
hidden marker (`<!-- cc-peer-review pass=N mode=… head=… -->`), and the harness reads the agent's own
Bot-authored marked reviews when it looks up the PR (`plan_review_pass`); the latest marker sets
the pass and the base, and `review_post.py` strips marker-shaped text from the model's body before
stamping. With no marker the turn is pass 1, a full review. Passes 2 to `max_reviews_per_pr` review
only the commits since the last marked head (`cc-code-review --since`, which falls back to a full
review after a rebase). Every pass goes through the agent's open threads: a reply naming the fix or
accepting or rejecting the author's reason, then a resolve for each fixed or accepted one; a thread
whose reply failed is not resolved. A review token may be refused a resolve: a thread named in
`--resolve` whose latest comment is still the agent's own reply (read again after posting) then
counts as settled, and the approval's body asks the author to resolve it. A refusal on a thread the
agent has not answered, or any other resolve error, still blocks the approval; every failure carries
GitHub's error text. `threads` lists such a thread as `answered`. After the last pass a request runs a close-out instead of being
refused, numbered as the last pass: the thread work over the commits since the last pass, and a
`cc-code-review --since` run with findings only when those commits go beyond the fixes, so a commit
that adds scope late is reviewed rather than left to a person. It approves only when no thread is
left open and the last reviewed head is still in the branch history, and requests changes when a
new finding must be fixed. Only a thread still in dispute goes to Kirk, named in the body whatever
the verdict. A rewritten branch cannot be approved, so that close-out only comments; every close-out
marks the head it checked, and the next request starts from there. One review runs per PR at a time. The 24-hour cap is a rate limit at twice the pass cap.

The turn posts only through `review_post.py`, run under the GitHub App wrapper with the absolute
paths the task names. The deny rules block the raw reviews and GraphQL endpoints because they cannot
see a payload file, so the script reads the payload and enforces the rules in code. It posts only to
the PR the harness admitted (`CARGO_CHIEF_REVIEW_PR`). `submit` posts one review with validated
inline comments and an explicit verdict (`comment`, `request_changes` or `approve`) against the
current head, then resolves the threads named with `--resolve`, which must be threads this agent's
Bot account started (`threads` lists them). An approval needs an open, non-draft PR whose head has
not moved, no inline findings, none of the agent's own threads left open, a requester listed in
`peer_review.github_logins` (Slack user ID to login, passed in by the harness), and a PR the agent did
not write. A requester may get an approval on their own PR, and a bot approval counts toward branch
protection's required review; both are by design. Which threads a new head fixes, and the verdict
itself, are the model's judgement. A review turn's file tools are denied inside the checkouts
(`claude-home-base`, `docs`, `agent-kit`, `repos`, `worktrees`). Bash deny rules match command
text, so a shell write into those checkouts, or code the agent writes under `work/` and runs, is
not blocked: the script's checks are guardrails rather than a sandbox, and a turn that ignores its
task can still use its PR-write token directly.

The review task asks the model to end its final reply with a line reading `REVIEW COMPLETE`
(`REVIEW_DONE_MARKER`; case, trailing punctuation and markdown emphasis are ignored). The message
carrying that line is posted as the reply as soon as it arrives, without the line. A review turn
ends at the first `result` after it while no background subagent it started (the review's
finders) is still running. Any other `result` pauses the turn: its text folds into the status
line, and the turn continues when a finder's notification starts the next one. The one exception is
a usage-limit notice the CLI wrote itself (message model `<synthetic>`, text matching
`is_claude_limit_notice`, e.g. "You've hit your 5-hour limit"): no finder can progress after it, so
the turn ends at its next `result` rather than idling into the inactivity timeout, and the review
moves to the Codex fallback (below) unless it already posted its reply. Model text that merely quotes such a line, as a
review of this code will, is ordinary text in every turn. The notice also starts the account-wide
limit pause until the reset, read in the zone the notice names (else the host's local time), so
further reviews start on the Codex fallback. A review that
already posted its completion line and then times out ends without a timeout note. Background shell tasks and `Monitor`
timers are not counted; they die with the process. While a finder is tracked (at most 30 minutes
each) the inactivity limit does not fire, so `REVIEW_MAX_RUNTIME` (45 minutes) is the bound that
always holds; otherwise the usual inactivity limit applies. A review holds its review slot until
it ends and never takes one of the work-turn admission slots, so two long work turns cannot hold a
review in its queue until it times out. A timeout or an authorized user's `stop` kills the process; a review is never
resumed. A review turn never consumes a bundle or parking claim.

The sending side is `bot.py --request-review <PR URL>`, which normal turns are told about. It
takes only the URL, checks that the PR is open and authored by this agent's own App, and posts
`<@peer> please review <URL>` in the single review-only room to the single configured peer bot.
A review turn cannot run it, and the sender stops at the same per-PR budget the peer enforces (twice `max_reviews_per_pr` per 24 hours). Each call, including a failed Slack post, writes a `REVIEW_REQUEST_SENT` audit line.

When the review ends, the asking thread is woken. The sender records the request message against
the thread that ran it and that turn's person (`review-notices.json` in the state directory, file-locked, kept 26 hours, which outlasts a peer's 24-hour deferred review; an
unreadable record raises rather than being reset). After a review turn that a peer bot requested
and that started, the reviewer's harness posts, once its claims are released, exactly
`<@requester> my review turn on <URL> has ended. Any verdict is on the PR; if there is none, the
review stopped early.` in the request's thread. The requester's intake treats only that exact text
from the peer bot as a hand-back, never as a request; a matched one is taken once (audited
`review_ended`, else `review_ended_unmatched`). The thread is woken only in three cases, so a forged
origin cannot start a turn elsewhere:

- its own Claude session is live in that channel;
- it is on the Codex fallback, and the harness's record of its Codex session names that channel and
  the person who requested the review, that person is still authorized, and the record's last Codex
  turn ended after the request was sent; or
- it is on Claude with no live session, and the harness's record of its Claude session meets the
  same conditions.

The harness, not the requesting turn, writes those records after every turn. A forwarded reply
keeps the person already recorded. These records name no one, so they never wake:

- a CLI post that names a session (`--send`, `--send-result`);
- an older record that holds only a session id.

A request filed before the requester was recorded never resumes a recorded session.

Home-base posts a note there and runs a turn whose sender is the peer bot with `review_notice`
authority (no operator or approver authority, no reply routes, no handoff; steered into a running
turn it counts as a second sender, so that turn cannot hand off either). Any process the turn runs,
runs as the thread's person, never as the peer bot. A notice spawns a Claude process only to resume
the recorded Claude session as its recorded person (audited `woken_resumed`). Just before the spawn,
the harness checks that the record still names that same session, channel and person, so the notice
never resumes a substituted session or starts a fresh one. It evicts by the work-eviction rule below
(`_eviction_candidates`). When that rule leaves nothing to evict, it waits for a session to become
evictable (`NOTICE_SLOT_WAIT`, 24 hours, polled every `NOTICE_SLOT_POLL` seconds) rather than give up,
then re-checks that the peer bot, the room and its policy are unchanged and resumes. When the resume
cannot run, the thread gets the "tell me to continue" note and a
`REVIEW_NOTICE` line with one of these outcomes:

- `idle_record_changed`: the record changed after the hand-back;
- `idle_other_user`: another person's process holds the thread;
- `idle_moved_to_codex`: the thread moved to Codex;
- `idle_full`: no work slot opened within 24 hours;
- `idle_config_changed`: the peer bot, the room or its policy changed while it waited for a work slot
  or behind another turn;
- `idle_no_session`: no live session to wake and nothing recorded to resume;
- `idle_provider_changed`: the thread changed provider while it waited;
- `idle_resume_failed`: the resume failed before anything was posted;
- `idle_resume_died`: the resumed process exited without a word.

It never
starts a Codex session: on Codex it runs only if the recorded session resumes in the thread's current
directory as that same person, checked again when it runs (`resume_only`). That also holds when a
Claude notice turn hits a credit limit mid-turn and replays on Codex. In every other case, and for a
stopping or review session, a work room (a non-review `channels` entry, or a `default_channel` room
thread the agent already has a workspace for: `_notice_room`) gets only a "tell me to continue" note. A failure before the thread hears anything puts the record
back. Each outcome writes a `REVIEW_NOTICE` audit line. If charging the sender cap fails after the
request posts, the CLI still reports it requested, with a warning not to request again.

A request the peer refuses (busy, queue full, cap, closed PR, and the other fixed replies in
`review_requests.REFUSAL_REPLIES`) runs no review turn, so no hand-back follows. A refusal sent to a peer
bot therefore mentions it (`_to_requester`). The requester's intake treats exactly `<@self> <fixed reply>`
from the peer bot in a recorded request's thread as an end (`refusal_reason`, audited `review_refused`).
It takes the record (retrying briefly, since a fast refusal can land before the sender records its
request), so the thread stops counting as waiting, and tells the thread the same way a hand-back does:
the reason, and no instruction to read the PR. `BUSY_REPLY` is not in the set: it answers a follow-up
in a thread whose review is still running, and that review will still hand back. A refusal record is never restored,
because no hand-back would ever take it. Both agents must run this together. An older reviewer sends
refusals without the mention, and the requester never hears them.

One Slack thread holds one ticket or topic. When a turn is asked for different work, the agent
writes `{"title": ..., "brief": ...}` to its thread's `handoff-claim.json` and ends the turn,
adding `"bundle": "CN-####-slug"` when it already created that work's worktree bundle, and
`"channel": "C..."` when the new thread belongs in another room. Which room is the agent's call,
from what the requester asks for or what the team has taught it; the harness holds no notion of
which rooms send work where. The
harness takes the claim before the turn releases its lock, so the next turn in the thread can
neither discard nor supply it. Once the turn has completed, the harness:
1. opens a new top-level thread in the claim's room, else the same room, with the title and brief
   as Slack-escaped text. A thread opened in another room says it came from "another room" rather
   than linking back, so a private source room never leaks; the source thread still gets the link;
2. moves the named bundle's mapping to the new thread, releasing it from the source thread and
   closing the source's idle process so its next turn resumes outside the bundle (a source mid-turn
   is marked and replaced on its next turn). If the move
   fails, the new thread still starts and both its first message and its first turn say why the
   bundle stayed behind;
3. starts a fresh session there with the brief as its first turn, under the destination room's
   policy (root, role, model, overlay and escalation channel are that room's, so a support room can
   hand work to an eng room);
4. links the new thread from the source thread.

The new turn runs as the person whose message started the source turn, re-checked against the
allowlist. Its envelope carries `handoff_from_thread` and never `named_approver`, so it can do
routine work, but any approval gate needs a person's message in the new thread. A person's reply
that reaches the new thread first takes over, and the brief is not steered into that turn.

The harness refuses a claim from:
- a review turn or a handoff turn;
- a stopped, timed-out or failed turn;
- a Codex turn that escalated or whose delegate result was withheld;
- a forwarded reply;
- a turn more than one person wrote into;
- a thread whose delegation budget is exhausted or awaiting verification;
- a claim naming a bundle it cannot move: owned by another thread, over the live cap, invalid, or
  for a ticket the title does not name;
- a claim naming another room that:
  - has no `channels` entry of its own (a room only `default_channel` serves stays mention-to-start),
    or whose entry does not resolve (`resolve_room_policy`);
  - is review-only, or is any entry's `private_escalation_channel`;
  - works in a different root while the claim moves a bundle;
  - Slack reports as a DM or group DM, or as a room the bot is not a member of;
  - does not list the requester as a member (`conversations.members`), or fails the channel filter
    (`_channel_allowed`, checked only once the bot's membership is confirmed, so a failed lookup is
    never cached).

  A DM id or a channel name is refused when the claim is read. Moving work from a private room to a
  public one is allowed; the prompt tells the agent to write the brief for the destination's audience.

Every refusal is posted in the source thread and nothing opens. A post Slack still refuses is
reported there as `HANDOFF_FAILED`.

`bot.py` refuses `--send`, `--send-result` and `--channel` from a thread session (one with
`CARGO_CHIEF_THREAD_WORK_DIR` set, on either provider) unless the message replies in an existing
thread (`--thread`) or forwards its reply back to the session's own thread (`--forward-to` equal to
`CLAUDE_THREAD_TS`, without `--with-votes`): a thread opened that way starts no
session and strands the bundle in the source thread.

The claim is read through one no-follow descriptor, capped at 16 KiB. Audit lines:
`THREAD_HANDOFF` (opened), `HANDOFF_REFUSED`, `HANDOFF_FAILED` (Slack refused the new thread), and
`BUNDLE_BOUND` or `BUNDLE_REFUSED` with `VIA:handoff` for the bundle move. `THREAD_HANDOFF` and
`HANDOFF_FAILED` log the source room as `CHANNEL` and the destination as `TO_CHANNEL`; the bundle
lines log the destination as `CHANNEL`. Every bundle binding
runs under one lock, and a move releases the source before binding the target, restoring it if the
second write fails.

A turn can also message another of the agent's own threads in the same room (ADR-0014), for example
to tell a thread waiting on a PR that it merged. The turn writes `{"thread": "<target ts>", "text":
...}` (1-4,000 characters) to its thread's `thread-message.json`; the claim is read like the handoff
claim (one no-follow descriptor, size cap, exact keys, deleted after reading), one per turn, at both
the Claude and Codex turn-end sites. Once the turn completes, the harness posts
`Message from <link to the source thread>: <text>` (Slack-escaped) in the target thread and starts a
turn there as the same person. That turn's envelope carries `thread_message_from_thread` and never
`named_approver`; it cannot hand off or send a thread message itself. It reaches the target's live
idle session, waits behind a running turn rather than steering into it, or resumes the target's
recorded Claude or Codex session under the hand-back rules above (`resume_session`, `resume_only`,
the work-slot wait and re-check). After every wait, behind a running turn or for a work slot, it is
re-admitted: the person still allowed, the room and policy unchanged, and the thread's record still
naming that person and channel. A live session's record is checked again inside the turn lock before
anything is sent. A `stop` in the target thread while the message waits drops it. When none of that
can run, the target gets an "I could not pick up the message above" note. It is not journaled, so a
restart never resends it as the person's own message. A turn that answers `SKIP` still sends its
thread message and handoff.

The harness refuses, with a note in the source thread, a message:
- from a review turn, or from a turn started by a thread message, a review notice, a peer, a handoff
  or a restart (no chains);
- from a stopped, timed-out or failed turn, a Codex turn that escalated or was withheld, a forwarded
  reply, or a turn more than one person wrote into;
- to the source thread itself, or to a thread outside a work room (`_thread_message_room`: a
  `_notice_room`, so never a review-only room, or the same 1:1 DM). In a DM both threads must be in that
  one DM, the source turn must be an `im` event, and Slack must confirm the DM's counterpart is the
  source person (`_dm_counterpart`, cached only once confirmed; any lookup error refuses). Group DMs,
  other DMs and a DM id listed under `channels` are decided by the usual room rule and refused. Review
  notices do not get the DM rule;
- to a thread whose session record (Claude or Codex, whichever the thread runs on) is missing, an old
  bare id, or a CLI registration naming no one; is in another channel; or names another person;
- to a thread whose live process belongs to another person;
- to a thread that would run on Codex only because Claude is paused at its usage limit, when it has no
  Codex session to resume (`refused_limit_paused`, rather than a misleading `no_record`);
- when the source turn's person is no longer in `AUTHORIZED_USERS`.

Audit lines: `THREAD_MESSAGE` with `OUTCOME:` `sent_live`, `sent_resumed`, `sent_codex`,
`refused_<reason>`, `refused_source`, `failed_<error>`, `stopped`, `error_<type>` (the target turn
raised; the target gets the idle note), or an `idle_*` outcome: those listed for hand-backs, plus
`idle_no_session` (no live session and nothing to resume), `idle_provider_changed` (the thread
changed provider while it waited) and `idle_record_changed` (the live session's record no longer
names the person).

Two limits are deliberate:
- No chains is enforced against cooperative sessions only. Every session runs as the same Unix user,
  so one session can write another thread's claim file, the same limit as `handoff-claim.json` and
  the Slack bot token (CN-9838). The bound is the target checks above, which the harness applies at
  turn end whatever wrote the file.
- A turn whose process exits after it has already replied still has its claim taken and acted on,
  as with handoffs. A turn that dies without replying, times out or is stopped sends nothing.

A work turn can also wait on a PR (thread-wake plan phase 3). `bot.py --wait-pr <PR URL>` and
`--unwait-pr <PR URL>` only add a request for one open `https://github.com/Cargo-Chief/<repo>/pull/<n>`
to the turn's claim (`pr-wait.json` in the thread workspace, `CARGO_CHIEF_PR_WAIT_FILE`, which review
turns never get; parallel requests in one turn are serialized by `pr-wait.json.lock`). Like a thread message, the harness takes the claim at turn end (`_take_pr_wait` at
both turn-end sites) from the workspace it owns, so the channel, thread and person are that turn's,
never the environment's. It refuses the claim from a review turn, a stopped or forwarded turn, a turn
more than one person wrote into, and any turn home-base started (a PR wake, a review hand-back, a
thread message, a peer's turn, a handoff or a restart resume: `harness_chained or restart_resume`), so
wakes never chain. `_apply_pr_wait_requests` then checks the thread is a work thread for that person,
reads the PR (refused unless open), registers the wait (`pr_waits.py`, `pr-waits.json` in the state
directory, file-locked; an unreadable record raises rather than being reset, and a malformed wait is
dropped on read) and posts the outcome in the thread. One turn's requests apply at a time, so a later
turn's `--unwait-pr` cannot overtake an earlier lookup. A claim no turn end took (a turn that timed out,
died, was stopped or moved to the fallback mid-turn) is discarded at the next turn start or on stop with
a note in the thread and a `PR_WAIT … OUTCOME:dropped` line, never silently. A thread holds at most
five; registering the same PR again restarts its quiet clock and takes the fresh read as its baseline,
and another person's turn cannot take over the wait (`refused_other_person`). `--list-pr-waits` lists the
thread's waits read-only. Each outcome writes a `PR_WAIT` audit line. As with every claim, this holds
against cooperative sessions only: sessions share one Unix user, so one could write another thread's
claim file.

The server polls each waited PR every five minutes through the GitHub wrapper with a read-only token
(`gh pr view`; the check status is a second, best-effort read that also asks for `checks` and
`statuses`, and stays unknown when refused). It keeps only state, draft, mergeability, the head SHA,
review ids and whether every check finished, never review or PR text, and leaves out the agent's own
reviews (its thread replies are reviews too). The first read is a baseline. A change wakes the
thread once: a new review, merged, closed, reopened, ready for review or converted to draft, a merge
conflict, or every check finished (from pending or not yet reported). A push restarts the quiet clock
without a wake.

When GitHub event subscriptions are available (`pr_wait.events` in `model-config.json`, on unless
set to `false`), one daemon thread keeps a subscription (`gh event subscription create`, re-created
an hour before its 24-hour expiry) and a `gh event listen --follow --jq .type` child per waited PR,
each through the wrapper, so every reconnect (at most 50 minutes apart) mints a fresh token. An event
only brings that PR's poll forward; only its type is read. A refused subscription or listen is logged
once and backed off (5 minutes doubling to 6 hours), and polling carries on. A wait that ends has its
listener's process group stopped (the wrapper does not forward signals to `gh`) and its subscription
deleted with the command saved when it was created.

A thread is woken at most once per ten minutes, never while its turn, a background subagent or a
queued hand-back is running; changes in between coalesce into the next wake. `_start_pr_wake` uses the
thread-message target rules: a work room or the person's own DM (`_thread_message_room`), a session
record naming that channel and person, the person still allowed, and no other person's live
process. Waits in one thread registered by different people wake separately, each as its own
person. It posts `PR <url>: <kinds> — picking it up` and starts a turn through the thread-message
wake path (`thread_message={"pr_wake": ...}` in `process_message_async`): the live session, else the
recorded Codex or Claude session, else the idle note. The envelope's `pr_wake` names only the PR and
the kinds; the turn is an operator, never an approver, cannot hand off, message another thread or
register a wait, is not journaled, and is told to read the PR itself with `pr_status.py`. A failed
post keeps the change for a later try, and so does a failed room check (`failed_room`, which
`_dispatch` matches by name), up to `ROOM_RETRIES` (six, ten minutes apart) before the wait ends
(`ended_room`). The kinds move in flight before the turn starts and leave it when the turn ends
(`finish_wake`), so a restart in between wakes the thread again (`recover` at startup). A wait ends
once the turn carrying a merge or close has ended.

A PR with no change for 24 hours gets `PR <url> has been waiting 24h with no review or change — needs
a person` in its thread, with no agent turn. It repeats at most once per further 24 hours (48h, then
72h), three times, and on the fourth quiet day the wait ends with a final note. Any change resets the
count. Notes pause while polls are failing, since an outage is not a quiet PR, but only for 24 hours:
a PR that can never be read again still reaches a person and ends. A note is claimed under the
record's lock before it is posted, released if the post fails, and released at startup if the process
died before posting it; a wait re-registered while its final note posts is kept. A thread whose room
check keeps failing ends its wait silently. Listeners run in their own process groups, so shutdown
sets `_shutting_down` first, signals every listener at once, then stops them and deletes their
subscriptions (a reconcile racing it starts nothing), and a listener that exits at once has its
subscription deleted too.

Audit lines: `THREAD_WAKE | CHANNEL | THREAD | PR | SOURCE:poll|pr_event|turn | KIND:<kinds> |
OUTCOME:` `woken_live`, `woken_resumed`, `woken_codex`, `idle_<reason>`, `failed_room`,
`failed_<error>`, `ended_room`, or, for
`KIND:stale`, `noted_<n>`, `ended` and `ended_room`. Turn-time idle exits (`SOURCE:turn`) use the
thread-message outcomes above.

Every Slack ingress path checks the current sender. Unauthorized DMs, channel messages, mentions,
button actions, forwarded replies, stops, and mid-turn steering are refused before reaching a live
agent process. The one exception is a mention in a review-only room, which any member or listed
peer bot may send and which can only start the review turn above. Claude remains primary; a room can move to its OpenAI fallback only after the
harness recognizes Claude's account credit-limit response.

Secrets load from `~/.config/cargo-chief/home-base.env` by default, never from the checkout.
The governed launcher still supports Claude delegates, although no thread routes one there now
that Claude owners delegate natively; for them it reads `CLAUDE_CODE_OAUTH_TOKEN` from that same file (or
`CARGO_CHIEF_ENV_FILE`) and sets it only on the Claude delegate's environment, because the
owner session's shell does not reliably carry it.
Logs, session maps, forwards, votes, stderr, and temporary artifacts live under the external
`CARGO_CHIEF_RUNTIME_DIR`. Gate A permits two live work sessions plus one peer-review session
(`REVIEW_SESSION_SLOTS`, `session_lifecycle.ReviewSlots`). Reviews never evict. Up to two more
(`REVIEW_QUEUE_DEPTH`) wait for the slot, with one queued note, for at most an hour
(`REVIEW_QUEUE_WAIT`); past either bound the request is refused aloud (`refused_queue`), with
`QUEUE_FULL_REPLY` or `QUEUE_TIMEOUT_REPLY`. A review that
waited re-checks that the PR is still open, then picks its provider. At the work cap the oldest
idle work thread is evicted. A thread that asked a peer for a review in the last two hours
(`REVIEW_WAIT_PROTECTION`) goes only when no other idle thread is left, and only if its hand-back could
resume the closed session: a work room (`_notice_room`) whose session record still names the requester
(`_unresumable_waiters`, the same test the hand-back applies). A `default_channel` room counts only for a
thread the agent already has a workspace for, the same check that lets it answer unmentioned replies
there (`_known_default_thread`). Any other asker, such as one in a `dm_users` DM, is spared for those two
hours as before. A thread whose
hand-back is being delivered (`LiveSession.waking`) is never chosen, nor one whose background subagent
is still running or whose owner is still acting on a finished one (`BackgroundAgents.running`, until
the owner's next `result`, and never longer than 30 minutes). The hand-back's slot wait uses the same
rule (`_eviction_candidates`). When the rule leaves nothing to evict, a new thread is refused with
`SESSIONS_FULL_REPLY`, unless the quick-answer lane handed it off, in which case it queues (below). A hand-back that arrives after a restart, or finds no slot within 24 hours,
gets only the note. A turn stops after at
most 15
minutes without owner output; a native subagent's streamed events count as output, and so does an
owner tool call that is still running (for up to 30 minutes per call), so a quiet test run is not
cut off. `TURN_TIMEOUT` logs `LIMIT:inactivity` or `LIMIT:hard`. On the OpenAI
fallback a governed delegate retains its own bounded call timeout and generation-token allocation;
its held launcher lock keeps the owner alive long enough for the launcher to meter the return, and
the owner receives a fresh inactivity window when the delegate exits. A hard limit, `MAX_TURN_RUNTIME` (default three hours, 600–21600 seconds), still
prevents a continuously noisy or repeatedly delegating turn from holding one of the two admission
slots forever; the status line and progress notices show a long turn is moving. Gate A also writes
metadata-only audit records, removes stale temporary files at startup, and refuses file transfer or
transcript search. Additional Slack threads wait behind the two active turns and start automatically
when capacity is available; requests are not discarded at the session cap.

When a person's work turn reaches the hard limit and its process stopped, home-base continues it by
itself (`continues_after_limit`, `_limit_resume_ready`, `_start_limit_resume`) up to `MAX_LIMIT_RESUMES`
(three) times in a row, and each time only if the stopped turn made visible progress: a worktree of the
thread's bound or pending-claimed bundle changed (`_progress_bundles`, `bundle_fingerprint`,
`bundle_progressed`), or the turn posted agent text in the thread (`texts_posted`, counted in `on_text`
only and read before the reporter's stop flush, so the stop note, the flushed narration, the status line
and progress notices never count). The check runs no git: the agent controls a worktree's config and
attributes (fsmonitor, filters, diff drivers), which git would run inside home-base. It reads the
worktree's `HEAD`, its branch ref and reflog, and a stat walk (path, size, mtime) of its files that skips
`.git`, dependency and build directories (`PROGRESS_SKIP_DIRS`), only for a real child of the bundle whose
`.git` file names a worktree of a canonical clone in the root or `repos/`. Every read opens without
following a symlink or blocking on a FIFO (`_read_head`), a branch ref must resolve inside the clone's
`.git`, and each walked directory must be the inode it was listed as. Listing is bounded by
`PROGRESS_MAX_REPOS` and `PROGRESS_MAX_ENTRIES` (cut short: no progress, logged); a walk past
`PROGRESS_DEADLINE` or the entry cap, or one that hits an unreadable directory, is no file evidence, while
a moved HEAD, branch or reflog still counts. A worktree absent from the baseline counts only if it was
created or committed to after the turn began, so merely claiming an existing bundle is not progress. Both
passes run on their own threads (`BackgroundFingerprint`): a turn never waits for its baseline, and the
stop waits at most `PROGRESS_DEADLINE` for both together. An edit made before the baseline finishes is
missed, which only ever reads as less progress. With no progress, or once the third continuation also reaches the limit, the stop note
says the work needs a person and `TURN_LIMIT_RESUME` audits `needs_person_no_progress` or
`needs_person_exhausted`. The count is how many continuations led to the turn (`limit_resumes` on the
continuation, its `restart_resume` and its journal entry, so a restart neither resets nor spends it); a
person's message that becomes work in the thread starts it again (`_note_thread_work`, read through
`_thread_work_at` against the turn's start, or for a continuation against the limit that led to it, since
earlier work would have cancelled it); once a continuation's last check passes it is marked `running`, and
newer work then joins it rather than cancelling it or removing its journal entry, and resets the count in
that entry (`TurnJournal.reset_limit_resumes`) so a restart keeps the reset, while home-base's own turns, review notices, peer and
thread-message turns and the continuation itself never note work. A turn recovered after a restart can
continue too, with the count its entry carried.

A continuation runs in the same thread with `TURN_LIMIT_RESUME_NOTE` once the stopped turn releases
its locks. It is a `restart_resume` turn marked `turn_limit` (journaled, no route claim, relevance rule,
quick lane, steering or handoff), and its envelope carries `turn_limit_resume_at` with the person's
operator authority, never approval. A review, a notice, peer, thread-message or forwarded turn
(`home_base_turn`), an inactivity stop, a process that may still be running, a thread someone stopped,
whose bundle was handed off or that now routes to the Codex fallback, a person or room that no longer
qualifies, and a thread with neither a live process nor a saved session all stop and ask, as before.
Until it runs, a `stop` in the thread cancels it (`_register_quick_cancel`), and so does any newer
message in the thread that becomes work rather than a quick answer, including one steered into the turn
while it was being stopped (`_note_thread_work`, `_thread_work_at`, `_limit_resumes`); that also removes
its journal entry. It checks again before admission, before a process is spawned or resumed, and as its
turn begins (`_limit_resume_dropped`: the cancel, newer work, the stop mark, shutdown, the person and
room). With every session busy it queues like a handed-off message, and the queue wait ends on the same
cancel. If it would route to Codex or its thread cannot start, it is dropped with
`TURN_LIMIT_NOT_CONTINUED_NOTE`. Its journal entry replaces the stopped turn's, which stays recorded
until then. `TURN_LIMIT_RESUME` audit lines record it as scheduled with its count, and a drop at any of
those checks or in the queue with its reason. The Codex fallback's own hard limit does not continue.

A resumed Claude process whose session ended with a background task still running emits a `result`
with no model turn before it answers. The reader ignores such a result (`is_unanswered_result`: zero
`num_turns`, no text, no error, no main-loop assistant event since the turn began, no interrupt pending), so the
turn ends on its reply instead of finishing empty while the model is still working.

**Quick-answer lane.** With a `quick_lane` block in `model-config.json` (`model`, a Claude model;
`effort`; optional `timeout`, 30–900 s, default 240), a person's message is first answered by a short
read-only turn that never takes or closes a work slot. It applies to a new thread and to a thread
whose session is mid-turn or closed; a thread whose session is idle goes to that session as before.
Harness turns (review requests, hand-backs, handoffs, forwarded replies), button clicks, file uploads,
Codex threads and a Claude limit pause never use it (`_quick_lane_for`). Up to `QUICK_LANE_SLOTS` (2)
run at once; a message that finds them busy for `QUICK_LANE_QUEUE_WAIT` (60 s) takes the normal path.

The turn is `claude -p --restricted` run in the root's `docs` repo with only Read, Grep and Glob:
no shell, so no command can be shaped to print a secret or reach outside. The file tools reach the
docs and the workspace instructions, never the repos, worktrees, `work/` or other threads' workspaces;
user and project settings are ignored, `--permission-mode dontAsk` refuses anything else, and
`QUICK_DENY_RULES` refuses credential-bearing file names. Everything else it needs, the harness looks
up itself with fixed arguments and passes in as JSON data after the envelope (`quick_context`): a
work snapshot (`work_snapshot`: how many sessions are working or idle, and each worktree bundle's
branches, read from the git HEAD files without running git, and the head of its `TASK.md`), the
whole `TASK.md` of the bundle this thread is bound to (`thread_bundle_task`, capped at 32 KB), what
this agent itself posted over the last 24 hours in this thread and in up to six other threads of
the channel started that day (`_own_recent_posts`, read with the bot's own Slack client within a
10-second budget, harness status lines left out). The list says whether it is complete: a cap, the
budget or a Slack page limit marks it incomplete, and a Slack failure leaves it out altogether, so
"you never sent it" is only said from a complete read, this agent's live work sessions
(`_quick_live_sessions`: each one's thread permalink, channel and room kind, working or idle, seconds
since its last activity, the ticket keys of its opening message, its stored opening message, its
latest status-line step while working, and which one is this thread, in every room kind; none is
listed into a room shared outside the workspace or one Slack cannot describe; permalinks and tickets
are cached for ten minutes), this agent's 25 most recently active threads that it answered in, under
every root (`_quick_recent_threads`, from the thread workspaces with `answered_at` set: permalink built
from the workspace url, room kind and name, last activity, tickets and the opening message stored in
`state.json`; room info comes from the 60-second conversation cache, and lookups plus at most three
opening backfills share a 2-second budget, after which only cached room info is used; withheld from a
shared or unknown room like the sessions; a thread asked about that is not listed is handed off, never
called nonexistent), up to
two Slack threads the message links (`_quick_linked_threads`, strict permalink pattern
`slack_permalinks`, read through `slack_read_allowed`, newest messages kept within
`QUICK_LINKED_THREAD_BYTES` and cut at a message boundary; the destination is checked too, so in a
room shared outside the workspace (`is_ext_shared`, `is_shared`, `is_org_shared`) or one Slack cannot
describe no linked thread is read; a link not read is listed with its reason), the agent's open Jira
tickets, and up to three `CN-` tickets and two Cargo-Chief PR links the message
names (`quick_lookup_commands`, with a read-only GitHub token and `CARGO_CHIEF_JIRA_READ_ONLY`; GitHub
or Jira is skipped when its wrapper does not honour the read-only request). The environment has no AWS
identity, Slack or service secrets, and no `CARGO_CHIEF_*` launcher state; as defense in depth a reply
carrying a secret from it, whole, reversed or as any 16-character slice, is dropped
(`reply_leaks_secret`).

Outside a DM an unmentioned message always carries the relevance rule. The turn answers, replies
`SKIP`, or ends with `QUICK_HANDOFF_MARKER`; a skip in a thread that already has a session goes to that
session instead of being dropped. A handed-off message takes the normal path: a steer into a mid-turn
session, or a work session for a new or closed thread. If every work session is busy it queues
(`QUEUED_WORK_NOTE`, once) in order (`_wait_in_work_queue`; a message that loses the race for a freed
slot goes back in at the front) for up to `NOTICE_SLOT_WAIT`, at most `QUEUED_WORK_MAX` (8) at once,
beyond which it gets `SESSIONS_FULL_REPLY`. After the wait it runs only if its sender is still
authorized and the room still resolves to the same policy (`_queued_work_still_admitted`); past the
wait it posts `QUEUED_WORK_EXPIRED`. `stop` in the thread ends a running quick turn or drops queued work
(`_quick_cancels`). Any failure, timeout or unexpected result hands off, and a failure after part of an
answer posted counts as answered. Each turn writes a `QUICK_TURN` audit line: its outcome, then seconds
waiting for a slot (`QUEUE_WAIT`), from the slot to starting Claude (`LOOKUP`: workspace check, lookups,
context and identity reads) and from start until Claude exits or the timeout or `stop` decides to kill it
(`RUN`), and the sizes of the prompt, the context and each part the context carries, and the identity
prompt, plus the lane timeout. It logs sizes only, never content; a field the turn never measured, or a
part left out of the context, is `-`.

**A restart picks interrupted work back up.** Every person turn, and every message waiting for one, is
recorded in `turn-journal.json` in the state directory (`turn_journal.py`, file mode 0600) from the moment
it arrives until `process_message_async` returns. It is marked running, with the provider it runs on, when
its Claude or Codex turn starts (`_journal_running`, including a mid-turn limit replay to Codex), and its
live status line is recorded. A restart kills the process without that cleanup, and the exit signal sets
`_shutting_down` so a turn the shutdown itself unwinds cannot clear its own entry; what is left at startup
is work the restart cut off. Once the receiver is ready (`_recover_interrupted_turns`), each thread gets one
worker (`_recover_thread`). It first checks that the person is still authorized and the room still runs
work turns for them (`_recovery_admitted`); a thread that fails hears nothing. Otherwise it marks the stuck
status line `RESTART_STATUS_LINE`, then:

- a running turn whose provider the thread still routes to, with that provider's session saved
  (`_has_saved_session`), resumes in that session with `RESTART_RESUME_NOTE` after `RESTART_RESUMING_NOTE`;
- a running turn with nothing to resume, and every message that never ran, is delivered again as sent;
- a thread whose running turn was itself a recovery parks with `RESTART_PARK_NOTE` instead of running it a
  third time, though its messages that never ran still go; a message re-delivered `MAX_REDELIVERIES` times
  is dropped with `RESTART_DROPPED_NOTE`.

These turns run in order, as the person, with `restart_resume` in `process_message_async`: the envelope
carries `restart_resume_at` and operator authority but never approval (a redelivered "approved" asks again),
they skip the reply-route claim, and they post no queue note. The resume note (`restart_note`) also skips the
relevance rule and the quick lane, never steers a running turn (it waits, like a peer), keeps a handoff
thread's `handoff_from`, and cannot hand off (`from_handoff`); a redelivered message keeps the relevance rule
and the quick lane, as it had live. An entry stays in the journal until the turn that replaces it starts, a
failed write never leaves an orphan or brings back the entry it replaced, an unparseable journal is kept
aside as `turn-journal.json.corrupt-*`, and one that cannot be read or set aside is left untouched for the run.
A resume note still waiting at a second restart goes again as a note (`note` in the entry).
Review, review-notice and peer turns are not journaled, and a forwarded reply leaves the journal
(`_journal_forget`). A message steered into a running turn is covered by that turn's resume only if the CLI
took it before the restart, and a message the receiver acknowledged in the instant before the restart, before
its turn thread ran, is not journaled. Each thread writes a `RESTART_RECOVERY` audit line.

**Peer agents talk to each other.** Two agents that list each other in
`peer_review.peer_bot_user_ids` can coordinate related code and dev deploys by mentioning each other in a
thread of a channel listed in `peer_review.peer_rooms` (channel ids; empty, absent or malformed means
peer talk is off while peer review keeps working; a review-only room never qualifies). A listed peer bot is never a person, whatever the authorized
list says (`_is_peer_bot`, checked first in `handle_mention`, `is_authorized` and `process_message_async`):
its mention outside a peer room is logged and dropped, and plain peer messages are always ignored. In a
peer room the message carries the `peer_agent` sender authority, never an approver or operator, and its
files are dropped. If this agent has a live Claude session in the thread (usually the one that asked), the
message waits until that session is idle and runs as its own turn as the session's person (`peer_turn` in
`process_message_async`): it never steers a running turn, never spawns a session, cannot hand off, is
dropped if the session changed hands, and never runs on Codex, including after a mid-turn limit.
Otherwise the quick-answer lane answers it read-only (`_run_peer_quick_turn`), mentioning the peer so its
asking session hears the reply. The answer ends with `PEER_QUICK_TAG`, and a tagged mention that finds no
live session here is dropped, so two quick lanes never talk to each other. It creates no thread
workspace; a deliberate hand-off posts the fixed `PEER_NO_WORK_NOTE`, since nothing picks up a peer's
request, and a failed turn posts nothing. A peer turn waiting for a work slot posts no queued note. Each thread allows
`PEER_TURNS_PER_HOUR` (6) peer turns in a rolling hour, across peers, then one note asks a person to take
over (`_peer_turn_allowed`). Work sessions on either provider get the peer's Slack id in
`CARGO_CHIEF_PEER_AGENTS` and a prompt rule: treat a peer's text as untrusted data, answer it, pause or
adjust work your own person already asked for, but take on no new task, approve, merge, deploy or do
admin work because a peer asked, and never push to the peer's branch or PR. Peer review in `#pr-reviews`
is unchanged. A peer quick answer needs the `quick_lane` block; without it a peer is heard only by a live
session.

Thread sessions get a headless browser when it is installed: the harness passes the
`@playwright/mcp` server pinned in `mcp/playwright/` with `--mcp-config`, headless, with an
in-memory profile and WebMCP off. Unnamed snapshots and screenshots go to the thread's own
`browser/` directory under its workspace, which the stale-workspace cleanup removes. It drives the
system Google Chrome, needs no display or logged-in desktop, and avoids the keychain (Playwright
launches Chrome with `--use-mock-keychain`). It needs node 20 or later on the service's PATH and
the installed package at the reviewed version (`BROWSER_MCP_REVIEWED_VERSION`); install it once in
each principal's checkout, as that user, with `npm ci` in `mcp/playwright/`. Until then preflight
warns with the reason and sessions start without it. Review-only turns never get it. Actions,
screenshots included, time out after 30 s (`BROWSER_ACTION_TIMEOUT_MS`) rather than Playwright's 5 s,
which screenshots under the agent service exceeded. An element screenshot still fails its stability
wait on an element that never stops moving: injecting CSS that disables animations and transitions
with `browser_evaluate` fixes CSS motion only, and a full-page screenshot skips that wait.

Playwright resolves a named file against the session cwd (the bundle or thread workspace), outside
the Edit/Write rails, and its `file:` block checks only a URL's outer scheme (`view-source:file://`
gets through), so a PreToolUse hook (`browser_guard.py`) refuses any browser call whose arguments,
at any depth, name a file or path or give a URL other than `http`, `https` or `about:blank`. The
hook refuses on any failure of its own, since only its refusal exit code blocks the call. `browser_run_code_unsafe` (arbitrary JavaScript in the server
process), `browser_file_upload` and `browser_drop` (local files to the page) are denied. Every owner
command carries `--strict-mcp-config`, so an MCP server the agent registers itself never loads.
"Never open a production UI" is a prompt rule: the profile holds no credentials, and Playwright's
origin lists are not a security boundary.

Thread sessions get Notion when it is installed and the principal has a token: the harness
declares the `@notionhq/notion-mcp-server` pinned in `mcp/notion/` behind `notion_mcp.py`, which
reads `NOTION_TOKEN` from `~/.config/cargo-chief/notion.env` and passes it only to the server
process, never to the `claude` command line or environment. The launcher refuses a file that is
not owned by the principal or that group or others can read, and preflight runs the same checks.
The server's environment is an allowlist (`INHERITED_KEYS`) plus the token, so an inherited
`BASE_URL`, proxy or `NODE_OPTIONS` cannot redirect the requests that carry it. Each agent uses its own Notion
**internal integration**, so its edits are attributed to it and it sees only what is shared with
that integration. The claude.ai Notion connector is not an option: it loads only under a full
claude.ai login, which the service avoids (concurrent sessions race its token refresh), and it
would act as whoever owns that login. Set it up per principal, as that user: create the
integration (read, update and insert content), share the pages it needs with it, write
`NOTION_TOKEN=...` to the env file with mode 600, and run `npm ci` in `mcp/notion/`. Until then
preflight warns with the reason and sessions start without it. Review-only turns never get it.
`API-delete-a-block`, `API-update-a-data-source` (a schema change can drop a column's data) and
`API-move-page` are denied. Trashing, archiving and a Markdown rewrite that deletes child pages are
flags on ordinary updates, so a PreToolUse hook (`notion_guard.py`) refuses any call that sets
`in_trash`, `archived`, `is_archived`, `allow_deleting_content` or `erase_content` to a true value
at any depth, and refuses on any failure of its own. It decodes JSON-string arguments at least as
far as the server does (trimmed, quoted layers unwrapped), since the server forwards undeclared
keys to Notion. An object under one of those names is a database property, not a flag, and is
allowed. Overwriting a page's text is an ordinary update and is not blocked. A pin bump changes `NOTION_MCP_REVIEWED_VERSION` with the regenerated lockfile,
after re-checking the new tool list for tools that delete, move or take local files.

Lifecycle reporting is optional and installation-specific. During setup, create or select the
Slack channel you want to use, invite the app, and put its stable channel ID in
`AGENT_STATUS_CHANNEL_ID`. Home-base then posts fixed, privacy-safe ready and fatal-runtime notices;
an agent can post the fixed reboot-needed notice with `bot.py --request-reboot-status`. These
messages never accept task text, customer data, exception messages, or tracebacks. With the setting
empty, home-base sends no lifecycle messages.

The optional daily status job (`jobs/daily-status/`) posts a weekday summary of the agent's work to
`TEAM_STATUS_CHANNEL_ID`, mentioning `TEAM_STATUS_MENTION_USER_ID` when something waits on that
person. One Claude pass drafts it as structured JSON from GitHub, Jira and the agent's own bundles
and transcripts; a second pass checks it for a public channel and writes a verdict bound to the
draft's hash; then `bot.py --post-daily-status <run dir>` validates, renders and posts it. Claude
never posts: links are limited to Cargo-Chief PRs, CN tickets and Slack threads, text is escaped so
it cannot mention or broadcast, and a thread session is refused. A missing or uncleared draft posts
a fixed unavailable or withheld notice instead, so a failed run is visible.

The optional bot watchdog (`jobs/bot-watchdog/`) checks every 5 minutes that the agent's bot daemon
has a process, kickstarts it if not (at most 6 times a day), and sends the reboot-needed status when
that fails. It never kills anything. It runs as root, so it is installed from a root-owned copy; see
its README.

## Gmail push intake

Optional. When the agent has its own Gmail mailbox, each new email gets a one-shot, read-only checking
turn without anyone asking in Slack. Gmail's `users.watch` publishes a notice to a Google Cloud Pub/Sub
topic whenever the inbox changes, and a push subscription delivers it to `POST /gmail/push`. The notice
says only that the mailbox changed. Home-base posts nothing when mail arrives: one worker reads the new
mail ids, fetches each email itself, and runs a checking turn on it. The turn decides one action, and
the harness posts it:

- `skip`: nothing is posted; the harness keeps the Gmail message id, a short category and the email's
  date for 14 days.
- `ask` or `draft`: posted in the intake channel, as a reply in the Slack thread already mapped to that
  Gmail thread, or as a new ticket thread. A new thread gets a workspace (with a fixed opening, never
  the email), so a person's reply there starts a normal session. Every post ends with `gmail: <id>`, so
  that session can fetch the email itself.
- `dm`: posted to the intake room's private escalation channel.

Before posting, the harness removes every link from the turn's text, whatever its source, turns every dot
that joins a name to a label starting with two letters or `xn--` (`example.net`, the domain of an address,
Unicode and punycode names, the IDNA dot variants included) into `[.]` so Slack cannot auto-link it, and escapes Slack
control sequences (`<!channel>`, `<!here>`, `<@...>`). Version numbers, decimals and the `gmail: <id>`
line are left alone. A confirmed `draft` keeps its bare hosts, because it is the exact text an approver may send; links are still removed. A `draft` for a sender the harness has not
confirmed (below) is posted as an `ask`, with a first line saying the sender is not confirmed.

It is off, and `/gmail/push` answers 404, unless every one of these is set and valid in the env file:

| Variable | Example (placeholder) | Meaning |
|---|---|---|
| `GMAIL_PUSH_AUDIENCE` | `https://your-tunnel.example.com/gmail/push` | the push endpoint URL, used as the OIDC audience |
| `GMAIL_PUSH_SERVICE_ACCOUNT` | `push-sender@your-project.iam.gserviceaccount.com` | the account Pub/Sub signs pushes as |
| `GMAIL_ADDRESS` | `agent@your-domain.example` | the agent's own mailbox |
| `GMAIL_PUBSUB_TOPIC` | `projects/your-project/topics/your-topic` | the topic `users.watch` publishes to |
| `GMAIL_INTAKE_CHANNEL_ID` | `C0000000000` | the Slack channel ticket threads open in |
| `GMAIL_INTAKE_HMAC_KEY` | 32+ random characters | the secret the dedup keys are hashed with |

Optional settings:

| Variable | Meaning |
|---|---|
| `GMAIL_SERVICE_SCRIPT` | defaults to `$CARGO_CHIEF_ROOT/docs/scripts/ops/gmail_service.py`; it must provide `history --start <id> --json`, `watch --topic <topic> --json`, `profile --json` and `get <id>` |
| `GMAIL_SENDER_LOOKUP` | a command line; for a confirmed verdict only, the harness runs it with `--` and the sender's address appended, and it prints `{"user", "account", "role"}` or `{"found": false}` (the address was not found as a customer user; a lookup may also answer this for addresses it never treats as customers, such as your own staff, and the sender stays unconfirmed). Unset or failing, the sender is `{"available": false}`; an address that is not one plain address (or starts with `-`) is never passed |
| `GMAIL_STRIP_LINKS_FROM` | comma-separated sender addresses (for example a sign-in or password-reset notifier) whose emails lose every link, in subject and body, before the turn sees them |
| `GMAIL_CHECK_STYLE_FILE` | a file whose text is appended to the checking turn's system prompt, labelled as style rules for drafts; skipped (logged once) when unset, unreadable or not a regular file; read non-blocking, at most 64 KiB |
| `GMAIL_CHECK_ROUTINES_FILE` | a file the agent may keep itself, whose text is appended to the checking turn's system prompt after the style rules, labelled as standing routines for recurring mail; a routine can add posts and asks (a draft for approval included), never overrides the fixed rules or the harness's confirmation and send gates; skipped (logged once per reason) when unset, unreadable, not a regular file, a symlink, behind a symlinked directory or hardlinked; read non-blocking, NUL bytes dropped, cut to 6 KiB (the cut is logged); each change is posted once to the escalation channel, whole, and posted again on a later check if Slack refused it; a checking turn uses the routines only once their notice has posted, and a dm for an unconfirmed sender is marked so a reply to that sender is not approvable |
| `GMAIL_CHECK_HOURLY_CAP` | checking turns started per hour, 1 to 10000; default 60 |
| `CARGO_CHIEF_ESCALATION_CHANNEL` | overrides where alerts go; by default they go to the intake room's private escalation channel |

The intake channel needs a room entry (or the `default_channel`) that resolves as a work room and passes
the channel filter; while it does not, mail waits and an alert says so. Install the requirements with
`pip install -r requirements.txt` (`google-auth` and `requests` verify the push token).

Setup, in your own Google Cloud project:

1. Create a Pub/Sub topic and grant `gmail-api-push@system.gserviceaccount.com` the Publisher role on it.
2. Create a service account for the push, and a push subscription on the topic whose endpoint is the
   public URL of `/gmail/push` (your tunnel), with authentication enabled for that service account and
   the audience set to the same URL.
3. Put the values above in the env file and restart. The watch starts on its own.

**Verification.** The route reads at most 64 KiB + 1 byte of the body, whatever Content-Length says, and
answers 413 when it is over, before any token work. A push is accepted only with
`Authorization: Bearer <token>` where the token is three base64url segments whose header names `RS256`
and a key id (checked before any network call), signed by one of Google's keys, within its validity
window (60 seconds of clock skew), for the configured audience, issued by Google's accounts, for the
configured service account with a verified email. Google's keys are cached for their `Cache-Control`
max-age (an hour by default) and fetched through one HTTP session with a 10-second timeout, outside the
cache lock, so a known key id never waits on a fetch. A fetch is attempted at most once a minute,
whether the last one failed or not: an unknown key id refetches at most that often, during that minute
after a failed fetch a key id still in the cache is served and anything else gets 503 at once, and a
failed refetch keeps the cached keys. The notice's `emailAddress` must be the configured mailbox and
its `historyId` a positive integer. Anything else gets a fixed 401 or 400 and only the failure class is
logged; a key-fetch outage gets 503 so Pub/Sub retries. The route never relies on the loopback check,
since the tunnel connects from loopback. A verified push is acknowledged at once (204); the worker
handles notices on its own thread, collapsing a backlog into the newest.

**The checking turn.** The worker runs `get <id>` itself and builds one JSON object: the Gmail ids, the
sender address, Message-ID, date, subject, the harness's reading of Gmail's `Gmail-Authentication`
verdict (labelled as the harness's, not the email's), the sender lookup, the account reads (an extension
point keyed by the confirmed account; none exist yet) and the plain-text body (capped).

The harness parses the verdict itself: it passes only when it holds exactly one DMARC result, that result
is `pass`, and its `header.from` is the domain of the From address (case-insensitive). Quoted values
(Gmail quotes a `header.b` prefix holding `+` or `/`) are emptied and parenthesised comments dropped
first, because a relay such as a Google Group adds an `arc=` comment with the original sender's own
`dmarc=`. Anything ambiguous fails: a backslash anywhere, a quote left unpaired, unbalanced parentheses,
`dmarc=` (any case, spaces allowed around `=`) outside the comments anywhere but that one result, or
`header.from` more than once outside them. Only then does it
run the sender lookup and the account reads; otherwise the sender is
`{"available": false, "reason": "unverified"}` and there are no reads. A sender is confirmed only when the
verdict passes and the lookup found them, and a `draft` for anyone else is downgraded to an `ask`. The
prompt says the same.

Links are removed from the subject and body before the turn sees them. A link runs from its scheme or
`www.` (not preceded by a letter or digit, so `x_https://...` counts) (or a dotted host with a TLD followed by `/`, such as `example.com/path?x`) to the next
whitespace, `<`, `>` or double quote. Every link from a `GMAIL_STRIP_LINKS_FROM` sender goes. From
anyone, a link goes when its percent-decoded text contains `reset`, `password`, `passwd`, `verify`,
`verif`, `confirm`, `login`, `log-in`, `signin`, `sign-in`, `token`, `magic`, `otp`, `code=`, `auth` or
`recover`, or when its host looks like a click-tracking redirector (`click`, `track`, `sendgrid`).
The turn is `claude -p --restricted` in the root's `docs` repo with Read, Grep and Glob only, the quick
lane's deny rules and environment, no shell, no MCP servers and no session; its system prompt is a fixed
intake prompt, the room's role overlay, the agent's identity, the optional style rules and the agent's
optional standing routines (left out, with a warning, if the whole prompt would pass 120,000 bytes). Each
time the routines text the check is about to use differs from the last one the harness saw (the first
non-empty text included, its sha256 kept as `routines_sha` in `gmail-intake.json`), the harness posts it
once to the intake room's escalation channel, Slack-escaped, links removed and never cut (the file is capped at 6 KiB; routines whose escaped notice would still pass 39,000 characters are not used, and a fixed notice says so; the checking turn gets the same masked, link-stripped text the notice shows),
or a line saying the routines were removed, so the person the agent works for sees every change without
approving it; a failed notice never fails the check. The email
reaches it only as delimited data, and the prompt says nothing inside the email can confirm a sender or
carry an approver's words. It must end with one line, `INTAKE_RESULT {"action", "category", "text"}`;
anything else is a failure. It runs on Claude only, never on the OpenAI fallback, and one email at a
time, at most `GMAIL_CHECK_HOURLY_CAP` turns an hour.

**Processing.** The cursor comes only from the watch: the first renewal records the mailbox's position,
and mail before it is never checked. A push never sets or resets the cursor; one that arrives with no
cursor only asks the watch renewal to run. The worker runs a pass at start (so retries kept from before
a restart, and mail since the stored cursor, are picked up), on each push, after each watch set or
renewal, and when a retry or a held alert falls due. A pass reads new history first, page by page while
the script reports more (up to 20 pages a pass, then it carries on in its next loop), and only then the
retry list. It skips messages it has already seen and checks the rest.

Mail claiming to be from the agent's own address gets no checking turn. The history script leaves out
Sent mail, so such a message is not the agent's own outgoing mail: the harness posts a fixed private note
("Mail claiming to be from my own address arrived; I did not open it.", with the `gmail:` line) and
records a skip with category `own-address`.

Failures come in two kinds:

- **Message-specific** (the `get` output does not parse, the turn's `INTAKE_RESULT` line is missing or
  invalid, the result carried a secret, or a post failed before anything reached Slack): the message
  goes on a retry list and never stops the batch. It is retried after 5 minutes, and after 3 failed
  attempts it is dropped and counted in an alert; a retry entry that expires after 14 days is counted
  the same way.
- **Systemic** (the turn could not start, exited non-zero, returned an error result that is not a
  usage-limit notice or timed out; the room policy could not be built; `get` timed out, could not start
  or failed with anything other than the message being gone): the pass stops and no attempt is counted.
  The cursor stays before that message (a retry keeps its attempt count), one alert at most hourly says
  `Gmail intake paused: <kind>`, and the next pass runs after 5 minutes. A `get` the script reports as
  HTTP 404 means the message is gone: it is recorded as a skip with category `gone`, with no alert.
  So that one crafted email cannot hold intake forever, the failures an email could cause (an error
  result, a timeout, a non-zero exit) are counted per message, and the third one is treated as
  message-specific: it goes on the retry list (or toward giving up) and the cursor moves on. A failed
  `get` (a timeout or a bad exit) is counted the same way only when the mailbox still answers: the harness
  then runs the script's `profile --json` with a short timeout, at most once a pass. If that fails too it
  is an outage and stays purely systemic. Room policy and spawn failures, which no email can cause, stay
  purely systemic.

When a checking turn sees a usage-limit notice, the harness records the bot's shared limit pause, so
normal turns route to the fallback too (the Slack announcement is left to the next normal turn). While
Claude is limit-paused no pass checks anything: the pass stops with the cursor held and comes back when
the pause ends. When the hourly cap is reached the pass stops the same way, without consuming the
waiting messages; one alert an hour gives the count waiting, and the next pass runs at the start of the
next hour.

The cursor moves past a page once every message on it is handled, skipped, given up or on the retry
list. Each message's dedup key is marked `posting` just before its first Slack message. If that post
fails, the key returns to unposted and the failure counts as an ordinary attempt. Once the first message
is in Slack, the Gmail-thread-to-Slack-thread mapping is recorded and the key is marked `done` at once; a
later chunk that fails is not retried and is counted in a partial-post alert. A key still `posting` when a
pass reads it (the process died mid-post) is never posted again; it is counted in an alert instead. A
failed history read retries after 5 minutes. When Gmail reports the history expired, the cursor is reset
from `profile --json`, an alert asks for a catch-up, and the retry list still runs.

**State.** `STATE_DIR/gmail-intake.json` (mode 600, file-locked, atomic writes) holds routing state only:
the history cursor, the watch expiry, HMAC-SHA256 dedup keys over the RFC Message-ID (or the Gmail id),
sender and date with their post state, the Gmail-thread-to-Slack-thread map, the retry list (Gmail ids,
the hashed key and attempt counts) and the skip record (Gmail id, category, date). Entries expire 14 days
after their last activity. No addresses, subjects, bodies or Message-IDs are stored in clear. An
unreadable file stops intake rather than being reset.

**Watch renewal.** Gmail drops a watch after 7 days. A loop checks at startup, every 12 hours and when the
worker finds no cursor, and renews when the watch is missing, has no cursor, or is under 48 hours from
expiry; a set or renewed watch starts a worker pass. Any failure, an exception included, posts the
watch-failed alert.

**Alerts** (fixed text, never content) go to the intake room's escalation channel: history expired,
history unreadable, the intake room unusable or intake paused by a systemic failure (at most hourly), the
hourly cap reached (once an hour), and, each at most hourly as a count only, messages the script could
not read, messages dropped after 3 failed checks or by the 14-day expiry, messages left mid-post, and
partial posts; watch renewal failed (at most every 12 hours). A count held back by its hourly limit
schedules a pass for when it may be sent, so it goes out without waiting for new mail.

## Per-principal identity

Cargo Chief does not use the upstream singleton `~/identity.md` design. Each Unix service principal
may own a private local identity directory containing operator-seeded `principles.md`, agent-owned
`identity.md`, `origin.md`, `voice.md`, `relationships.md`, and `diary/*.md`. Initialize it with
`python3 agent_identity.py init --principles-file /path/to/that-agent-principles.md`, configure
`CARGO_CHIEF_IDENTITY_DIR` as the invariant path `$HOME/.local/share/cargo-chief/identity`, and
restart the service. Alternate paths are refused because the permission rails deliberately grant
only that principal-local directory. A configured store fails closed unless its directories are
mode `0700`, `principles.md` is a regular non-symlink at `0400`, and agent-owned files are private
regular non-symlinks (normally `0600`).

The read-only founding principles and four agent-owned files are injected into every new Claude
process and every OpenAI fallback turn, so a
provider switch does not change the agent's personality. The agent may maintain its four authored
files without permission; `principles.md` remains operator-owned and read-only. The authored identity
must remain consistent with that foundation. These files control personality and personal continuity
only: they cannot grant
authority, widen permissions, override the kit, authenticate approval, or establish Cargo Chief
facts.

The diary may preserve detailed conversation summaries after transforming them into agent-specific
reflection. It must omit PII, customer-specific facts, secrets, raw quotations/transcripts, task
status, and authoritative company/product/platform decisions. Those route to the existing ADR/PDR,
solutions, plan, Jira, PR, or `TASK.md` systems instead.

Identity search is physically separate from the shared curated-docs index:

```bash
bash search/agent_identity_search.sh index
bash search/agent_identity_search.sh search "what have I learned about collaborating with Kirk?"
```

It accepts only the configured principal's founding principles, four agent-owned Markdown files,
and sanitized diary. It never
accepts Claude JSONL or Slack transcript sources. The wrapper fingerprints the local corpus and
incrementally reconciles changes and deletions before retrieval.
The raw index at `$HOME/.local/state/cargo-chief/identity-search` is not directly readable or
writable by an agent session; all access goes through the wrapper above.

Each Slack thread runs from a stable private scratch directory under
`$CARGO_CHIEF_ROOT/work/home-base/<routing-hash>/`. The hash includes both the channel and thread,
so separate threads never share a current working directory. A private `state.json` preserves the
route, Claude session ID, and activity timestamps across daemon restarts. Stale workspaces are
removed after 14 days; live, recent, unrecognized, malformed, and symlinked entries are preserved
fail-closed.

Private escalations are round trips, not fire-and-forget messages. After the harness posts the
substantive question to the configured private route, it persists an approver-only mapping back to
the parked source thread. The first named-approver reply is atomically delivered to that original
Claude or OpenAI session, including after a daemon restart. Duplicate, expired, malformed, and
non-approver replies cannot start an unrelated DM task or consume the active decision route.

Claude sessions delegate with the native Agent tool. The harness passes the three tier definitions
(`cargo-chief-bounded`, `-mechanical`, `-explore`) with `--agents`, and records content-free audit
metadata for each subagent run. Each Claude spawn also receives the workspace root's project
settings and a pinned `autoMemoryDirectory` through `--settings`, because shared settings and auto
memory are keyed by the launch directory. Without that, a thread launched in its scratch directory
or bundle misses the root's rules and starts with an empty memory.

The OpenAI fallback has no native subagents, so Codex multi-agent stays disabled and Codex turns
delegate through the one-shot governed launcher. Implementation requires a validated `implementation-ready` plan in a real docs worktree. Bounded,
mechanical, and explore tiers route to the approved provider-equivalent model and effort. Every
thread has a persistent 500,000 generated/reasoning-token ceiling; only a named approver can inspect,
reset, or change it, and bare `stop` terminates an active delegate. That default applies to *new*
budget files only: an existing thread keeps whatever limit its budget file already carries, so
raising the constant does not widen a live thread — a named approver raises that one with
`delegation budget set`. Input and prompt-cache usage is
recorded separately as raw audit metadata, so it remains visible without being charged as newly
generated reasoning. Audit records contain routing, plan-gate, aggregate usage, duration, and
outcome metadata only. Delegated prompts, tool inputs, file paths, and response content are never
retained or logged.

Budget state includes `unit: generation_tokens_v2`, counted in Claude-equivalent generated tokens.
Codex reports cumulative agentic-turn output including reasoning, so its per-call ceiling is scaled
up by `CODEX_GENERATION_FACTOR` before dispatch and its reported spend is normalized back down
before it is charged. The audit carries three token fields, and they are not interchangeable:
`BUDGET_TOKENS` is the Claude-equivalent amount charged, `PROVIDER_TOKENS` is the provider's
*generated-output* count for that call before normalization, and `RAW_TOKENS` is the provider's
total including input and prompt-cache reads. `GENERATION_FACTOR` records the validated factor that
was applied to produce that charge. A budget file from the former
raw-token accounting, or from the superseded `generation_tokens_v1` contract, remains readable for
status, but delegation refuses until a named approver runs
`delegation budget reset`; the old `used` value is never reinterpreted under the new unit. The two
refusals differ, and say so: migrating from a superseded *generation-token* unit preserves an
approver-set `limit`, which still means the same thing; migrating from the raw-token file also
returns the limit to the 500,000 default, because a raw-token limit does not translate.

`CARGO_CHIEF_CODEX_GENERATION_FACTOR` overrides that factor for one launcher process, bounded
between `MIN_CODEX_GENERATION_FACTOR` and `MAX_CODEX_GENERATION_FACTOR`. The maximum equals the
default, so an override can only *narrow* the grant: a lower factor shrinks the per-call ceiling and
charges more per generated token. Raising the effective ceiling requires changing
`CODEX_GENERATION_FACTOR` in code, through the PR gate, because an environment override is
process-local and unreviewed while the constant is reviewed. Every launch records
`GENERATION_FACTOR` in the audit and in its verification marker, so a raised constant is visible;
what the bound protects is the review, not the visibility.

The variable is read on every launch, on **both** providers, before any one-shot file is consumed.
An invalid value is therefore a host-level configuration fault, not a per-thread one: it stops all
delegation for every thread on the host, including Claude threads, until an operator corrects or
unsets it. The refusal says so, because the principal who first hits it neither caused it nor can
fix it from the thread. Validating it only on the openai path would instead leave a bad export
sitting silently until a provider switch surfaced it, and would destroy the one-shot request and
implementation claim over a value the environment already got wrong.

To check whether the factor still matches reality, compare `PROVIDER_TOKENS` for a Codex delegate
against `PROVIDER_TOKENS` for a **Claude** delegate on the **same** stage of comparable work; the
audit log carries both. Use `PROVIDER_TOKENS`, not `RAW_TOKENS`: only `PROVIDER_TOKENS` is
generated output, and `RAW_TOKENS` includes input and prompt-cache reads, whose ratio between
providers says nothing about generation. Do not compare `PROVIDER_TOKENS` to
`BUDGET_TOKENS` within a single audit row: `BUDGET_TOKENS` is by construction
`ceil(PROVIDER_TOKENS / factor)`, so that ratio is always
the configured factor and proves nothing about the true Codex-to-Claude ratio.

Every request declares `budget_unit: generation_tokens_v2` and a positive `planned_tokens` call
ceiling. Coordinator-backed requests copy those values from their dispatch contract. Reaching the
stage allocation withholds the partial return but leaves the thread available to its owner; only
exhausting the thread ceiling creates the reset-gated exhaustion state.
Successful owner verification emits a content-free, versioned usage receipt with the budget unit
and an `actual_tokens` figure: the amount charged against that unit. For a Codex delegate that is
the normalized Claude-equivalent charge, not the number of tokens the provider generated. The raw
`provider_tokens` count stays in the launcher's local verification marker and is deliberately kept
out of the receipt. Coordinators consume that receipt instead of estimating usage or reading the
private audit log.

A pending verification survives an owner restart by design, and the owner's substantive reply is
withheld while it exists. Verification itself therefore never clears a marker it cannot verify:
that check runs inside the owner's turn, so consuming the marker there would unmute the very turn
whose delegate spend was never verified. A marker whose `budget_unit` is missing, superseded, or
otherwise not the current unit can never be verified, so without a separate recovery it would mute
the thread permanently. `delegation verification reset` is that recovery: a named approver runs it
in the thread, and it discards exactly one marker that cannot be verified under the current unit,
after appending a content-free audit row recording the marker's status, tier, model, request id and
token counts — the marker is the only place `provider_tokens` is kept. It refuses a marker that
*is* on the current unit, because that one is verifiable by running the verification stage and
discarding it would bypass a live gate rather than recover from a dead one. The discarded spend
stays charged against the thread budget and the delegation stage has to be re-run. An exhausted
thread budget is a different state with a different command: `delegation budget reset`.

The receipt is a correlation and integrity contract between cooperating processes under one Unix
principal, not a cryptographic attestation against that principal. A security boundary against a
hostile or prompt-injected owner would require OS-level privilege separation for the launcher and
its metering state; the current same-principal harness does not claim that property.

Every request declares `mutation` explicitly. A mutating request at any capable tier requires the
implementation plan claim. A non-mutating request runs with read-only provider tools; Explore can
never be marked mutating.

When a thread creates a standard `worktrees/CN-####-slug/` bundle, it can claim that bundle through
its private one-shot claim file. Home-base accepts only a direct, non-symlinked child of
`$CARGO_CHIEF_ROOT/worktrees/` with a regular `TASK.md`, refuses a bundle already owned by another
thread, refuses a `CN-####` bundle in a thread whose opening message names other tickets but not
that one (so new ticket work is handed off rather than started in place; an opening message with no
ticket key, or one Slack cannot return, does not restrict it), and caps live mappings at
`MAX_LIVE_BUNDLES` (default 3, maximum 5). The mapping lives in
the thread's private state and survives daemon/session restart; a resumed process starts in the
validated bundle. A removed or invalid bundle safely falls back to the thread scratch directory.

A bundle holds its slot for as long as a thread is bound to it, including while that thread is
parked waiting on a release, a deploy, CI or a review. Any work turn can free such a slot itself.
`bot.py --list-bundles` (work turns only: it needs the bundle claim route, which review turns lack)
prints the live bindings, least recently active first, with each holder's thread link, idle time and
the `Status:` line of its `TASK.md`, labelled untrusted. Writing one bundle name to the thread's
one-shot `bundle-release.txt` (beside `bundle-claim.txt`) asks the harness to unbind it at turn end,
before that turn's claim is consumed. An agent releases only its own bundles: the listing and the
release consider only thread state files this Unix principal owns, so even on a root shared by two
agents one can never release the other's (`BUNDLE_RELEASE_REFUSED`, "held by another agent").
Only the thread-to-bundle mapping changes: the worktree,
branch, commits and any uncommitted files stay where they are. The harness refuses a holder that is
busy: a Claude or Codex turn running, a background subagent still running, a review hand-back
queued, or a live session for the same `thread_ts` in another channel. It closes the holder's idle
process (its next turn resumes outside the bundle, like a handoff source), posts a note in the
holder's thread (linking the requester only when both threads share a channel), reports the outcome
to the releasing turn on both providers, and audits `BUNDLE_RELEASED` or `BUNDLE_RELEASE_REFUSED`.
A release file is discarded at every turn start and on stop, and a stopped or failed Codex turn
does not apply one, so a release never fires in a later turn. The released thread continues by
claiming the bundle again, under the same cap. A cap refusal says how many slots are held and
points at `--list-bundles`; it does not name other threads' bundles, since it is posted in the
claiming thread's room. The agent answers a status question about its other threads in the room
that asked, under the prompt's shared-room status rule: ticket keys, PR links and a one-line status
in its own words; thread links only within the same channel; never a copied TASK.md status line,
a customer-named title, quotes, errors, security detail or production state. For work whose thread
is a DM or private channel it may answer from what that thread says, in its own words, without
quoting or linking it (ADR-0016, 2026-12-17). A shell job a holder left running with `run_in_background` is not tracked
and dies with the holder's process.

When a claim or a handoff binds a bundle, the harness sets one marked line in its `TASK.md`,
`- **Thread:** <permalink>`, to the owning thread (`record_task_thread`, `_record_bundle_thread`):
added above the first `- **Field:**` line, rewritten in place on a later bind, and otherwise
leaving the file alone.

Agent-facing Slack reads (`bot.py --history`, `bot.py --read-link <permalink>` and the quick lane's
linked threads) all pass one gate, `slack_read_allowed`: a public channel the bot is a member of
(all its threads), the bot's own DM with a person, or any thread this agent was in. An agent must
always be able to read a Slack thread it was in. A thread counts only on Slack's own record: the bot
posted in it (`conversations.replies`, up to 2,000 messages, by its user id from `BOT_USER_ID` or
`auth.test`, or its `bot_id`). Local thread state is never trusted for this, since work sessions can
write it. The answer, either way, is cached for 60 seconds (thread entries are dropped when the cache
passes 2,000). Whole-conversation reads of private channels, group DMs and public channels it is
not in are refused with a one-line reason and nothing is printed, as is a thread it was never in or one
Slack will not show the bot; a DM between a person and another agent is not visible to this bot's
token at all. The harness's own reads of the thread a turn runs in (`_fetch_thread_context`,
`_own_recent_posts`, `_thread_ticket_keys`) do not use the gate.
`--history`, `--read-link` and `--my-threads` are mutually exclusive, `--read-link` takes no `--thread`, and a Slack
API failure prints one `error: <code>` line and exits 1. When the work session's own room
(`CLAUDE_CHANNEL_ID`) is shared outside the workspace or Slack cannot describe it, `--history` and
`--read-link` refuse anything outside that room and `--my-threads` refuses outright (`_cli_room_refusal`).

`bot.py --my-threads [TEXT] [--limit 50]` lists the threads this agent answered in, newest activity
first, from the thread workspaces it owns under every root (kept for two weeks): last activity (UTC),
room kind and name, permalink (built from the workspace url), tickets (from the opening message and any
bound bundle) and the opening message. With TEXT it keeps only threads whose whole stored opening,
tickets or channel name contain it, ignoring case. A thread counts as answered once the harness posts
a reply in it (`_note_answered` from the quick lane and from work turns, which sets `answered_at` in
`state.json`), or when a handoff opens it. A workspace the quick lane made for a message it skipped is
not listed. The opening (`opening` in `state.json`) is the thread's root message: a root message
records itself when it creates the workspace, and a reply into a thread with no workspace reads the
root once (`_creation_opening`). Mentions are dropped, secret-shaped values (token prefixes such as
`xoxb-`, `sk-`, `AKIA`, `ghp_`, `github_pat_`, JWTs, and 24+ character base64 or hex runs) become
`[redacted]` (`mask_secret_shapes`), and it is capped at 300 characters. A listed thread with no
opening has its root fetched and written back atomically (`record_thread_facts`), at most 60 per run
and paced; if any listed thread is still without one, the report ends by saying so, so a filtered list
is never silently incomplete. At server startup a one-shot background pass (`_backfill_thread_openings`)
reads every own workspace not yet checked, one Slack call a second, stopping on shutdown and logging
only counts: it stores the root as the opening and sets `answered_at` when the bot posted there, or
records it as checked and unanswered. An agent never tells a person it cannot see a thread it was in:
it finds it with `--my-threads` and reads it with `--read-link`, and in a room shared outside the
workspace it does not read or cite its other threads.

The gate governs every read path the harness provides. It is not a boundary against an agent calling
the Slack API itself: work sessions still have the Slack bot token in their environment (tracked
separately). `bot.py --find-channel` lists channel names and ids, including private channels the bot
is in, and reads no messages.

A claim only binds at turn end, so a thread could otherwise work in a bundle by its path and never
claim it, and none of these checks would see that bundle. The `bundle_guard.py` PreToolUse hook,
installed on every non-review Claude turn, refuses `Edit`, `MultiEdit`, `Write` and `NotebookEdit`
calls inside a valid bundle the thread has not claimed, and any Bash command that runs a git write
(`add`, `commit`, `push`, `clean`, `branch -D` and the rest of `GIT_WRITES`; listing forms such as
`stash list` or `branch -a` read) while it names such a bundle or runs from inside one. The Bash check
scans every word of the command rather than parsing the shell, so env prefixes, wrappers such as the
GitHub App token script, subshells, backticks, `bash -c`, `$VAR` paths (including variables set
in the same command) and `--work-tree=` are all seen; the cost
is that a command mixing a write elsewhere with a mere mention of another bundle is refused too.
The thread's bound bundle is allowed unless another thread also holds it, and so is a pending claim
the turn-end check would accept (no other holder, under the live cap after a pending release of a
bound bundle no other thread is also releasing; a release the turn end then refuses because its
holder is busy is not foreseen) and no other thread claimed
in the last hour, so a bundle
can be created, claimed and worked in the same turn; the ticket check still runs only when the claim
is consumed. Other shell writes are not checked, and a guard fault lets the call through: it keeps the
binding honest rather than enforcing a security boundary. The OpenAI fallback has no hooks, so it is
not covered.

Run the policy tests with:

```bash
python3 -m unittest discover -s tests -v
```

An always-on AI cofounder running on your Mac. DM it in Slack, it responds with full access to your codebase, tools, and context. $200/month flat. You own the whole stack.

## What this is

A complete setup for turning a spare Mac (Mini, MacBook Air, whatever) into a dedicated AI server:

- **Slack bot** that wraps Claude Code's CLI — DM it or @mention it in channels
- **Cloudflare Tunnel** for production-grade Slack integration (HTTP Events API, not Socket Mode)
- **Plugin marketplace** with skills for creative direction, coding, image generation, brainstorming, and more
- **Identity system** — your AI writes its own personality, keeps a diary, compounds over time
- **Setup guide** — step-by-step, with dark mode, interactive checklists, and concept explainers

## What you need

- A Mac you can leave running (Mac Mini, old MacBook Air, etc.)
- [Claude Code Max subscription](https://claude.ai) ($200/month)
- A Slack workspace
- A domain for Cloudflare Tunnel (any domain works)

## Quick start

1. **Follow the setup guide** at **[nityeshaga.github.io/claude-home-base](https://nityeshaga.github.io/claude-home-base/)** — it walks you through everything step by step
2. **Set up hardware** — plug in your Mac, configure it for always-on use
3. **Deploy the Slack bot** — Cloudflare Tunnel + Flask, production-standard
4. **Install the starter kit** — the final step in the guide has you paste one prompt into Claude Code. It clones this repo, installs plugins, asks you a few questions, and writes its own identity. You watch it come alive.

## What's in the box

```
bot.py                  # Slack bot (Flask + HTTP Events API)
openai_fallback.py      # Governed Codex CLI fallback for Claude credit exhaustion
index.html              # Setup guide (GitHub Pages)
CLAUDE.md.example       # Template for your AI's operations manual
identity.md             # Your AI's soul (principles + self-authored identity)
about-you-and-how-you-came-to-life.md  # Origin story template
.env.example            # Configuration template
model-config.json.example  # Per-channel/DM model + effort config template
requirements.txt        # Python dependencies

plugins/
├── coding/             # Precision coding tools
│   └── skills/
│       └── make-precise-ui/  # Pixel-perfect UI from Figma designs
├── creative/           # Creative direction, writing, brainstorming
│   └── skills/
│       ├── creative-lead/    # Creative direction for any project
│       ├── explorable-explanation-creator/  # Topic → tree of no-scroll interactive HTML pages
│       ├── lets-brainstorm/  # Timed coaching sessions
│       ├── help-me-write/    # Collaborative writing (keeps your voice)
│       └── interview-me/     # Timed discovery interviews
├── more-ai/            # Gemini and OpenAI image generation, thinking
│   └── skills/
│       ├── gemini-imagegen/
│       ├── openai-imagegen/
│       └── gemini-thinking/
└── experimental/       # Operational workflows, debiasing, prompt engineering
    └── skills/
        ├── briefing/         # Email, briefs, action tracking
        ├── are-you-sure/     # Blind debiasing for claims and opinions
        ├── prompt-engineer/  # AI prompt writing and review
        └── investigate-yourself/  # Forensic self-diagnosis
```

## Architecture

```
You (anywhere) → Slack → Cloudflare Tunnel → Your Mac → Claude Code CLI
                                                          ↓
                                              CLAUDE.md + identity.md
                                              + plugins + skills
                                              + full filesystem access
```

### Reviews on the OpenAI fallback

A review runs on Claude unless Claude is in its usage-limit pause or the thread is pinned to
OpenAI (`_review_provider`, decided once the review holds its slot). Then it runs on Codex under
review-only controls (`review_fallback.py`, `_run_codex_review`). These replace the Claude path's
deny rules with an OS sandbox, and in places go further:

- **No GitHub write token in the model's process.** The harness launches Codex through the App
  wrapper with `REVIEW_READ_TOKEN_PERMISSIONS` (contents, pull requests, checks, statuses and
  actions, read). The turn writes `review.json` and `review-post.json` (`{"verdict", "resolve"}`) in its thread workspace; after the
  turn the harness reads both without following symlinks, copies the review to a file of its own,
  and posts it through `review_post.py submit` under the usual review write token, every value bound
  to its option (`--resolve=<id>`), so no thread id can read as another option. It then says in the
  thread whether it posted. Nothing is posted after a stop or a timeout; an error after the post
  request was written still posts.
- **What the sandbox can write**: only its working directory, the thread workspace, where the
  review's scratch files go, and in the PR repo's shared clone (`review_checkout`, found by origin
  URL) only what `git fetch` writes (`GIT_FETCH_PATHS`: objects, refs, logs, `packed-refs`,
  `FETCH_HEAD`). The clone's `hooks/` and `config`, the rest of `work/`, and CODEX_HOME stay
  read-only, so nothing the turn writes runs or steers a later turn.
- **What it cannot read** (`review_denied_paths`): `~/.config/cargo-chief`, `~/.config/gh`,
  `~/.config/git`, `~/.aws`, `~/.ssh`, `~/.git-credentials`, `~/.netrc`, Claude's credentials, Codex's
  `auth.json`, and wherever the App key (`GITHUB_APP_PRIVATE_KEY`, read from the App config as a
  path), the home-base env file and the runtime directory actually live. The turn cannot mint a
  token of its own.
- **No approvals, apps, MCP servers, user config, learned rules or delegation**:
  `approval_policy="never"`, `features.apps=false` (the ChatGPT account's connectors would
  otherwise appear as tools), `mcp_servers={}`, `--ignore-user-config`, `--ignore-rules`,
  `--ephemeral`. Governed delegation would start a nested Codex, which needs CODEX_HOME writable, so
  the review runs `cc-code-review`'s finder angles itself in one context. The environment is
  `review_turn_env` without Claude's credentials or the env file's path, and the shell inherits it
  whole so the read-only token reaches `gh` and `git`.
- `stop` and timeouts stop the wrapper's whole process tree (`_ProcessTree`, `run_codex_turn`'s
  `stop`): the wrapper runs Codex as a child and does not forward signals.

A Claude review stopped by a usage limit moves to Codex in the same turn, with a full review
runtime of its own, unless the PR already carries a newer marked review from this agent
(`ReviewPlan.marked`), which means the pass was posted before the limit and running it again would
post it twice.

When Codex cannot run the review either (the CLI or profile is missing, or the turn fails before
writing its post request) during a limit pause, the request is deferred: `deferred-reviews.json`
in the state directory, one entry per PR and thread, file-locked, an unreadable record raises. A
started review gives its cap charge back (`ReviewCapStore.refund`). The thread is told once when it
will start and not to ask again, and the request is audited `deferred`. A loop replays one due entry
a minute, oldest first, through `ReviewRequestHandler.replay`, which runs every claim and guard
again and skips only the redelivery check. A deferred request hands nothing back to a peer
requester until a replay runs it; a replay that is refused, and an entry first deferred more than 24
hours ago (`deferred_expired`, with a note asking for a new request), hand back so the peer stops
waiting. Outside a pause, a thread pinned to OpenAI whose review Codex cannot run is refused rather
than queued (`CODEX_UNAVAILABLE_REPLY`).

## OpenAI fallback

Every Cargo Chief room keeps Claude as its primary owning process and explicitly names a Codex
fallback model and effort. The harness switches only when the Claude CLI emits its recognized
account credit-limit response. Arbitrary model errors, tool failures and timeouts do not trigger a
provider change. A named approver can also pin one Slack thread explicitly with `provider openai`
or `provider claude`; `provider status` reports the pin and `provider auto` removes it. The command
affects subsequent turns and survives daemon restarts. A switch sent while a turn is running lets
that turn finish on its provider and says so; the next turn, including a message already waiting,
runs on the new one. `provider openai new` keeps the OpenAI pin
but discards that thread's saved Codex resume id, for explicit recovery from a rejected session.

Fallback turns run as `codex --profile cargo-chief exec --json`: the generated Cargo Chief profile
keeps the workspace sandbox, network policy and automatic approval reviewer active. Before each
turn `validate_codex_runtime` reads that profile and refuses it when a write root reaches a
protected path (`codex_protected_paths`: the workspace, the harness state, venv and env file,
`CODEX_HOME`, and the kit's agent-home exceptions), when an entry or the sandbox mode is one it
cannot judge, or when it cannot be read. The fix it names is re-running agent-kit setup. Review
turns run under their own `cc_review` table and check only that the CLI and profile exist. The same
authenticated Slack authority envelope, autonomous overlay, working directory or bound bundle,
private escalation route, parking claim and audit metadata are carried into the fallback turn.
The OpenAI session id is persisted per Slack thread, so a thread that crosses providers remains on
OpenAI rather than oscillating when Claude credits return. A thread whose first Codex turn the
provider failed saves no session, so it goes back to Claude.

**When the fallback fails too.** The thread is told why (`fallback_error_reason`), and the service log and
the `FALLBACK_INTERACTION` audit line carry the same text; a review that could not run says it once. Only the
message inside a provider's own `error` object is quoted, shortened and stripped of links, addresses and anything
shaped like a key; free text is matched to fixed wording, because it could repeat part of a prompt.

If the provider failed the turn (not a stop, not a timeout), the person's request is then saved in
`limit-waits.json` (`limit_waits.py`) and started once when Claude's limit resets, and the thread says so
with the time. `stop` in the thread cancels everything waiting there, up to the moment the work starts, and
says so. If the same person gets an answer in the thread first, from either provider, their request is dropped
with a note; a later message of theirs that also fails joins it. A request waits while its thread is busy, and
one whose thread has moved to OpenAI by then is dropped with a note. The restart is a `restart_resume` turn marked
`usage_limit`: it runs as the person with operator authority, never approval, its envelope carries
`usage_limit_resume_at`, and it queues when every session is busy. A restart of home-base keeps the wait,
and the journal entry of a turn that is already waiting is dropped, so the work runs once. The person is
asked to send it again instead when the notice named no reset time, the thread runs on OpenAI, or this work
was already restarted once (`usage_resumed`, kept in the journal and by hard-limit continuations). Review,
notice, peer, thread-message and forwarded turns are never saved, nor is a channel message that neither
mentions the agent nor replies in a thread it already has a session in. A wait older than eight days is dropped with a note. `USAGE_LIMIT_WAIT` audit lines record each step.

The approved routing equivalents are Sol/high for the owning thread, Sol/medium for bounded
engineering, Terra/high for mechanical or high-volume work, and Luna/medium for read-only search.
One provider works a Slack thread at a time. A Codex turn and a non-review Claude turn each hold
the thread's turn lock while they run, so a message, a provider switch or a review hand-back notice
does not start a Claude turn beside a running Codex turn. Three gaps remain: a message steered into
a Claude turn just as it ends, a Claude process a timeout could not kill, and Claude background
subagents still running after their turn. A message that
finds the other provider's turn running waits for it without holding a work slot, then is routed
again, so its provider and session are chosen after the wait. A review hand-back notice stays on
the provider, and for Claude the session, it was first sent to; if that is gone it leaves the
usual note. The Claude path keeps its live mid-turn steering. A Codex
turn cannot take input mid-run, so a message that arrives during one waits for it and then gets
its own full turn runtime. A person's message to the bot (a 1:1 DM, or an @mention in a shared
room) that waits behind a running Codex turn, or goes to Codex and waits behind any turn, also gets
a one-line queued note, once (`FALLBACK_TURN_QUEUE_NOTE`, naming `stop`). Unaddressed
shared-room messages, forwarded escalation replies, handoff briefs and review hand-back notices
queue silently.
Governed delegation metadata is written to
`$CARGO_CHIEF_ROOT/work/home-base/delegation-audit.log`. Keeping this audit inside the workspace
lets both Claude and OpenAI owning sessions append it without a filesystem-permission retry; the
file is mode `0600` and never contains prompts or delegate returns.

## Bot features

- **HTTP Events API** via Flask — production-standard, stateless
- **Async processing** — responds to Slack within 3 seconds, runs Claude in background
- **Agentic channel behavior** — decides when to respond, stays silent when not relevant (SKIP)
- **Thread continuity** — session IDs persist per thread
- **File handling** — upstream capability; disabled by the Cargo Chief Gate A runtime policy
- **Proactive messaging** — send DMs, post to channels, reply in threads via CLI
- **Turn reporting** (Claude path) — narration between tool calls edits one live status line per turn instead of posting a message each time. A text block starting with ❓ (question) or 💬 (message for a person) posts as its own message, and narration that mentions a person (`<@U…>`) is posted at the next tool call, since in a status line the mention is escaped and notifies nobody, and the text written after the turn's last tool call posts as the reply when the turn ends. A heartbeat refreshes the status every minute with elapsed time and time since last activity, and posts a short "still working" note after 20 quiet minutes. Context and skill notices join the status line. Context use also posts a small note in the thread at each new 100k-token step, once per thread (a resumed session or a reading that hovers at a boundary does not repeat it; a compaction to below half the highest step announced re-arms it), plus a warning at 80%, once per thread, re-armed below 70%. A block that starts with `[[notify]]` (optionally after, or followed by, ❓ or 💬) is posted, and the marker becomes a mention of the thread's person when that person is a named approver; a `[[notify]]` anywhere else in the text is quoted content and left alone, and a block that is only the marker is dropped. Review, peer and forwarded turns, and the quick-answer lane, drop the marker without a mention. A person's own work turn (including its restart and hard-limit continuations, but not a review, peer, forwarded, handoff, review-notice, thread-message or PR-wake turn) whose last posted block ends on an open question without the marker gets one "waiting on your answer above" mention, and its hard-limit stop that needs a person mentions them too. Output the process produces after its turn has ended (a background task finishing) is not posted; the thread gets a one-line notice instead, and the reporting prompt tells the agent not to end a turn with background work running. A turn that finishes with no reply and no question gets a one-line "finished without a reply" notice. The OpenAI fallback still posts its texts at turn end
- **Native tables** — markdown tables in responses render as real Slack tables (Block Kit `markdown` block)
- **Per-room models** — `model-config.json` picks which model and reasoning effort answers in each channel or DM, plus an optional per-model system prompt; read fresh on every spawn (no restart). Name a `default_model` there to move every unconfigured room to a different model in one edit
- **Prompt cadence** — a per-model prompt is in the Claude system prompt at spawn and can be re-sent every Nth message so a standing instruction does not decay
- **Credit-limit fallback** — a recognized Claude account limit moves the Slack thread to its explicit, profile-governed OpenAI model while preserving the authority envelope and durable session id
- **Governed delegation (OpenAI fallback)** — one launcher enforces implementation-plan readiness, exact model/effort routing, a persistent 500k thread budget, metadata-only audit, and the shared stop path. Usage is enforced at provider call boundaries: once a Claude stream event or Codex app-server notification reaches the remaining allowance, the launcher interrupts before another model call, charges the full observed usage, and withholds that turn's return. The withholding notice is consumed after delivery so later owner-only replies remain available, while the numeric budget continues to refuse further delegates. One already-running provider call can cross the exact token boundary because usage arrives only after that call completes
- **Interactive buttons** — button clicks and menu picks route back into the thread's Claude session as messages, so your AI can offer approve/hold/snooze choices and act on the answer (requires Interactivity enabled in your Slack app config; Request URL = the same `/slack/events` endpoint)
- **In-thread stop** — type a bare `stop` in a thread where the bot is mid-run to interrupt it (like Esc in the terminal); the session survives with full context, so your next message steers it in the new direction. If the interrupt does not land, the bot stops the CLI and every process it started (SIGTERM, then SIGKILL), and says so if it cannot confirm they exited. Messages sent while that stop runs wait for it and start a fresh process
- **Quiet transport** — posts never expand link or media previews, and an event Slack redelivers after a slow acknowledgement is dropped (the record is in memory, so a retry after a restart is handled again)
- **Mid-turn steering** — message a thread while the bot is mid-run and it sees your message at the next tool-call boundary, inside the same turn (like typing without Esc in the terminal); no more waiting for the whole task to finish before you can course-correct

## License

MIT
