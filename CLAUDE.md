# Claude Home Base — Cargo Chief fork

An open-source project that lets anyone turn a spare Mac into an always-on AI cofounder. DM it in Slack, it responds with full access to your codebase, tools, and context. $200/month flat.

## What this is

The generalized, open-source version of CC Home Base (Luo Ji's installation). This is what Nityesh's friends and the public use. It includes:
- `bot.py` — generic Slack bot (Flask + HTTP Events API)
- `openai_fallback.py` — governed one-turn Codex runner used only after a recognized Claude credit-limit event
- `CLAUDE.md.example` — template operations manual
- `identity.md` / `about-you-and-how-you-came-to-life.md` — identity templates
- `plugins/` — marketplace of skills (coding, creative, more-ai, chief-of-staff)
- `search/` — hybrid keyword + vector search over local files and conversation history
- `index.html` — setup guide hosted at nityeshaga.github.io/claude-home-base

## Who cares about it

- **Nityesh** — maintainer, open-sourced this project
- **External users** — Nityesh's friends and anyone who finds the repo

## Relationship to upstream

This is Cargo Chief's fork of `nityeshaga/claude-home-base`. Upstream remains the transport
template; this fork adds Cargo Chief's fail-closed authorization, room policy, and governance
preflight. Keep broadly useful transport improvements separable so they can be proposed upstream.

## How to work on it

- Repo is on GitHub: `Cargo-Chief/claude-home-base`
- Shared clone stays clean on `main`; make changes in a worktree under
  `$CARGO_CHIEF_ROOT/worktrees/<slug>/claude-home-base`
- Setup guide: `index.html` (GitHub Pages)
- Plugin versioning: bump version in both `plugin.json` and `marketplace.json`

## Gotchas

- This repo uses `bot.py`, not `luoji_bot.py` (that's the cc-home-base variant)
- The `CLAUDE.md.example` here is a template with placeholders — don't fill them in, they're for end users
- Plugin changes need version bumps or the auto-updater won't pick them up
- `default_channel` (`room_entry`) serves any unlisted C/G channel: `resolve_room_policy` and
  `_resolve_entry` read it, `handle_message` admits plain replies only in a thread the agent
  already has a workspace for (`_known_default_thread`, `known_thread`), and mentions go through
  `handle_mention` as usual. It is never review-only and never a DM
- A `channels` entry with `"review_only": true` is mention-only and runs review turns for any member
  or listed peer bot (`review_requests.py`); it needs a top-level `peer_review` block with a valid
  `self_github_login`. `peer_bot_user_ids` (default empty) and `max_reviews_per_pr` (default 3,
  range 1–10) are optional. See README's safety gate
- A review turn's process is closed when the turn ends, so the reader ends a review only at a
  `result` after its `REVIEW_DONE_MARKER` line with no background subagent running
  (`session_lifecycle.BackgroundAgents`), or at the first `result` after a CLI-written usage-limit
  notice (`LiveSession.limit_hit`; only `<synthetic>` messages count, never quoted model text); every
  other `result` is a pause. See README
- A review on the Codex fallback (`review_fallback.py`, `_run_codex_review`) never holds a GitHub
  write token: it gets a read-only one and a `cc_review` sandbox (credentials unreadable, writes
  only to its workspace and the clone's fetch paths, CODEX_HOME read-only, apps and MCP off, no
  approvals, no delegation), writes `review.json` and `review-post.json`, and the harness posts
  them. A review neither provider can run during a limit pause is deferred (`DeferredReviewStore`,
  cap refunded) and replayed through `ReviewRequestHandler.replay`; a deferred admission hands
  nothing back until a replay runs, is refused, or expires. See README
- A review turn writes to GitHub only through `review_post.py` (verdict, inline comments, resolving
  its own threads); approvals need the requester in `peer_review.github_logins`. The review token
  (`REVIEW_TOKEN_PERMISSIONS`) may be refused a resolve, so an approval can post over a thread the
  agent answered and could not resolve, asking the author to resolve it. See README
- Review passes are counted from the agent's own marked reviews on the PR (`plan_review_pass`), not
  from local state; the 24-hour cap store is only a rate limit. After the last pass a request runs a
  close-out, which reviews only what goes beyond the fixes and can still approve. See README
- A peer's review ending wakes the thread that asked (`ReviewNoticeStore`, `_start_review_notice`),
  but only, in this order, a live Claude session in that channel, a Codex fallback session the harness
  recorded for that channel and the requesting person after the request (`_codex_notice_user`), or
  the same for a Claude session (`_claude_notice_user`). Both lookups share `_notice_record_user`, and
  both record writers share `_put_session_record`. The requester is the request turn's
  `CARGO_CHIEF_CURRENT_USER`, stored as `user` in the notice record; a record without it never
  resumes. It is the process's spawn-time person, set in an environment the agent controls, so it
  guards against misattribution, not a hostile turn: the bound is that a wake runs only as the
  thread's own recorded person with fixed text and `review_notice` authority. Claude records carry `channel`, `user` and `saved_at` like Codex ones, and an old bare-id
  record names no one. Reviews queue (bounded) for their own session slot
  (`_review_slots`) and never evict; work eviction (`_eviction_candidates`) never takes a `waking`
  session (`waking` is a pin count: `_pin_waking` in `_start_review_notice` and
  `_start_thread_message`, `_unpin_waking` once in each runner's `finally`, never in the turn; `_pinned`
  is `> 0`) or one whose background subagent is running or still being acted on
  (`BackgroundAgents.running`), takes a thread with a recent request (`_waiting_threads`) only after
  every other idle one, and never takes one its hand-back could not resume (`_unresumable_waiters`, which reuses `_notice_room` and
  `_claude_notice_user`: change them together; `_notice_room` takes a `default_channel` thread only
  through `_known_default_thread`); with nothing evictable a
  new thread gets `SESSIONS_FULL_REPLY` (`_SessionsFull`) unless the quick-answer lane handed it off
  (it then queues, below), while a notice waits up to `NOTICE_SLOT_WAIT`
  for a slot (`_wait_for_work_slot`, sharing `_eviction_candidates`), re-checks its peer and room
  after that wait and after any wait behind another turn (`notice_admitted`: `_notice_still_admitted`,
  else `idle_config_changed`), and only past the wait leaves `idle_full`. A peer's
  refusal mentions a peer-bot requester (`_to_requester`) and ends the wait like a hand-back
  (`refusal_reason`, `_refused_back`, `refused` in the notice); keep `REFUSAL_REPLIES` complete when a
  refusal reply is added, and ship it to both agents together: a peer whose list lacks the text never
  ends its wait. A notice (or a thread message, below) spawns a Claude process only to resume the session id it validated
  (`resume_claude`, passed as `resume_session`, which alone lifts `existing_only` in
  `_get_or_create_live_session`; there the record must still name that id, channel and person, or it
  raises `_NoLiveSession`). It never uses another person's process. Every
  idle fallback on that path goes through `_post_notice_idle`, which audits and posts. It never
  starts a Codex session (`resume_only` in `_run_openai_fallback`, checked by `_codex_resumes_as` at
  run time, mid-turn limit replay included). Its processes run as `process_user`, the thread's
  person, never as the peer bot. A forwarded reply never re-records that person: Codex uses
  `record_user`, and each Claude turn sets `LiveSession.record_person`. The idle cleanup restores
  only a lost or bare-id record, keeps its `saved_at`, and never overwrites a CLI registration
  (`user` ""). The turn has `review_notice` authority, counts in `turn_senders`,
  and reuses `from_handoff` to refuse a handoff, so `handoff_refusal` edits reach it too. Its
  bypasses in `process_message_async`, `is_review_ended`, and the prompt line naming
  `review_notice_pr` change together. See README
- A thread message (`thread_message.py`, ADR-0014) lets a plain person turn post text in another of
  the agent's threads in the same room and start a turn there as the same person. The coupled pieces:
  - the claim (`thread-message.json`, `ThreadWorkspace.thread_message_claim_file`,
    `CARGO_CHIEF_THREAD_MESSAGE_FILE`), discarded at both turn starts, by `stop`, and by the Codex
    runner on a stopped, failed or withheld turn, beside every handoff discard;
  - `_take_thread_message` at both `_take_handoff` sites (`source_refusal`, fed `chained` from every
    harness turn kind), and `_start_thread_message` beside `_start_handoff`;
  - the target checks (`target_refusal`, `TARGET_REFUSALS`, including `limit_paused`), which reuse
    `_live_session_for` and `_thread_resume_target` (shared with `_codex_notice_user` and
    `_claude_notice_user`; only `_notice_record_user` checks `saved_at`). `_thread_record_names` re-checks
    the record inside the turn lock on the live path and after every wait. The room is `_thread_message_room`: `_notice_room`
    or the same 1:1 DM whose counterpart (`_dm_counterpart`, fail closed) is the source person. Use it
    only on the thread-message path, at start, in `_thread_message_still_admitted` and in the PR
    wait's `_pr_wait_room_ok`; never widen `_notice_room`, which review notices and eviction also read;
  - the `thread_message` bypasses in `process_message_async`, which share the notice wake path through
    `notice = review_notice or thread_message` (`resume_claude`, `existing_only`, `resume_only`,
    `notice_on_codex`, `woken`, the slot wait with `_thread_message_still_admitted`), plus its own
    route-claim, relevance, quick-lane, notify and envelope bypasses, `harness_chained` (feeding
    `from_handoff` and `chained` at both turn-end sites), the no-steer reroute beside `peer_turn`, the
    limit note (`THREAD_MESSAGE_LIMIT`), and `wait_cancellable`, which lets `stop` drop it while it waits;
  - `start_claims`, which runs on a `SKIP` reply too, and `_run_thread_message`, which audits
    `error_<type>` if the turn raises;
  - `_notice_idle_text` and `_post_notice_idle`, which switch on `message_from`; every notice idle exit
    goes through `_post_notice_idle`, so each ends in one audit line;
  - the claim reader shared with the handoff (`thread_handoff.read_claim_json`, `consume_claim`);
  - `_journaled`, which never records it (a restart would resend it as the person's own message);
  - `build_authority_envelope` (`thread_message_from`: operator, never approver) and the prompt text:
    the `thread_message_from_thread` line in `_build_harness_prompt` and
    `cargo_chief_safety.thread_message_prompt`.

  No chains holds against cooperative sessions only: every session shares one Unix user, so one can plant
  another thread's claim (the same limit as `handoff-claim.json` and the bot token, CN-9838). The target
  checks are the bound. Change them together. See README
- A PR wait (`pr_waits.py`, thread-wake plan phase 3) wakes a thread when a PR it registered with
  `--wait-pr` changes. The coupled pieces:
  - the claim (`pr-wait.json`, `ThreadWorkspace.pr_wait_claim_file`, `CARGO_CHIEF_PR_WAIT_FILE`, written
    by `append_claim_request` for `--wait-pr`/`--unwait-pr` under `pr-wait.json.lock`), dropped with a
    thread note by `_drop_pr_wait_claim` at both turn starts, by `stop` and by the Codex runner beside
    every thread-message discard, and taken by `_take_pr_wait` beside
    both `_take_thread_message` calls with the same conditions (`source_refusal`, `chained` from
    `harness_chained or restart_resume`: a new harness turn kind is covered once it joins
    `harness_chained`). `_apply_pr_wait_requests` (from `start_claims`) registers for the turn's own
    channel, thread and person through `register_wait`/`unregister_wait`; nothing reads the environment
    for that. Cooperative sessions only, like the thread-message claim;
  - `--list-pr-waits` (`list_waits_text`), the one read-only path that still names its thread from the
    environment; nothing it returns is acted on;
  - in-flight wakes (`_dispatch` moves kinds to `inflight` before calling wake, `finish_wake` in
    `_run_pr_wake`'s `finally`, `recover` at startup, which also releases an unposted stale note);
  - the room retry: `_start_pr_wake` returns `failed_room`, which `_dispatch` matches by name into
    `_room_failed` (`ROOM_RETRIES`, `ended_room`); rename them together;
  - shutdown: `exit_on_signal` calls `PrEventListener.stop_all`, since listeners run in their own
    process groups;
  - `PrWaitMonitor` (poll, `compare`, stale notes, `_dispatch` with `WAKE_MIN_INTERVAL` and
    `_thread_busy`) and `PrEventListener` (one subscription and `gh event listen` child per PR, each
    through the wrapper), both driven by `_pr_wait_loop`;
  - `_start_pr_wake`, which reuses the thread-message target rules (`thread_message_target_refusal`,
    `_thread_message_room` via `_pr_wait_room_ok`, `_thread_resume_target`, `_live_session_for`) and
    runs the turn as `thread_message={"pr_wake": ...}`. Every `thread_message` bypass in
    `process_message_async` therefore covers it too; the pieces that switch on `pr_wake` are
    `build_authority_envelope(pr_wake=...)` (operator, never approver), `_audit_notice`,
    `_notice_idle_text`, the limit note (`PR_WAKE_LIMIT`) and the `pr_wake` prompt line in
    `_build_harness_prompt`. A new `thread_message` site must not assume `message_from` is set.

  Nothing GitHub wrote reaches a prompt: `snapshot` keeps ids and states, and the listener reads only
  the event type. See README
- Gmail push intake (`gmail_intake.py`; the docs repo's decision records) runs a one-shot checking
  turn per new email; the harness posts nothing on arrival. The coupled pieces:
  - config (`load_config`, every identifier from the env, `GMAIL_CHECK_HOURLY_CAP`; off means `/gmail/push`
    is 404 and no loop runs), the `gmail_push` route (`read_capped` from `request.stream`, 413 before token
    work; never `_is_direct_local_request`) and `verify_push` (`token_shape_ok` before any network call,
    then `_google_verify`: `google.auth.jwt.decode` with `_CERTS` (`_CertCache`: one attempt per
    `CERTS_REFETCH_INTERVAL`, failed or not, the fetch outside the cache lock) and `CLOCK_SKEW_SECONDS`,
    then audience, issuer, service account, verified email, mailbox and historyId);
  - `IntakeStore` (`gmail-intake.json`: cursor, watch expiry, dedup keys with `posting`/`done` state,
    thread map, `retry` list, per-message `systemic` counts, `skips`; 14-day expiry, counted for the worker by `take_expired_retries`;
    raises when unreadable). `advance_cursor` never sets a missing cursor: only `set_watch` (the renewer)
    and `reset_cursor` (after `history_expired`, from `profile --json`) do, never a push;
  - `IntakeWorker`: one message at a time, new history before retries, at most `check_hourly_cap` turns an
    hour; `submit` (also once at `run` start), `submit_later` (`RETRY_DELAY`; also from a held
    `CountedAlert`) and `_next` drive the loop. `_attempt` counts an attempt only for a message-specific
    failure (`MAX_ATTEMPTS` gives up into `GAVE_UP_ALERT`); `CheckUnavailable` (systemic, `_systemic`,
    `PAUSED_ALERT`) and `_PassStop` (`limit_wait`, the hourly cap, `CAP_ALERT`) stop the pass with the
    cursor held and no attempt, except that a message-attributable kind (`_MESSAGE_ATTRIBUTABLE_RE`:
    error result, timeout, exit; or a failed `get` while `_mailbox_answers`, a `profile --json` probe through
    `probe_service` (the bot's `_gmail_probe_service`, `PROBE_TIMEOUT`) run at most once a pass, marks it
    `attributable`) on the same message `MAX_SYSTEMIC_PER_MESSAGE` times (`note_systemic`,
    cleared when `_attempt` finishes) counts as message-specific. `_fresh` refuses a `posting` key (`UNSURE_ALERT`); `_check_and_post` runs
    `get` (`NOT_FOUND_EXIT` is a `gone` skip), `parse_get_output`, `confirmed_verdict` (empties quoted values and drops comments first;
    fails closed on a backslash, an unpaired quote, unbalanced parentheses, a second `dmarc=` or `header.from`), the sender lookup
    (`run_sender_lookup`) and `account_reads` (`ACCOUNT_READS`, empty; take the account only from the
    lookup) only for a confirmed verdict, `build_check_data` with `strip_links`, the check, then `_post`
    with `final_decision` (every link removed, bare hosts defanged by `defang_hosts` except in a confirmed draft, an unconfirmed draft
    becomes an ask) and `post_text`
    (`slack_safe`, the `gmail: <id>` line). `_post` marks `posting`, clears it if the first message fails,
    and the `posted` callback records the thread and marks `done` once the first message is in
    (`PARTIAL_ALERT` after that). Mail claiming the agent's own address goes to `_own_address`
    (`OWN_ADDRESS_TEXT`, no turn). `WatchRenewer` (`tick` catches everything; `nudge` from `on_no_cursor`;
    `on_renewed` submits a pass). Both start in `_start_gmail_intake` from `main`;
  - the checking turn: `INTAKE_CHECK_PROMPT`, `check_input` (delimited data), `load_style_rules`
    (`GMAIL_CHECK_STYLE_FILE`) and `load_routines` (`GMAIL_CHECK_ROUTINES_FILE`), both regular files only,
    non-blocking, read by `_read_capped_text` (problems logged per reason by `_file_problem`), with the
    change notice `notice_routines_change` (`routines_sha` in `IntakeStore`, posted through `_gmail_alert`),
    `cargo_chief_safety.build_intake_check_command` (routines dropped past `MAX_INTAKE_SYSTEM_PROMPT_BYTES`;
    the quick lane's `QUICK_TOOLS`, `QUICK_DENY_RULES`, `--restricted`, `--strict-mcp-config`; never Bash,
    never Codex), `classify_check_output` and `parse_intake_result` (strict `INTAKE_RESULT` last line), and
    the bot's `_gmail_check` (`_limit_paused`, `quick_turn_env`, `_stop_oneshot_process` shared with
    `_run_quick_turn`, `is_claude_limit_notice` into `_enter_limit_pause(..., announce=False)`,
    `reply_leaks_secret`) and `_gmail_limit_wait`;
  - the bot callbacks `_gmail_room_ok`, `_gmail_post_ticket` (calls `posted` right after its first message;
    a new thread gets a workspace with the fixed `ticket_opening` through `_record_handoff_thread`, so
    `_known_default_thread` admits plain replies), `_gmail_post_dm` (the room's escalation channel; calls
    `posted` after its first chunk), `_gmail_lookup_sender` and `_gmail_alert` (the room's escalation
    channel; `CARGO_CHIEF_ESCALATION_CHANNEL` only overrides);
  - `support_room_exception`, which adds `SUPPORT_ROOM_EXCEPTION` to the shared-room rules of
    `_build_harness_prompt` and `quick_harness_prompt` only for the `support` role in the configured intake
    channel, so `build_claude_command`, `build_codex_prompt` and `build_quick_command` take the room's
    `channel_id`. Every other room gets the text unchanged.

  Change them together. See README
- One provider works a thread at a time. A Codex turn and a non-review Claude turn each hold the
  thread's turn lock (`_openai_turn_lock`) while they run. The Claude path takes it with
  `_take_thread_turn` (non-blocking, then a provider re-check) after its work slot and before any
  session is spawned or evicted, or just before `session.turn_lock` when a steer missed its turn
  (`held_thread_lock`, released first in `finally`); the mid-turn limit replays reuse it (the lock
  is not reentrant). A message that finds it held raises `_RerouteAfterTurn`, releases any slot,
  waits in `_wait_for_thread_turn`, and goes round the `while` loop in `process_message_async`, so
  provider and session are chosen after the wait while the route claim, attachments and envelope
  happen once, before the loop. A Codex turn re-checks the provider once it holds the lock. A
  notice stays on the provider it was first routed to (`notice_on_codex`) and, on Claude, on the
  session it woke (`woken`, kept `waking` through the wait); otherwise it leaves the idle note.
  Steering takes no lock; review turns never take it. Not covered: a message steered in as a turn
  ends, a Claude process a timeout could not kill, and Claude background subagents still running
  after their turn ended
- The quick-answer lane (`quick_lane` in config, off when absent) runs a person's message first as a
  one-shot `claude -p --restricted` turn in the root's `docs` repo with Read, Grep and Glob only
  (`build_quick_command`, `quick_turn_env`, `QUICK_DENY_RULES`) from `process_message_async`, after the
  route claim and envelope and before provider and session choice (`_quick_lane_for`,
  `_run_quick_turn`). GitHub, Jira and local work reach it only as harness-built JSON data
  (`quick_lookup_commands`, `work_snapshot`, `quick_context`). Never give it Bash: every command form
  tried leaked (git options ran programs and read any file, gh `--jq` printed tokens). It never takes a
  work slot; a thread with an idle session skips it. Its outcome is `answered`, `skipped`, `stopped` or
  `handoff` (`parse_quick_result`, `QUICK_HANDOFF_MARKER`), and every failure hands off. A handed-off
  message that finds every session busy queues in order instead of getting `SESSIONS_FULL_REPLY`
  (`quick_handed_off`, `_wait_in_work_queue`, `_queued_work_still_admitted`), and `stop` reaches every
  quick turn and queued message in its thread (`_quick_cancels`, `_register_quick_cancel`). Linked Slack
  threads reach it only through `_quick_linked_threads`, and never for a peer turn. A person's turn also
  gets `your_recent_threads` (`_quick_recent_threads`: the 25 most recently active answered threads
  under every root, with their stored opening; room info from the 60-second cache, with room lookups and
  at most three opening backfills under a 2-second budget) so it can find an earlier session it is asked
  about; one it cannot find is handed off, never called nonexistent. See README
- Every agent-facing Slack read (`fetch_channel_history` for `--history`, `read_slack_link` for
  `--read-link`, `_quick_linked_threads`) goes through `slack_read_allowed`: a public channel the bot
  is a member of, its own DM, or (given a `thread_ts`) any thread this agent was in, which only Slack
  decides: the bot posted in it, by user id or `bot_id` (`_was_in_thread`, cached either way for 60 s).
  Never trust a thread workspace here: work sessions can write `state.json`. An agent must always be
  able to read a thread it was in. Whole-conversation reads of private channels, group DMs and non-member public
  channels are refused, and a Slack failure refuses. A link is gated on its thread's root
  (`_permitted_link_root`). A new read path an agent can steer must call it; the harness's reads of the
  turn's own thread do not. The gate covers the harness's read paths only: work sessions still hold the
  Slack bot token, so it is not a boundary against an agent calling Slack directly. `--find-channel`
  lists names and ids (private channels the bot is in included) and reads no content. `--my-threads
  [TEXT]` lists the threads this agent answered in (`answered_at` in `state.json`, set by
  `_note_answered` when the harness posts there, preserved by `prepare_thread_workspace`), with the
  thread's root message as its opening (`_creation_opening`; secrets masked by `mask_secret_shapes`;
  backfilled from Slack when missing, only from a thread Slack shows the bot posted in, capped and paced, and at startup by `_backfill_thread_openings`,
  which also decides `answered_at` for older workspaces). In a work session whose room is shared outside
  the workspace or unknown, `--my-threads` refuses and `--history`/`--read-link` read only that room
  (`_cli_room_refusal`). The quick lane also checks the destination: no linked reads, live sessions
  or `your_recent_threads` in a room shared outside the workspace or one Slack cannot describe; anywhere
  else a linked DM is read and every session is listed with its link and opening. See README
- Person turns are journaled for their lifetime (`turn_journal.py`, `_journaled`, applied to
  `process_message_async` by assignment so the source-loading tests get the bare function) and recovered
  at startup (`_recover_interrupted_turns`, `_recover_thread`, gated by `_recovery_admitted`). The
  `restart_resume` bypasses in `process_message_async` (route claim, notify, envelope) and the narrower
  `restart_note` ones for the resume note alone (relevance prefix, quick lane, `from_handoff` at both
  `_take_handoff` sites, the no-steer reroute beside `peer_turn`) sit beside the `handoff_from` ones;
  `build_authority_envelope` treats both as operator-never-approver and `_build_harness_prompt` explains
  `restart_resume_at`: change them together. A continuation after a hard-limit stop reuses the resume
  note (`turn_limit` in `restart_resume`, `_start_limit_resume`, `turn_limit_resume_at`): up to
  `MAX_LIMIT_RESUMES` in a row, each only after visible progress (`bundle_fingerprint` and
  `bundle_progressed` over `_progress_bundles`, or `texts_posted` from `on_text`, read before the stop
  note and the reporter's stop flush). The progress check reads worktree files and never runs git: repo
  config and attributes are agent-writable, so keep every read on `_read_head` (no symlink, no FIFO) and
  inode-checked directory opens. Both passes run on threads (`BackgroundFingerprint`) under one deadline.
  A person joining a running continuation resets its journaled count (`reset_limit_resumes`).
  The count is `limit_resumes`, carried by the continuation, its `restart_resume`, the journal entry
  (`TurnJournal.add`, `_journaled`) and `_recover_thread`; change them together. A person's work resets
  it through `_thread_work_at`. Two lists must name every harness turn kind, so a new kind joins both: the
  `home_base_turn` list set at turn start, and the condition before `_note_thread_work` (newer work
  cancels a pending continuation and resets the count). The `_build_harness_prompt` line for
  `turn_limit_resume_at` states the rule. `stop` reaches a pending one through `_quick_cancels`. `_journal_running` names the provider at every turn start, and
  `_shutting_down` freezes the journal on the exit signal. A new kind of harness turn must decide whether
  `_journaled` records it. See README
- A person's turn that neither provider could run waits for Claude's usage-limit reset (`limit_waits.py`,
  `_wait_for_limit_reset`, `_limit_wait_loop`, `_start_limit_wait`). The coupled pieces: `on_outcome` in
  `_run_openai_fallback` ("ran", "failed", "answered"; every person-turn call passes `fallback_outcome` after
  `fallback_started`, and an exception before any outcome counts as "failed"); `can_wait`, a third list of
  harness turn kinds that a new kind must join; `usage_resume` beside `restart_note` and `limit_resume` in
  `process_message_async` (envelope, quick lane, no steering, the busy queue) and `_usage_resume_dropped` beside
  every `_limit_resume_dropped` check plus the one inside the Codex turn lock, with its OpenAI rule repeated in
  `_recover_thread`; `_drop_limit_wait(..., "resumed")`, which starts nothing unless the removal reached the disk; `usage_resumed` and
  `limit_resumes`, carried by the wait, `restart_resume`, the journal entry, `_recover_thread` and
  `_start_limit_resume`; `_settle_limit_wait`, called wherever a person gets an answer (Codex, Claude, the quick
  lane; `answers_posted`, never a home-base post marked `notice`), which drops the saved request or, through `_limit_restarts`, its restart that has not run yet;
  `_waits_for_limit` in `_recover_interrupted_turns`; `stop`, which sets the cancels
  (`fallback_cancel`, the restart's `cancel`) before it drops the waits, while a save checks its cancel after
  saving; `_limit_pause["reset"]`, which outlives the pause; and the `usage_limit_resume_at` envelope field with
  its prompt line.
  Text posted about a failure comes only from `fallback_error_reason`, never from raw provider output. See README
- A listed peer bot is never a person (`_is_peer_bot` in `handle_mention`, `is_authorized` and the
  `process_message_async` gate). Its mention is heard only in `peer_review.peer_rooms` (`_peer_room`) and
  goes to `_handle_peer_mention`: this thread's live Claude session gets it as `peer_turn`, or else a
  read-only quick turn (`_run_peer_quick_turn`; `peer=True` skips the workspace and swaps a hand-off for
  `PEER_NO_WORK_NOTE` only when the marker was written; its answers end in `PEER_QUICK_TAG`, and a tagged
  mention with no live session is dropped, so ship both agents together). The `peer_turn` bypasses in `process_message_async` sit beside the `review_notice`
  ones: route claim, relevance prefix, notify, room and process user, `existing_only`, the owner re-check,
  `from_handoff`, the Codex refusal on every pass, no steering (it reroutes until idle), the limit-replay
  branch and the `_NoLiveSession` exit; change them together. `peer_agent` authority is never an approver;
  its prompt lines live in `_build_harness_prompt` and `QUICK_HARNESS_PROMPT`. `_peer_turn_allowed` caps
  the exchange. See README
- A turn's handoff claim (`thread_handoff.py`) is taken by `_take_handoff` inside the turn lock
  and acted on by `_start_handoff` after the turn completes. The handoff turn is never an approver
  and cannot hand off again. The coupled pieces are:
  - the refusal rules (`handoff_refusal`);
  - the `_handoff_stops` mark set by `stop`;
  - `turn_senders`;
  - the Codex runner's discard on a stopped, failed or withheld turn;
  - the `handoff_from` bypasses in `process_message_async`;
  - the prompt text in `cargo_chief_safety.handoff_prompt`, which names the `handoff_from_thread`
    envelope field and the claim's optional `bundle` and `channel`;
  - the destination room: `_handoff_room_refusal` (`thread_handoff.handoff_room_refusal`,
    `slack_room_refusal`, `escalation_rooms`, `_requester_in_room`) in
    `_take_handoff`, and `target` for every post, the bundle move and the new turn's event in
    `_start_handoff`;
  - the bundle move: `check_bundle_handoff` in `_take_handoff`, then `_move_handoff_bundle`
    (`transfer_bundle`, `_retire_source_session`) in `_start_handoff`, fed by `handoff_source`;
  - the ticket check: `thread_tickets=lambda: _thread_ticket_keys(...)` at both
    `consume_bundle_claim` sites, and the title check in the handoff path;
  - `thread_handoff.new_thread_refusal`, checked in `main` before any send.

  Change them together.
- `bundle_guard.py` (PreToolUse, non-review turns) refuses edits, and Bash git writes that name or
  run inside a bundle the thread has neither bound nor validly pending-claimed. Its pending-claim
  rule mirrors `consume_bundle_claim` (holders and the cap via `CARGO_CHIEF_MAX_LIVE_BUNDLES`, set in
  `_spawn_claude_process`) except the ticket check, also refuses a rival pending claim, and it
  reuses `_validated_bundle_path`, `_bound_bundles` and `_check_bundle_binding`: a change to how
  bundles bind changes it too. It fails open. See README
- A bundle release (`bundle-release.txt`, `consume_bundle_release`, `_apply_bundle_release`) unbinds
  an idle thread's bundle at turn end, before the claim, at both the Claude and Codex turn-end
  sites; `bundle_guard.py` counts a pending release as freed (`freeing` in `_check_bundle_binding`).
  It never touches the worktree, and it and `--list-bundles` see only state files this Unix principal
  owns, so an agent never releases another agent's bundle. See README
- The notify marker (`notify_marker.py`, `[[notify]]`) is how an agent pages its person in a
  mentions-only room. It counts only at the start of a block, after leading whitespace and optionally
  after ❓ or 💬 (`has_leading_marker`, `strip_leading_marker`); any other `[[notify]]` is quoted
  content and stays as written. The coupled pieces:
  - `on_text` in `process_message_async` (shared by the Claude and Codex paths) applies
    `apply_notify_marker` before posting. `notify_target` is `process_user` when the turn's `authority`
    names them an approver, and `None` (marker stripped, no mention) on review, peer and forwarded
    turns; harness turns run for the thread's person (`review_notice`, `thread_message` and so
    `pr_wake`, `handoff_from`, `restart_resume`) still convert it. A marker-only block (repeats and ❓/💬
    included) is dropped, never posted as a bare mention;
  - the `_notify_if_waiting` safety net at both turn-end sites (after the Codex turn, and after the
    Claude turn's `_take_pr_wait`), only under `person_turn`: not review, peer, `review_notice`,
    `thread_message`, `handoff_from` or `forward`, while `restart_resume` (a restart or hard-limit
    continuation of the person's own work) counts. It reads `last_text_posted` and `last_text_marked`, set after `post_response` and
    `_note_answered`, and fires only when that last block is an unmarked open question
    (`ends_with_open_question`: code fences are never a question);
  - the hard-limit `no_progress` and `exhausted` stops, prefixed with the mention under the same `person_turn` rule;
  - the quick lane, which strips a leading marker in `_run_quick_turn` and never mentions;
  - `turn_reporter`: `is_for_human` and `answered` see ❓/💬 past the marker, `mentions_someone`
    counts only a leading marker, and `step_line` strips it, so it never reaches the status line or
    the progress notice. `notify_marker.py` stays stdlib-only and `turn_reporter` imports nothing from
    `bot.py`;
  - the marker line in `cargo_chief_safety._build_harness_prompt`, which also feeds the Codex prompt.

  Context notes never carry it; they post once per thread per 100k step through `_ctx_posted_level`
  (high-water per thread, reset below half by a compaction, capped at `MAX_SESSIONS`), and the 80%
  warning once per thread through `_ctx_warned_threads` (re-armed below 70%). See README
- `state.json` carries two keys the status job reads (`daily_status.thread_index`) and
  `prepare_thread_workspace` preserves: `bundles` (appended on bind by `_write_bundle`, dropped from
  this agent's other threads on bind and from the source on handoff, kept on release) and
  `parked_plan` (set by a docs-plan parking in `_write_parked_plan`, cleared by a task parking, moved
  on handoff by `transfer_bundle`). Their writes go through `_update_state` under `_BUNDLE_LOCK`,
  which reads with `_read_state_file` (no-follow, non-blocking) and replaces the file atomically.
  `plan_paused` and `validate_parking_claim` share `plan_frontmatter_paused` and `docs_plan_parts_ok`;
  change them together. See jobs/daily-status/README.md
- `validate_codex_runtime(protected=...)` is the Codex fallback's sandbox gate: the work-turn call
  passes `_codex_protected()`, the review call `()` (reviews run under `cc_review`), and
  `test_bot_structure` requires the keyword at every call. `CODEX_PROTECTED_HOME_PATHS` copies the
  kit's `agent_home.exceptions`; change them together. See README
- The headless browser is `mcp/playwright/` (pinned, `npm ci` per checkout) wired in by
  `cargo_chief_safety.browser_mcp_config`, `BROWSER_DENY_RULES` and the `browser_guard.py` hook.
  A pin bump changes `BROWSER_MCP_REVIEWED_VERSION` with the regenerated lockfile, after
  re-checking the new tool list for tools that run code or take files. See README
- Notion is `mcp/notion/` (pinned, `npm ci` per checkout) started by `notion_mcp.py`, which reads
  the principal's `~/.config/cargo-chief/notion.env` so the token never reaches the claude process.
  It is wired in by `cargo_chief_safety.notion_mcp_config`, `NOTION_DENY_RULES` and the
  `notion_guard.py` hook, and shares one `--mcp-config` with the browser. A pin bump changes
  `NOTION_MCP_REVIEWED_VERSION` after re-checking the tool list. See README
- The `docs` clone fast-forwards itself (`fast_forward_shared_clone`, under `docs-ff.lock` in its git
  dir) at preflight and after the bot's periodic fetch (`_docs_fetch_loop`, `refresh_docs_clone`,
  roots from `configured_roots`). `agent-kit` never does: skills symlink into it. Preflight and the
  fast-forward run git through `_git` with `GIT_SAFE_OPTIONS` and `git_safe_env` (no hooks, no
  fsmonitor, no token-bearing env), the fetch uses the same options and env, and it skips a wrapper
  that fails `github_wrapper_downscopes`. Keep new git calls on those paths. See README
