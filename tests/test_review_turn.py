"""Behavioural tests of the review path in bot.py, compiled against stub globals.

bot.py cannot be imported in tests (it needs Slack credentials and an external env file at
import time), so the functions under test are compiled from its source, as in
test_reader_resilience.py. Every module global they read is stubbed.
"""

import ast
import contextlib
import builtins
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import cargo_chief_safety
from cargo_chief_safety import (
    AuthorityPolicy,
    RoomPolicy,
    SafetyError,
    TOKEN_PERMISSIONS_ENV,
    build_authority_envelope,
    build_claude_command,
    claude_owner_env,
    github_wrapper_downscopes,
    prepare_thread_workspace,
    review_turn_env,
)
from notify_marker import apply_notify_marker
from review_requests import (
    BUSY_REPLY,
    CAP_REPLY,
    CONFIG_REPLY,
    ERROR_REPLY,
    WRAPPER_REPLY,
    ReviewAdmission,
    ReviewCapStore,
    ReviewPlan,
    build_review_task,
)

PLAN = ReviewPlan("incremental", 2, 3, "a" * 40)

BOT = Path(__file__).parents[1] / "bot.py"
FUNCTIONS = (
    "process_message_async", "_spawn_claude_process", "_get_or_create_live_session", "_clear_eyes",
    "_review_still_runnable", "_notice_idle_text", "_start_review_notice", "_codex_notice_user", "_codex_resumes_as",
    "_save_openai_session", "_load_openai_sessions", "_get_openai_session_record", "_take_thread_turn",
    "_claude_notice_user", "_notice_record_user", "_post_notice_idle", "_put_session_record",
    "_work_slot_open", "_wait_for_work_slot", "_work_sessions", "_eviction_candidates", "_unresumable_waiters",
    "_notice_still_admitted", "_thread_resume_target", "_pin_waking", "_unpin_waking", "_pinned",
    "_audit_notice",
)
CLASSES = ("_ReviewBusy", "_NoLiveSession", "_CodexReviewDone", "_SessionsFull", "_RerouteAfterTurn")
PR = "https://github.com/Cargo-Chief/c4/pull/123"
ENV = {"AUTHORIZED_USERS": "UKIRK", "CARGO_CHIEF_APPROVERS": "UKIRK"}


def _globals_used(nodes):
    used = set()
    for function in nodes:
        local = {arg.arg for arg in ast.walk(function) if isinstance(arg, ast.arg)}
        for node in ast.walk(function):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                local.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                local.add(node.name)
            elif isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                local.add(node.name)
        for node in ast.walk(function):
            if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                    and node.id not in local and not hasattr(builtins, node.id)):
                used.add(node.id)
    return used


def load(**overrides):
    tree = ast.parse(BOT.read_text(encoding="utf-8"))
    wanted = [
        node for node in tree.body
        if (isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS)
        or (isinstance(node, ast.ClassDef) and node.name in CLASSES)
    ]
    namespace = {name: mock.MagicMock(name=name) for name in _globals_used(wanted)}
    namespace.update({
        "json": json, "os": os, "re": re, "sys": sys, "time": time, "threading": threading,
        "tempfile": tempfile, "subprocess": subprocess, "Path": Path,
        "_quick_lane_for": lambda *args, **kwargs: None,
        "_is_peer_bot": lambda user: user == "UPEER",
        "AuthorityPolicy": AuthorityPolicy, "RoomPolicy": RoomPolicy, "SafetyError": SafetyError,
        "ReviewAdmission": ReviewAdmission, "ThreadWorkspace": object, "LiveSession": object,
        "build_authority_envelope": build_authority_envelope,
        "build_review_task": build_review_task, "build_claude_command": build_claude_command,
        "claude_owner_env": claude_owner_env, "review_turn_env": review_turn_env,
        "github_wrapper_downscopes": github_wrapper_downscopes,
        "BUSY_REPLY": BUSY_REPLY, "CONFIG_REPLY": CONFIG_REPLY, "ERROR_REPLY": ERROR_REPLY,
        "WRAPPER_REPLY": WRAPPER_REPLY, "PROVIDER_REPLY": "paused",
        "BOT_USER_ID": "ULISA", "MAX_TURN_RUNTIME": 60, "CLAUDE_TIMEOUT": 60, "REVIEW_MAX_RUNTIME": 45,
        "STOP_WAIT_SECONDS": 1, "MAX_LIVE_SESSIONS": 2, "NOTICE_SLOT_WAIT": 3600, "NOTICE_SLOT_POLL": 30,
        "logger": logging.getLogger("test-review-turn"),
        "audit_logger": logging.getLogger("test-review-turn-audit"),
        "_live_sessions": {}, "_live_sessions_lock": threading.Lock(), "_waking_lock": threading.Lock(),
        "_thread_msg_counts": {},
        "_get_user_name": lambda user: "Display Name",
        "_get_provider_override": lambda thread: None,
        "_limit_paused": lambda: False,
        "_get_openai_session": lambda thread: None,
        "_get_session": lambda thread: "saved-session",
        "_get_session_record": lambda thread: {},
        "_review_turn_running": lambda thread: False,
        "use_openai_provider": lambda *args, **kwargs: False,
        "_review_provider": lambda thread: "claude",
        "_codex_review_ready": lambda: True,
        "contextlib": contextlib,
        "_thread_turn_running": lambda thread: False,
        "_thread_uses_openai": lambda thread: False,
        "_openai_turn_lock": lambda thread: threading.Lock(),
        "apply_notify_marker": apply_notify_marker,
    })
    namespace.update(overrides)
    exec(compile(ast.Module(body=wanted, type_ignores=[]), str(BOT), "exec"), namespace)
    return namespace


class Room:
    """A temporary workspace with an overlay and an App wrapper that may or may not downscope."""

    def __init__(self, *, review_only=True, wrapper_downscopes=True):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        overlay = self.root / "agent-kit" / "modes" / "review-only.md"
        overlay.parent.mkdir(parents=True)
        overlay.write_text("review only\n")
        wrapper = self.root / "docs" / "scripts" / "ops" / "with_github_app_token.py"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text('PERMISSIONS_ENV = "CARGO_CHIEF_GITHUB_TOKEN_PERMISSIONS"\\ndef requested_permissions(env=None):\\n    pass\\nMESSAGE = "GitHub granted more than the requested permissions"\\n' if wrapper_downscopes else "print()\n")
        self.policy = RoomPolicy(
            root=self.root, permission_mode="auto", overlay=overlay, escalation_channel="DAPPROVER",
            backend="claude", model="claude-opus-5-6", effort="high", role="eng",
            fallback_backend="codex", fallback_model="gpt-6-sol", fallback_effort="high",
            review_only=review_only,
        )

    def close(self):
        self.temp.cleanup()


class SpawnTest(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.addCleanup(self.room.close)
        self.popen = []

        def popen(cmd, **kwargs):
            self.popen.append((cmd, kwargs))
            return mock.MagicMock(pid=1)

        self.ns = load(
            _get_trust_battery_context=lambda: "",
            resolve_model_settings=lambda channel, user: ("", "high", ""),
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            preflight_room=lambda policy: [],
            prepare_thread_workspace=lambda root, **kwargs: prepare_thread_workspace(
                self.room.root, **kwargs
            ),
            resolve_thread_bundle=lambda workspace: self.room.root / "bundle",
            _identity_prompt=lambda: "",
            SOURCE_DIR=Path("/home-base"),
            TEMP_DIR=self.room.root,
            subprocess=mock.MagicMock(Popen=popen, PIPE=subprocess.PIPE),
        )

    def spawn(self, **kwargs):
        env = {
            **ENV, "PATH": "/usr/bin", "AWS_PROFILE": "kirk", "SLACK_BOT_TOKEN": "x",
            "SLACK_SIGNING_SECRET": "x", "CLAUDE_CODE_OAUTH_TOKEN": "keep",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            return self.ns["_spawn_claude_process"](
                session_id="saved", user_id="USTRANGER", thread_ts="1.1", channel="CREVIEWS", **kwargs
            )

    def test_review_spawn_is_fresh_downscoped_and_has_no_routes(self):
        self.spawn(review_policy=self.room.policy)
        cmd, kwargs = self.popen[0]
        child = kwargs["env"]
        self.assertNotIn("--resume", cmd)
        self.assertNotIn("CLAUDE_SESSION_ID", child)
        for key in (
            "CARGO_CHIEF_ESCALATION_CHANNEL", "CARGO_CHIEF_ESCALATION_MESSAGE_FILE",
            "CARGO_CHIEF_ESCALATION_RECEIPT_FILE", "CARGO_CHIEF_ESCALATION_ATTEMPT_FILE",
            "CARGO_CHIEF_PARKING_CLAIM_FILE", "CARGO_CHIEF_BUNDLE_CLAIM_FILE", "CARGO_CHIEF_MAX_LIVE_BUNDLES",
            "CARGO_CHIEF_THREAD_BUNDLE_DIR", "AWS_PROFILE", "SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET",
        ):
            self.assertNotIn(key, child, key)
        self.assertEqual("1", child["CARGO_CHIEF_REVIEW_ONLY"])
        self.assertEqual("", child["CARGO_CHIEF_REVIEW_PR"])
        self.assertEqual("", child["CARGO_CHIEF_REVIEW_MODE"])
        self.assertIn(TOKEN_PERMISSIONS_ENV, child)
        self.assertEqual("keep", child["CLAUDE_CODE_OAUTH_TOKEN"])
        self.assertNotIn("bundle", str(kwargs["cwd"]))
        prompt = cmd[cmd.index("--append-system-prompt") + 1]
        self.assertNotIn("--escalate", prompt)
        self.assertNotIn("--check-parking", prompt)
        self.assertNotIn("CN-####", prompt)

    def test_review_only_room_refuses_an_unpinned_spawn(self):
        with self.assertRaisesRegex(SafetyError, "admitted review turns only"):
            self.spawn()
        self.assertEqual([], self.popen)

    def test_pinned_policy_must_be_review_only(self):
        normal = Room(review_only=False)
        self.addCleanup(normal.close)
        with self.assertRaisesRegex(SafetyError, "review-only room policy"):
            self.spawn(review_policy=normal.policy)

    def test_outdated_wrapper_refuses_the_spawn(self):
        stale = Room(wrapper_downscopes=False)
        self.addCleanup(stale.close)
        with self.assertRaisesRegex(SafetyError, "out of date"):
            self.spawn(review_policy=stale.policy)
        self.assertEqual([], self.popen)

    def test_normal_room_keeps_its_routes_and_resume(self):
        normal = Room(review_only=False)
        self.addCleanup(normal.close)
        self.room = normal
        self.spawn()
        cmd, kwargs = self.popen[0]
        self.assertEqual("saved", cmd[cmd.index("--resume") + 1])
        self.assertIn("CARGO_CHIEF_ESCALATION_CHANNEL", kwargs["env"])
        self.assertEqual("kirk", kwargs["env"]["AWS_PROFILE"])
        for key in ("CARGO_CHIEF_ROOT", "CARGO_CHIEF_THREAD_WORK_DIR", "CARGO_CHIEF_BUNDLE_CLAIM_FILE"):
            self.assertIn(key, kwargs["env"], key)
        self.assertIn("CARGO_CHIEF_MAX_LIVE_BUNDLES", kwargs["env"])


class FakeSession:
    def __init__(self, *, locked=False):
        self.proc = mock.MagicMock(pid=7)
        self.proc.poll.return_value = None
        self.turn_lock = threading.Lock()
        if locked:
            self.turn_lock.acquire()
        self.stop_done = None
        self.reporter = None
        self.workspace = None
        self.session_id = None
        self.pending_reactions = []
        self.pending_tools = mock.MagicMock()
        self.review_done = False
        self.limit_notices = set()
        self._turn_done = threading.Event()
        self.thread_ts = "1.1"


class ProcessReviewTest(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.addCleanup(self.room.close)
        self.posts = []
        self.audits = []
        self.sent = []
        self.closed = []
        self.created = []
        self.unauthorized = []
        self.created_prs = []
        self.created_plans = []
        self.caps = ReviewCapStore(self.room.root / "caps.json")
        self.resolved = self.room.policy
        self.session = FakeSession()

        def create(thread_ts, channel, user_id="", review_policy=None, review_pr="", review_plan=None,
                   existing_only=False, resume_session="", opening=None):
            self.created_plans.append(review_plan)
            self.created.append(review_policy)
            self.created_prs.append(review_pr)
            return self.session

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.resolved,
            _send_to_claude=lambda session, text: self.sent.append(text),
            _close_review_session=self.closed.append,
            log_unauthorized=self.unauthorized.append,
            wait_for_turn_completion=lambda *args, **kwargs: True,
        )
        self.ns["_get_or_create_live_session"] = create

    def admission(self, limit=3):
        return ReviewAdmission(
            event={"user": "USTRANGER", "channel": "CREVIEWS", "ts": "1.1", "text": f"review {PR}"},
            pr=PR, policy=self.room.policy, limit=limit, caps=self.caps,
            post=lambda channel, thread, text: self.posts.append(text), audit=self.audits.append,
            plan=PLAN,
        )

    def run_turn(self, admission=None, event=None):
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](
                event or admission.event, review_admission=admission,
            )

    def outcomes(self):
        return [line.rsplit("OUTCOME:", 1)[1] for line in self.audits]

    def test_admitted_review_runs_the_harness_task_under_the_pinned_policy(self):
        self.run_turn(self.admission())
        self.assertEqual([self.room.policy], self.created)
        self.assertEqual(1, len(self.sent))
        task, envelope = self.sent[0].split("\n\n", 1)
        self.assertEqual(build_review_task(PR, self.room.policy.root, PLAN), task)
        self.assertEqual([PLAN], self.created_plans)
        self.assertEqual([PR], self.created_prs)
        payload = json.loads(envelope.splitlines()[1])
        self.assertEqual("review_requester", payload["current_sender"]["authority"])
        self.assertEqual("review requester", payload["current_sender"]["display_name"])
        self.assertEqual("Display Name", payload["untrusted_sender_display_name"])
        self.assertEqual(["accepted"], self.outcomes())
        self.assertEqual([self.session], self.closed)

    def test_a_review_holds_the_review_slot_for_its_turn_and_frees_it_on_failure(self):
        calls = []
        slots = mock.MagicMock()
        slots.acquire.side_effect = lambda *args: calls.append("acquire")
        slots.release.side_effect = lambda: calls.append("release")
        self.ns["_review_slots"] = slots
        self.run_turn(self.admission())
        self.assertEqual(["acquire", "release"], calls)
        calls.clear()
        self.ns["_send_to_claude"] = mock.MagicMock(side_effect=RuntimeError("boom"))
        self.run_turn(self.admission())
        self.assertEqual(["acquire", "release"], calls)

    def test_a_review_runs_while_every_work_turn_is_busy(self):
        work_turns = mock.MagicMock()
        work_turns.acquire.side_effect = AssertionError("a review must not wait on the work-turn cap")
        self.ns["_turn_admission"] = work_turns
        self.run_turn(self.admission())
        self.assertEqual(1, len(self.sent))
        self.assertEqual(["accepted"], self.outcomes())
        work_turns.release.assert_not_called()

    def test_the_recheck_after_waiting_refuses_what_changed(self):
        check = self.ns["_review_still_runnable"]
        cases = [
            ("refused_state", lambda: False, mock.MagicMock(return_value=mock.MagicMock(state="MERGED")), False),
            ("refused_lookup", lambda: False, mock.MagicMock(side_effect=RuntimeError("gh")), False),
            (None, lambda: False, mock.MagicMock(return_value=mock.MagicMock(state="OPEN")), True),
        ]
        for outcome, paused, lookup, ok in cases:
            with self.subTest(outcome=outcome):
                self.audits.clear()
                self.ns["use_openai_provider"] = lambda *args, **kwargs: paused()
                self.ns["_lookup_review_pr"] = lookup
                admission = self.admission()
                self.assertIs(ok, check(admission, self.room.policy, "1.1"))
                expected = [] if outcome is None else ["refused_provider" if outcome == "paused" else outcome]
                self.assertEqual(expected, self.outcomes())

    def test_a_full_review_queue_refuses_aloud_without_starting(self):
        self.ns["_review_slots"] = mock.MagicMock(**{"acquire.return_value": "full"})
        self.ns["REVIEW_QUEUE_FULL_REPLY"] = "too many"
        self.run_turn(self.admission())
        self.assertEqual(["refused_queue"], self.outcomes())
        self.assertEqual([], self.sent)
        self.assertEqual(["too many"], self.posts)

    def test_a_review_that_waited_out_the_queue_says_it_timed_out(self):
        self.ns["_review_slots"] = mock.MagicMock(**{"acquire.return_value": "timeout"})
        self.ns["REVIEW_QUEUE_FULL_REPLY"] = "too many"
        self.ns["QUEUE_TIMEOUT_REPLY"] = "timed out"
        self.run_turn(self.admission())
        self.assertEqual(["refused_queue"], self.outcomes())
        self.assertEqual([], self.sent)
        self.assertEqual(["timed out"], self.posts)

    def test_a_queued_review_whose_pr_closed_meanwhile_is_refused(self):
        self.ns["_review_slots"] = mock.MagicMock(**{"acquire.return_value": "queued"})
        self.ns["_review_still_runnable"] = lambda admission, policy, thread: admission.refuse(
            "refused_state", "not open") or False
        self.run_turn(self.admission())
        self.assertEqual(["refused_state"], self.outcomes())
        self.assertEqual([], self.sent)
        self.ns["_review_slots"].release.assert_called_once_with()

    def test_a_review_turn_is_bounded_by_the_review_limit(self):
        limits = []

        def wait(*args, max_duration, **kwargs):
            limits.append(max_duration)
            return True

        self.ns["wait_for_turn_completion"] = wait
        self.run_turn(self.admission())
        self.assertEqual(1, len(limits))
        self.assertLessEqual(limits[0], 45)

    def test_a_timed_out_review_asks_for_a_rerun_not_a_resume(self):
        posted = []
        self.ns["slack_client"].chat_postMessage.side_effect = lambda **kwargs: posted.append(kwargs["text"])
        self.ns["stop_timed_out_session"] = lambda session, interrupt: "interrupted"
        self.ns["wait_for_turn_completion"] = lambda *args, **kwargs: False
        self.run_turn(self.admission())
        self.assertEqual(1, len(posted))
        self.assertIn("ask again to rerun it", posted[0])
        self.assertNotIn("resume", posted[0])
        self.assertEqual([self.session], self.closed)

    def limited_turn(self, review_done=False):
        def send(session, text):
            session.review_done = review_done
            session.limit_notices.add("LIMIT")
            session._on_text("LIMIT")

        replies = []
        self.ns["_send_to_claude"] = send
        self.ns["post_response"] = lambda channel, text, thread_ts=None: replies.append(text)
        self.ns["_enter_limit_pause"] = lambda text: None
        self.run_turn(self.admission())
        return replies

    def test_a_review_that_hits_the_limit_moves_to_codex(self):
        self.assertEqual([], self.limited_turn())
        moved = self.ns["_continue_review_after_limit"]
        self.assertEqual(1, moved.call_count)
        (admission, policy), turn = moved.call_args
        self.assertEqual(PR, admission.pr)
        self.assertTrue(policy.review_only)
        self.assertEqual("1.1", turn["thread_ts"])
        self.assertIn("CARGO_CHIEF_AUTHORITY_ENVELOPE", turn["envelope"])
        self.assertEqual([self.session], self.closed)

    def test_a_review_moved_after_a_limit_never_says_it_lost_its_train_of_thought(self):
        posted = []
        self.ns["slack_client"].chat_postMessage.side_effect = lambda **kwargs: posted.append(kwargs["text"])
        self.session.proc.poll.return_value = 0
        self.ns["TurnReporter"] = lambda **kwargs: mock.MagicMock(noticed_no_reply=False, active=False)
        self.limited_turn()
        self.assertFalse(any("train of thought" in text for text in posted))

    def test_a_review_that_already_replied_is_not_rerun(self):
        self.assertEqual([], self.limited_turn(review_done=True))
        self.ns["_continue_review_after_limit"].assert_not_called()

    def test_a_limited_review_runs_on_codex_without_a_claude_session(self):
        self.ns["_review_provider"] = lambda thread: "codex"
        runs = []

        def run(admission, policy, **turn):
            runs.append(admission.started)
            turn["on_text"]("summary")
            return "done"

        self.ns["_run_codex_review"] = run
        self.run_turn(self.admission())
        self.assertEqual([True], runs, "the cap is charged before the Codex turn runs")
        self.assertEqual(["accepted"], self.outcomes())
        self.assertEqual([], self.sent, "nothing is sent to a Claude process")
        self.ns["_defer_review"].assert_not_called()

    def test_a_review_codex_cannot_run_is_deferred_before_its_cap_is_charged(self):
        self.ns["_review_provider"] = lambda thread: "codex"
        self.ns["_codex_review_ready"] = lambda: False
        self.ns["_run_codex_review"] = mock.MagicMock()
        admission = self.admission()
        self.run_turn(admission)
        self.assertEqual("Codex could not start", self.ns["_post_review_unavailable"].call_args.args[2])
        self.ns["_defer_review"].assert_called_once_with(admission)
        self.assertFalse(admission.started)
        self.ns["_run_codex_review"].assert_not_called()

    def test_a_codex_review_that_cannot_run_is_deferred(self):
        self.ns["_review_provider"] = lambda thread: "codex"
        self.ns["_run_codex_review"] = lambda admission, policy, **turn: "unavailable"
        admission = self.admission()
        self.run_turn(admission)
        self.ns["_defer_review"].assert_called_once_with(admission)
        self.assertEqual([], self.sent)

    def test_a_notice_is_consumed_and_cleared_so_a_later_echo_is_plain_text(self):
        def send(session, text):
            self.assertEqual(set(), session.limit_notices, "a new turn starts with no recorded notices")
            session.limit_notices.add("LIMIT")
            session._on_text("LIMIT")
            session._on_text("LIMIT")

        replies = []
        paused = []
        self.session.limit_notices.add("LIMIT")
        self.ns["_send_to_claude"] = send
        self.ns["post_response"] = lambda channel, text, thread_ts=None: replies.append(text)
        self.ns["_enter_limit_pause"] = paused.append
        self.run_turn(self.admission())
        self.assertEqual(["LIMIT"], paused)
        self.assertEqual(["LIMIT"], replies)

    def test_a_quoted_limit_string_is_not_treated_as_the_notice(self):
        def send(session, text):
            session._on_text("LIMIT")

        replies = []
        self.ns["_send_to_claude"] = send
        self.ns["post_response"] = lambda channel, text, thread_ts=None: replies.append(text)
        self.ns["_enter_limit_pause"] = lambda text: self.fail("model text must not pause the account")
        self.run_turn(self.admission())
        self.assertEqual(["LIMIT"], replies)

    def test_a_finished_review_that_times_out_posts_no_timeout_note(self):
        posted = []
        self.session.review_done = True
        self.ns["slack_client"].chat_postMessage.side_effect = lambda **kwargs: posted.append(kwargs["text"])
        self.ns["stop_timed_out_session"] = lambda session, interrupt: "review stopped"
        self.ns["wait_for_turn_completion"] = lambda *args, **kwargs: False
        self.run_turn(self.admission())
        self.assertEqual([], posted)
        self.assertEqual([self.session], self.closed)

    def test_unauthorized_sender_is_still_refused_in_a_normal_room(self):
        self.resolved = Room(review_only=False).policy
        event = {"user": "USTRANGER", "channel": "C1", "ts": "1.1", "text": "do work"}
        self.run_turn(event=event)
        self.assertEqual([event], self.unauthorized)
        self.assertEqual([], self.created)

    def test_plain_turn_in_a_review_only_room_is_refused(self):
        event = {"user": "UKIRK", "channel": "CREVIEWS", "ts": "1.1", "text": "do work"}
        self.run_turn(event=event)
        self.assertEqual([event], self.unauthorized)
        self.assertEqual([], self.created)

    def test_saved_route_into_a_review_only_room_is_closed_aloud(self):
        posted = []
        self.ns["_reply_routes"].claim.return_value = mock.MagicMock(
            status="routed", route={"thread": "1.1", "channel": "CREVIEWS"},
        )
        self.ns["slack_client"].chat_postMessage.side_effect = lambda **kwargs: posted.append(kwargs)
        event = {"user": "UKIRK", "channel": "DAPPROVER", "ts": "5.5", "thread_ts": "5.0", "text": "yes"}
        self.run_turn(event=event)
        self.assertEqual(
            [{"channel": "DAPPROVER", "thread_ts": "5.0", "text": "This private decision is already closed."}],
            posted,
        )
        self.assertEqual([], self.created)

    def test_room_flipped_after_admission_refuses_with_a_reply(self):
        normal = Room(review_only=False)
        self.addCleanup(normal.close)
        self.resolved = normal.policy
        self.run_turn(self.admission())
        self.assertEqual([CONFIG_REPLY], self.posts)
        self.assertEqual(["refused_room"], self.outcomes())
        self.assertEqual([], self.created)

    def test_running_turn_gets_the_plain_busy_reply(self):
        self.ns["_live_sessions"]["1.1"] = FakeSession(locked=True)
        self.run_turn(self.admission())
        self.assertEqual([BUSY_REPLY], self.posts)
        self.assertEqual(["refused_busy"], self.outcomes())
        self.assertEqual([], self.sent)
        self.assertEqual([], self.closed, "the running process is not the review's to close")

    def test_cap_is_charged_only_when_the_turn_starts(self):
        for _ in range(3):
            self.caps.admit(PR, 3)
        self.run_turn(self.admission())
        self.assertEqual([CAP_REPLY], self.posts)
        self.assertEqual(["refused_cap"], self.outcomes())
        self.assertEqual([], self.sent)
        self.assertEqual([self.session], self.closed)

    def test_spawn_failure_refuses_without_charging_the_cap(self):
        def create(*args, **kwargs):
            raise SafetyError(WRAPPER_REPLY)

        self.ns["_get_or_create_live_session"] = create
        self.run_turn(self.admission(limit=1))
        self.assertEqual([ERROR_REPLY], self.posts)
        self.assertEqual(["refused_error"], self.outcomes())
        self.assertFalse(self.caps.exhausted(PR, 1))


class SessionsFullTest(unittest.TestCase):
    """A new work thread at the cap with nothing evictable is refused, never served by evicting a waiter."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.slack = mock.MagicMock()
        self.sent = []

        def create(*args, **kwargs):
            raise self.ns["_SessionsFull"]()

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=lambda session, text: self.sent.append(text),
            slack_client=self.slack,
            SESSIONS_FULL_REPLY="busy",
        )
        self.ns["_get_or_create_live_session"] = create

    def test_the_new_thread_gets_the_busy_reply_and_no_turn(self):
        event = {"user": "UKIRK", "channel": "DKIRK", "channel_type": "im", "ts": "5.1", "text": "hello"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)
        self.assertEqual([], self.sent)
        texts = [call.kwargs.get("text") for call in self.slack.chat_postMessage.call_args_list]
        self.assertEqual(["busy"], texts)



class EvictionTest(unittest.TestCase):
    """The real eviction rule: idle threads go before waiting ones, and a waking or mid-turn one never goes."""

    def setUp(self):
        from session_lifecycle import needs_eviction, oldest_evictable_session
        self.closed = []
        self.waiting = set()
        self.ns = load(
            needs_eviction=needs_eviction,
            oldest_evictable_session=oldest_evictable_session,
            close_process_tree=lambda proc, *args, **kwargs: self.closed.append(proc.thread),
            _waiting_threads=lambda: self.waiting,
            LiveSession=lambda **kwargs: mock.MagicMock(**kwargs),
            _reader_loop=lambda session: None,
        )
        self.ns["_spawn_claude_process"] = lambda **kwargs: (mock.MagicMock(), mock.MagicMock())
        for thread, at in (("old", 10), ("new", 20)):
            self.ns["_live_sessions"][thread] = self.session(thread, at)

    def session(self, thread, at):
        proc = mock.MagicMock(thread=thread)
        proc.poll.return_value = None
        return mock.MagicMock(proc=proc, review=False, waking=False, stop_done=None, bundle_moved=False,
                              last_activity=at, turn_lock=threading.Lock(), channel="D1",
                              background_agents=mock.MagicMock(**{"running.return_value": False}))

    def create(self, **kwargs):
        return self.ns["_get_or_create_live_session"]("fresh", "D1", user_id="UKIRK", **kwargs)

    def test_a_waiting_thread_is_spared_and_the_other_goes(self):
        self.waiting = {"old"}
        self.create()
        self.assertEqual(["new"], self.closed)

    def test_a_waiting_thread_goes_when_no_idle_thread_is_left(self):
        self.waiting = {"old"}
        self.ns["_live_sessions"]["new"].waking = True
        self.create()
        self.assertEqual(["old"], self.closed)

    def test_when_every_thread_is_mid_turn_or_waking_a_new_thread_is_refused(self):
        self.ns["_live_sessions"]["old"].turn_lock.acquire()
        self.ns["_live_sessions"]["new"].waking = True
        with self.assertRaises(self.ns["_SessionsFull"]):
            self.create()
        self.assertEqual([], self.closed)

    def test_a_notice_resume_spawns_exactly_the_validated_session(self):
        spawned = []
        self.ns["_live_sessions"].clear()
        self.ns["_spawn_claude_process"] = lambda **kwargs: spawned.append(kwargs) or (mock.MagicMock(), mock.MagicMock())
        self.ns["_get_session"] = lambda thread: "other-id"
        self.ns["_get_session_record"] = lambda thread: {
            "session_id": "claude-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0}
        self.create(resume_session="claude-1")
        self.assertEqual(["claude-1"], [kwargs["session_id"] for kwargs in spawned])

    def test_a_notice_resume_refuses_a_record_that_changed(self):
        # Another person's session, a CLI registration, a bare id, another room, a removed record.
        changed = (
            {"session_id": "claude-2", "channel": "D1", "user": "UOTHER", "saved_at": 100.0},
            {"session_id": "claude-1", "channel": "D1", "user": "UOTHER", "saved_at": 100.0},
            {"session_id": "claude-9", "channel": "D1", "user": "", "saved_at": 100.0},
            {"session_id": "claude-1", "channel": "D2", "user": "UKIRK", "saved_at": 100.0},
            {},
        )
        spawned = []
        self.ns["_live_sessions"].clear()
        self.ns["_spawn_claude_process"] = lambda **kwargs: spawned.append(kwargs) or (mock.MagicMock(), mock.MagicMock())
        for record in changed:
            with self.subTest(record=record):
                self.ns["_get_session_record"] = lambda thread, record=record: record
                with self.assertRaises(self.ns["_NoLiveSession"]) as caught:
                    self.create(resume_session="claude-1")
                self.assertEqual(("record_changed",), caught.exception.args)
        self.assertEqual([], spawned, "a notice never spawns an unresumed or substituted process")

    def stranded(self, resumable):
        self.ns["_review_notices"] = mock.MagicMock(**{"waiting_entries.return_value": [
            {"thread": "old", "channel": "D1", "at": 5.0, "user": "UKIRK"}]})
        self.ns["_notice_room"] = lambda channel, thread: True
        self.ns["_claude_notice_user"] = lambda *args: ("UKIRK", "claude-1") if resumable else ("", "")

    def test_a_waiter_its_hand_back_cannot_resume_is_never_taken(self):
        self.waiting = {"old"}
        self.stranded(resumable=False)
        self.ns["_live_sessions"]["new"].waking = True
        with self.assertRaises(self.ns["_SessionsFull"]):
            self.create()
        self.assertEqual([], self.closed)

    def test_a_waiter_outside_a_notice_room_is_never_taken(self):
        self.waiting = {"old"}
        self.stranded(resumable=True)
        self.ns["_notice_room"] = lambda channel, thread: False
        self.ns["_live_sessions"]["new"].waking = True
        with self.assertRaises(self.ns["_SessionsFull"]):
            self.create()

    def test_a_resumable_waiter_is_taken_last(self):
        self.waiting = {"old"}
        self.stranded(resumable=True)
        self.ns["_live_sessions"]["new"].waking = True
        self.create()
        self.assertEqual(["old"], self.closed)

    def test_a_session_with_a_running_background_subagent_is_never_taken(self):
        self.ns["_live_sessions"]["old"].background_agents.running.return_value = True
        self.create()
        self.assertEqual(["new"], self.closed)

    def test_when_every_idle_session_runs_a_subagent_a_new_thread_is_refused(self):
        for live in self.ns["_live_sessions"].values():
            live.background_agents.running.return_value = True
        with self.assertRaises(self.ns["_SessionsFull"]):
            self.create()
        self.assertEqual([], self.closed)

    def test_any_turn_takes_the_oldest_waiter_but_never_a_waking_one(self):
        self.waiting = {"old", "new"}
        self.ns["_live_sessions"]["old"].waking = True
        self.create()
        self.assertEqual(["new"], self.closed)


class WorkSlotWaitTest(unittest.TestCase):
    """A hand-back waits until some other work session could be evicted, or its deadline passes."""

    def setUp(self):
        self.ns = load()
        self.slept = []
        for thread in ("a", "b"):
            proc = mock.MagicMock()
            proc.poll.return_value = None
            self.ns["_live_sessions"][thread] = mock.MagicMock(
                proc=proc, review=False, waking=False, turn_lock=threading.Lock(),
                background_agents=mock.MagicMock(**{"running.return_value": False}))
        for live in self.ns["_live_sessions"].values():
            live.turn_lock.acquire()

    def test_a_slot_is_open_under_the_cap_or_when_another_session_is_idle(self):
        self.assertFalse(self.ns["_work_slot_open"]("fresh"))
        self.assertTrue(self.ns["_work_slot_open"]("a"), "this thread's own session does not count")
        self.ns["_live_sessions"]["b"].turn_lock.release()
        self.assertTrue(self.ns["_work_slot_open"]("fresh"))
        self.ns["_live_sessions"]["b"].waking = True
        self.assertFalse(self.ns["_work_slot_open"]("fresh"), "a waking session is never evictable")
        self.ns["_live_sessions"]["b"].waking = False
        self.ns["_live_sessions"]["b"].background_agents.running.return_value = True
        self.assertFalse(self.ns["_work_slot_open"]("fresh"), "nor one whose background subagent runs")

    def test_it_returns_once_a_turn_ends(self):
        def sleep(seconds):
            self.slept.append(seconds)
            self.ns["_live_sessions"]["a"].turn_lock.release()

        self.assertTrue(self.ns["_wait_for_work_slot"]("fresh", time.monotonic() + 3600, sleep=sleep))
        self.assertEqual([30], self.slept)

    def test_it_gives_up_at_the_deadline(self):
        self.assertFalse(self.ns["_wait_for_work_slot"]("fresh", time.monotonic() - 1, sleep=self.slept.append))
        self.assertEqual([], self.slept)



class NoticeIdleTextTest(unittest.TestCase):
    def test_a_refusal_says_so_and_a_hand_back_keeps_its_note(self):
        ns = load(REVIEW_NOTICE_IDLE="ended {pr}", REVIEW_REFUSED_NOTE="declined {pr}: {reason}")
        self.assertEqual("ended P", ns["_notice_idle_text"]({"pr": "P", "refused": ""}))
        self.assertEqual("declined P: busy Tell me to continue when ready.",
                         ns["_notice_idle_text"]({"pr": "P", "refused": "busy"}))



class StartReviewNoticeTest(unittest.TestCase):
    ENTRY = {"pr": "P", "channel": "D1", "thread": "5.1", "at": 1.0, "user": "UKIRK"}

    def setUp(self):
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.return_value = {"ts": "9.9"}
        self.notices = mock.MagicMock()
        self.turns = []
        self.live = None
        self.ns = load(
            slack_client=self.slack, _review_notices=self.notices, _notice_room=lambda channel, thread: True,
            _live_session_for=lambda thread, channel: self.live,
            REVIEW_NOTICE_IDLE="ended {pr}", REVIEW_NOTICE_MESSAGE="read {pr}",
            REVIEW_REFUSED_NOTE="declined {pr}: {reason}", REVIEW_REFUSED_MESSAGE="declined {pr}: {reason}",
        )
        # Compiled from bot.py by load(), so replaced afterwards.
        self.ns["process_message_async"] = lambda event, **kwargs: self.turns.append((event["text"], kwargs))
        self.codex_user = ""
        self.lookups = []
        self.ns["_codex_notice_user"] = lambda thread, channel, requested_at, requester: (
            self.lookups.append(("codex", requester)) or self.codex_user)
        self.claude_user = ""
        self.ns["_claude_notice_user"] = lambda thread, channel, requested_at, requester: (
            self.lookups.append(("claude", requester))
            or ((self.claude_user, "claude-1") if self.claude_user else ("", "")))

    def start(self, **extra):
        self.ns["_start_review_notice"]({**self.ENTRY, **extra}, {"user": "UPEER", "thread_ts": "7.1"})

    def test_a_failed_note_restores_a_hand_back_but_never_a_refusal(self):
        self.slack.chat_postMessage.side_effect = RuntimeError("slack down")
        self.start()
        self.assertEqual(1, self.notices.add.call_count)
        self.assertEqual(1.0, self.notices.add.call_args.kwargs["at"])
        self.assertEqual("UKIRK", self.notices.add.call_args.kwargs["user"])
        self.notices.add.reset_mock()
        self.start(refused="busy")
        self.notices.add.assert_not_called()

    def test_a_refusal_wakes_the_live_session_with_the_reason_and_clears_waking(self):
        self.live = mock.MagicMock(user_id="UKIRK", waking=False)
        self.start(refused="busy")
        self.assertEqual("declined P: busy", self.turns[0][0])
        self.assertEqual({"pr": "P", "refused": "busy", "room_user": "UKIRK"}, self.turns[0][1]["review_notice"])
        self.assertFalse(self.live.waking)

    def test_an_idle_thread_gets_the_refusal_note(self):
        self.start(refused="busy")
        self.assertEqual([], self.turns)
        self.assertEqual("declined P: busy Tell me to continue when ready.",
                         self.slack.chat_postMessage.call_args.kwargs["text"])

    def test_a_codex_fallback_thread_is_woken_as_its_recorded_person(self):
        self.codex_user = "UKIRK"
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.start()
        self.assertEqual("read P", self.turns[0][0])
        self.assertEqual({"pr": "P", "refused": "", "room_user": "UKIRK"}, self.turns[0][1]["review_notice"])
        self.assertEqual("The peer review of P has ended; picking it up.",
                         self.slack.chat_postMessage.call_args.kwargs["text"])
        self.assertIn("OUTCOME:woken_codex", logs.output[-1])

    def test_a_quiet_claude_thread_is_resumed_as_its_recorded_person(self):
        self.claude_user = "UKIRK"
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.start()
        self.assertEqual("read P", self.turns[0][0])
        self.assertEqual({"pr": "P", "refused": "", "room_user": "UKIRK", "resume_claude": "claude-1"},
                         self.turns[0][1]["review_notice"])
        self.assertEqual([("codex", "UKIRK"), ("claude", "UKIRK")], self.lookups)
        self.assertEqual("The peer review of P has ended; picking it up.",
                         self.slack.chat_postMessage.call_args.kwargs["text"])
        self.assertIn("OUTCOME:woken_resumed", logs.output[-1])

    def test_a_live_session_or_a_codex_record_comes_before_a_claude_resume(self):
        self.claude_user = "UKIRK"
        self.live = mock.MagicMock(user_id="UKIRK", waking=False)
        self.start()
        self.assertNotIn("resume_claude", self.turns[-1][1]["review_notice"])
        self.live, self.codex_user = None, "UKIRK"
        self.start()
        self.assertNotIn("resume_claude", self.turns[-1][1]["review_notice"])

    def test_a_notice_filed_without_its_requester_never_resumes(self):
        self.codex_user = self.claude_user = "UKIRK"
        for entry in ({"user": ""}, {"user": None}):
            with self.subTest(entry=entry):
                self.start(**entry)
        self.ns["_start_review_notice"]({k: v for k, v in self.ENTRY.items() if k != "user"},
                                        {"user": "UPEER", "thread_ts": "7.1"})
        self.assertEqual(([], []), (self.turns, self.lookups))
        self.assertEqual(["ended P"] * 3, [call.kwargs["text"] for call in self.slack.chat_postMessage.call_args_list])

    def test_a_claude_resume_is_only_considered_in_a_work_room(self):
        self.claude_user = "UKIRK"
        self.ns["_notice_room"] = lambda channel, thread: False
        self.start()
        self.assertEqual([], self.turns)
        self.slack.chat_postMessage.assert_not_called()


class ClaudeNoticeUserTest(unittest.TestCase):
    """Who, and which recorded session, a notice may resume a quiet Claude thread as."""

    def setUp(self):
        self.record = {"session_id": "claude-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0}
        self.on_openai = False
        self.ns = load(use_openai_provider=lambda *args, **kwargs: self.on_openai)
        self.ns["_get_session_record"] = lambda thread: self.record
        self.ns["_get_openai_session_record"] = lambda thread: {}

    def resume(self, channel="D1", requested_at=90.0, requester="UKIRK"):
        with mock.patch.dict(os.environ, ENV, clear=True):
            return self.ns["_claude_notice_user"]("5.1", channel, requested_at, requester)

    def test_the_recorded_requester_in_the_same_channel_with_that_session(self):
        self.assertEqual(("UKIRK", "claude-1"), self.resume())

    def test_nothing_for_another_channel(self):
        self.assertEqual(("", ""), self.resume(channel="D2"))

    def test_nothing_when_the_session_has_not_run_since_the_request(self):
        self.assertEqual(("", ""), self.resume(requested_at=101.0))

    def test_nothing_when_the_record_names_someone_other_than_the_requester(self):
        self.assertEqual(("", ""), self.resume(requester="UOTHER"))
        self.assertEqual(("", ""), self.resume(requester=""))

    def test_nothing_for_an_unauthorized_person_even_as_the_requester(self):
        self.record = {**self.record, "user": "USTRANGER"}
        self.assertEqual(("", ""), self.resume(requester="USTRANGER"))

    def test_nothing_for_an_unrecorded_person_or_a_malformed_record(self):
        for change in ({"user": ""}, {"user": None}, {"saved_at": None}, {"channel": ""}):
            with self.subTest(change=change):
                self.record = {"session_id": "claude-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0,
                               **change}
                self.assertEqual(("", ""), self.resume())

    def test_nothing_when_authority_is_unconfigured(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(("", ""), self.ns["_claude_notice_user"]("5.1", "D1", 90.0, "UKIRK"))

    def test_nothing_for_an_old_record_or_none(self):
        # An old bare-id record reads as {} (ClaudeSessionRecordTest), which names no one.
        self.record = {}
        self.assertEqual(("", ""), self.resume())

    def test_nothing_when_the_thread_is_on_codex(self):
        self.on_openai = True
        self.assertEqual(("", ""), self.resume())


def _session_store(path):
    """The real Claude session store functions from bot.py, bound to ``path``."""
    names = ("_load_sessions", "_put_session_record", "_save_session", "_get_session", "_get_session_record")
    tree = ast.parse(BOT.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {
        "json": json, "time": time, "SESSION_FILE": path, "_session_file_lock": threading.Lock(),
        "MAX_SESSIONS": 200, "write_private_json": lambda target, value: target.write_text(json.dumps(value)),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), namespace)
    return namespace


class ClaudeSessionRecordTest(unittest.TestCase):
    """The harness records the thread's channel and person on each Claude turn; old bare ids still resume."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "sessions.json"
        self.store = _session_store(self.file)

    def save(self, user, channel="D1", session_id="claude-1"):
        self.store["_save_session"]("5.1", session_id, channel=channel, user_id=user)

    def test_a_turn_records_its_channel_person_and_time(self):
        before = time.time()
        self.save("UKIRK")
        record = self.store["_get_session_record"]("5.1")
        self.assertEqual(("claude-1", "D1", "UKIRK"), (record["session_id"], record["channel"], record["user"]))
        self.assertGreaterEqual(record["saved_at"], before)
        self.assertEqual("claude-1", self.store["_get_session"]("5.1"))

    def test_a_forwarded_reply_keeps_the_recorded_person(self):
        self.save("UKIRK")
        self.save(None, session_id="claude-2")
        record = self.store["_get_session_record"]("5.1")
        self.assertEqual(("claude-2", "UKIRK"), (record["session_id"], record["user"]))

    def test_a_forwarded_reply_into_another_room_or_over_an_old_record_records_no_one(self):
        self.save("UKIRK")
        self.save(None, channel="D2")
        self.assertEqual("", self.store["_get_session_record"]("5.1")["user"])
        self.file.write_text('{"5.1": "legacy-id"}')
        self.save(None)
        self.assertEqual("", self.store["_get_session_record"]("5.1")["user"])

    def test_an_old_bare_id_still_resumes_but_names_no_one(self):
        self.file.write_text('{"5.1": "legacy-id"}')
        self.assertEqual("legacy-id", self.store["_get_session"]("5.1"))
        self.assertEqual({}, self.store["_get_session_record"]("5.1"))

    def test_a_malformed_file_reads_as_empty(self):
        self.file.write_text("[1, 2]")
        self.assertIsNone(self.store["_get_session"]("5.1"))
        self.assertEqual({}, self.store["_get_session_record"]("5.1"))

    def test_a_normal_message_resumes_an_old_or_new_record(self):
        spawned = []
        ns = load(
            needs_eviction=lambda *args, **kwargs: False,
            LiveSession=lambda **kwargs: mock.MagicMock(**kwargs),
            _reader_loop=lambda session: None,
        )
        ns["_spawn_claude_process"] = lambda **kwargs: spawned.append(kwargs) or (mock.MagicMock(), mock.MagicMock())
        ns["_get_session"] = self.store["_get_session"]
        self.file.write_text('{"5.1": "legacy-id"}')
        ns["_get_or_create_live_session"]("5.1", "D1", user_id="UKIRK")
        ns["_live_sessions"].clear()
        self.save("UKIRK")
        ns["_get_or_create_live_session"]("5.1", "D1", user_id="UKIRK")
        self.assertEqual(["legacy-id", "claude-1"], [kwargs["session_id"] for kwargs in spawned])


class ClaudeNoticeResumeTest(unittest.TestCase):
    """A notice for a quiet Claude thread resumes its recorded session as the thread's person, or leaves the note."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.posts = []
        self.sent = []
        self.created = []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.session = FakeSession()
        self.session.user_id = "UKIRK"
        self.openai = False

        def create(thread_ts, channel, **kwargs):
            self.created.append(kwargs)
            return self.session

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"})),
            _send_to_claude=lambda session, text: self.sent.append(text),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _thread_uses_openai=lambda thread: self.openai,
            _get_openai_session=lambda thread: "codex-1" if self.openai else None,
            slack_client=self.slack,
            REVIEW_NOTICE_IDLE="ended {pr}",
            SESSIONS_FULL_REPLY="busy",
        )
        self.ns["_get_or_create_live_session"] = create

    def notice(self, resume=True):
        event = {"type": "review_notice", "user": "UPEER", "channel": "D1", "channel_type": "im",
                 "thread_ts": "5.1", "ts": "9.9", "text": f"read {PR}"}
        review_notice = {"pr": PR, "refused": "", "room_user": "UKIRK"}
        if resume:
            review_notice["resume_claude"] = "claude-1"
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event, review_notice=review_notice)

    def test_it_spawns_the_recorded_session_as_the_person_with_notice_authority(self):
        self.notice()
        self.assertEqual(1, len(self.created))
        self.assertEqual("UKIRK", self.created[0]["user_id"])
        self.assertFalse(self.created[0]["existing_only"])
        self.assertEqual("claude-1", self.created[0]["resume_session"])
        self.assertEqual("UKIRK", self.session.record_person)
        self.assertEqual(1, len(self.sent))
        payload = json.loads(self.sent[0].split("\n\n", 1)[-1].splitlines()[1])
        self.assertEqual("review_notice", payload["current_sender"]["authority"])
        self.assertEqual(PR, payload["review_notice_pr"])
        self.assertEqual([], self.posts)

    def test_without_the_resume_flag_a_quiet_thread_only_gets_the_note(self):
        self.notice(resume=False)
        self.assertEqual([], self.created)
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)

    def test_sessions_full_waits_for_a_slot_then_resumes(self):
        attempts = []

        def full_once(thread_ts, channel, **kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise self.ns["_SessionsFull"]()
            return self.session

        waited = []
        self.ns["_get_or_create_live_session"] = full_once
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: waited.append(thread) or True
        self.notice()
        self.assertEqual(["5.1"], waited)
        self.assertEqual(["claude-1", "claude-1"], [kwargs["resume_session"] for kwargs in attempts])
        self.assertEqual(1, len(self.sent))
        self.assertEqual([], self.posts, "neither the busy reply nor the note")

    def test_every_retry_waits_against_one_deadline(self):
        attempts, deadlines = [], []

        def full_twice(thread_ts, channel, **kwargs):
            attempts.append(kwargs)
            if len(attempts) < 3:
                raise self.ns["_SessionsFull"]()
            return self.session

        self.ns["_get_or_create_live_session"] = full_twice
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: deadlines.append(deadline) or True
        before = time.monotonic()
        self.notice()
        self.assertEqual(2, len(deadlines))
        self.assertEqual(deadlines[0], deadlines[1], "the deadline is set once, not per retry")
        self.assertLessEqual(deadlines[0], time.monotonic() + self.ns["NOTICE_SLOT_WAIT"])
        self.assertGreaterEqual(deadlines[0], before + self.ns["NOTICE_SLOT_WAIT"])

    def test_retries_post_the_admission_queue_note_at_most_once(self):
        attempts = []

        def full_twice(thread_ts, channel, **kwargs):
            attempts.append(kwargs)
            if len(attempts) < 3:
                raise self.ns["_SessionsFull"]()
            return self.session

        class FullAdmission:
            def acquire(self, on_queued=None):
                if on_queued is not None:
                    on_queued()
                return True

            def release(self):
                pass

        self.ns["_turn_admission"] = FullAdmission()
        self.ns["_post_queue_notice"] = mock.MagicMock()
        self.ns["_get_or_create_live_session"] = full_twice
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: True
        self.notice()
        self.assertEqual(3, len(attempts))
        self.assertEqual(1, self.ns["_post_queue_notice"].call_count)

    def test_a_config_change_during_the_wait_leaves_the_note(self):
        def full_once(*args, **kwargs):
            if not self.created:
                self.created.append(kwargs)
                raise self.ns["_SessionsFull"]()
            return self.session

        self.ns["_get_or_create_live_session"] = full_once
        peers = {"ids": frozenset({"UPEER"})}

        def wait(thread, deadline):
            peers["ids"] = frozenset()  # the operator removes the peer bot while the notice waits
            return True

        self.ns["_wait_for_work_slot"] = wait
        self.ns["peer_review_config"] = lambda config: mock.MagicMock(peer_bot_user_ids=peers["ids"])
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_config_changed", logs.output[-1])

    def test_sessions_full_past_the_deadline_leaves_the_note_not_the_busy_reply(self):
        def full(*args, **kwargs):
            raise self.ns["_SessionsFull"]()

        self.ns["_get_or_create_live_session"] = full
        self.ns["_wait_for_work_slot"] = lambda thread, deadline: False
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_full", logs.output[-1])

    def test_a_failed_spawn_leaves_the_note(self):
        def broken(*args, **kwargs):
            raise SafetyError("cannot start")

        self.ns["_get_or_create_live_session"] = broken
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_resume_failed", logs.output[-1])

    def test_a_resumed_process_that_dies_silently_leaves_the_note(self):
        self.session.proc.poll.return_value = 0
        self.ns["TurnReporter"] = lambda **kwargs: mock.MagicMock(noticed_no_reply=False, active=False)
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_resume_died", logs.output[-1])

    def test_another_persons_live_session_is_never_used(self):
        self.session.user_id = "UOTHER"
        self.ns["_live_sessions"]["5.1"] = self.session
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], self.created)
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_other_user", logs.output[-1])
        del self.ns["_live_sessions"]["5.1"]
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], self.sent, "a process found at spawn time is checked too")
        self.assertEqual([f"ended {PR}"] * 2, self.posts)
        self.assertIn("OUTCOME:idle_other_user", logs.output[-1])

    def test_a_record_that_changed_before_the_spawn_leaves_the_note(self):
        def changed(*args, **kwargs):
            raise self.ns["_NoLiveSession"]("record_changed")

        self.ns["_get_or_create_live_session"] = changed
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], self.sent)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_record_changed", logs.output[-1])

    def test_a_resumed_process_that_exits_at_startup_leaves_the_note(self):
        def gone(session, text):
            raise BrokenPipeError("process exited")

        self.ns["_send_to_claude"] = gone
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_resume_failed", logs.output[-1])

    def test_a_failure_after_a_reply_posted_is_reported_as_usual(self):
        def replied_then_failed(session, text):
            session._on_text("partial")
            raise OSError("pipe")

        self.ns["_send_to_claude"] = replied_then_failed
        self.ns["post_response"] = lambda channel, text, thread_ts=None: self.posts.append(text)
        self.notice()
        self.assertEqual(["partial", "Something went wrong: pipe"], self.posts)

    def test_a_thread_now_on_codex_is_not_resumed_there(self):
        self.openai = True
        runs = []
        self.ns["_run_openai_fallback"] = lambda **kwargs: runs.append(kwargs)
        with self.assertLogs("test-review-turn-audit", level="INFO") as logs:
            self.notice()
        self.assertEqual([], runs)
        self.assertEqual([], self.created)
        self.assertEqual([f"ended {PR}"], self.posts)
        self.assertIn("OUTCOME:idle_moved_to_codex", logs.output[-1])


class TurnPersonTest(unittest.TestCase):
    """Each Claude turn sets whom its saves record: its person, or no one new for a forwarded reply."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.session = FakeSession()
        self.session.user_id = "UKIRK"
        self.recorded = []
        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=lambda session, text: self.recorded.append(session.record_person),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session

    def direct(self):
        event = {"user": "UKIRK", "channel": "D1", "channel_type": "im", "thread_ts": "5.1", "ts": "6.1",
                 "text": "carry on"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)

    def forwarded(self):
        self.ns["_reply_routes"].claim.return_value = mock.MagicMock(
            status="routed", route={"thread": "5.1", "channel": "D1"})
        event = {"user": "UKIRK", "channel": "DAPPROVER", "channel_type": "im", "thread_ts": "8.1", "ts": "8.2",
                 "text": "approved"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)
        self.ns["_reply_routes"].claim.return_value = mock.MagicMock(status="none")

    def test_a_forwarded_spawn_then_a_direct_turn_records_the_person(self):
        self.forwarded()
        self.direct()
        self.assertEqual([None, "UKIRK"], self.recorded)

    def test_a_direct_turn_then_a_forwarded_turn_keeps_the_person(self):
        self.direct()
        self.forwarded()
        self.assertEqual(["UKIRK", None], self.recorded)


class IdleCleanupRecordTest(unittest.TestCase):
    """The idle sweep never makes a record look fresher or undoes a CLI registration."""

    class Stop(Exception):
        pass

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "sessions.json"
        self.store = _session_store(self.file)
        sleeps = iter([None])

        def sleep(seconds):
            if next(sleeps, "stop") == "stop":
                raise self.Stop()

        clock = mock.MagicMock(sleep=sleep, time=lambda: 10_000.0)
        self.ns = load(time=clock, IDLE_TIMEOUT=60)
        for name in ("_get_session", "_get_session_record", "_save_session"):
            self.ns[name] = self.store[name]
        session = FakeSession()
        session.channel, session.user_id, session.session_id, session.last_activity = "D1", "UKIRK", "claude-1", 0
        session.record_person = "UKIRK"
        self.ns["_live_sessions"]["5.1"] = session
        self.ns["_cleanup_idle_sessions"] = self.compile_cleanup()

    def compile_cleanup(self):
        tree = ast.parse(BOT.read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_cleanup_idle_sessions")
        for name in _globals_used([node]) - set(self.ns):
            self.ns[name] = mock.MagicMock(name=name)
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(BOT), "exec"), self.ns)
        return self.ns["_cleanup_idle_sessions"]

    def sweep(self):
        with self.assertRaises(self.Stop):
            self.ns["_cleanup_idle_sessions"]()
        self.assertNotIn("5.1", self.ns["_live_sessions"])
        return json.loads(self.file.read_text())["5.1"] if self.file.exists() else None

    def write(self, record):
        self.file.write_text(json.dumps({"5.1": record}))

    def test_a_current_record_keeps_its_time(self):
        self.write({"session_id": "claude-1", "channel": "D1", "user": "UKIRK", "saved_at": 50.0})
        self.assertEqual(50.0, self.sweep()["saved_at"])

    def test_a_cli_registration_is_never_overwritten(self):
        self.write({"session_id": "cli-1", "channel": "D1", "user": "", "saved_at": 50.0})
        self.assertEqual({"session_id": "cli-1", "channel": "D1", "user": "", "saved_at": 50.0}, self.sweep())

    def test_a_lost_record_is_restored_but_never_looks_fresh(self):
        record = self.sweep()
        self.assertEqual(("claude-1", "UKIRK", 0.0), (record["session_id"], record["user"], record["saved_at"]))

    def test_a_bare_id_is_restored_with_no_fresh_time(self):
        self.write("legacy-id")
        record = self.sweep()
        self.assertEqual(("claude-1", "UKIRK", 0.0), (record["session_id"], record["user"], record["saved_at"]))


class CodexNoticeUserTest(unittest.TestCase):
    """Who a notice may resume a Codex fallback thread as."""

    def setUp(self):
        self.record = {"session_id": "codex-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0}
        self.on_openai = True
        self.ns = load(use_openai_provider=lambda *args, **kwargs: self.on_openai)
        # Compiled from bot.py by load(), so replaced afterwards.
        self.ns["_get_openai_session_record"] = lambda thread: self.record

    def user(self, channel="D1", requested_at=90.0, requester="UKIRK"):
        with mock.patch.dict(os.environ, ENV, clear=True):
            return self.ns["_codex_notice_user"]("5.1", channel, requested_at, requester)

    def test_the_recorded_authorized_person_in_the_same_channel(self):
        self.assertEqual("UKIRK", self.user())

    def test_nothing_without_a_codex_session_or_off_the_fallback(self):
        self.record = {}
        self.assertEqual("", self.user())
        self.record, self.on_openai = {"session_id": "codex-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0}, False
        self.assertEqual("", self.user())

    def test_nothing_for_another_channel_an_unrecorded_or_unauthorized_person(self):
        self.assertEqual("", self.user(channel="D2"))
        for change in ({"user": ""}, {"channel": ""}, {"saved_at": None}):
            with self.subTest(change=change):
                self.record = {"session_id": "codex-1", "channel": "D1", "user": "UKIRK", "saved_at": 100.0, **change}
                self.assertEqual("", self.user())
        self.record = {"session_id": "codex-1", "channel": "D1", "user": "USTRANGER", "saved_at": 100.0}
        self.assertEqual("", self.user(requester="USTRANGER"))

    def test_nothing_when_the_record_names_someone_other_than_the_requester(self):
        self.assertEqual("", self.user(requester="UOTHER"))
        self.assertEqual("", self.user(requester=""))

    def test_nothing_when_the_session_has_not_run_since_the_request(self):
        # A requesting turn that names another thread finds no Codex turn there after its request.
        self.assertEqual("", self.user(requested_at=101.0))

    def test_a_run_resumes_only_the_recorded_session_as_its_person(self):
        resumes = self.ns["_codex_resumes_as"]
        self.assertTrue(resumes("5.1", "D1", "UKIRK", "codex-1"))
        self.assertFalse(resumes("5.1", "D1", "UKIRK", None))
        self.assertFalse(resumes("5.1", "D1", "UKIRK", "codex-2"))
        self.assertFalse(resumes("5.1", "D1", "UOTHER", "codex-1"))
        self.assertFalse(resumes("5.1", "D2", "UKIRK", "codex-1"))


class CodexSessionRecordTest(unittest.TestCase):
    """The harness records the thread's person on each Codex turn, except a forwarded reply."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / "openai-sessions.json"
        self.ns = load(
            OPENAI_SESSION_FILE=self.file, _session_file_lock=threading.Lock(), MAX_SESSIONS=200,
            write_private_json=lambda path, value: path.write_text(json.dumps(value)),
        )

    def save(self, user, channel="D1"):
        self.ns["_save_openai_session"]("5.1", "codex-1", Path(self.temp.name), channel=channel, user_id=user)

    def test_a_forwarded_reply_keeps_the_recorded_person(self):
        self.save("UKIRK")
        self.save(None)
        record = self.ns["_get_openai_session_record"]("5.1")
        self.assertEqual("UKIRK", record["user"])
        self.assertIsInstance(record["saved_at"], float)

    def test_a_forwarded_reply_into_another_room_records_no_one(self):
        self.save("UKIRK")
        self.save(None, channel="D2")
        self.assertEqual("", self.ns["_get_openai_session_record"]("5.1")["user"])

    def test_a_malformed_file_reads_as_empty(self):
        self.file.write_text("[1, 2]")
        self.assertEqual({}, self.ns["_get_openai_session_record"]("5.1"))
        self.file.write_text('{"5.1": "legacy-id"}')
        self.assertEqual({}, self.ns["_get_openai_session_record"]("5.1"))


class CodexNoticeTurnTest(unittest.TestCase):
    """A notice turn on the Codex fallback: the peer bot speaks, the person's identity runs it."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.runs = []
        self.posts = []
        self.session = "codex-1"
        slack = mock.MagicMock()
        slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])

        def run(**kwargs):
            self.runs.append(kwargs)
            return "codex-1", mock.MagicMock()

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"})),
            use_openai_provider=lambda *args, **kwargs: True,
            _thread_uses_openai=lambda thread: True,
            _get_openai_session=lambda thread: self.session,
            _run_openai_fallback=run,
            _take_handoff=lambda *args, **kwargs: None,
            slack_client=slack,
            REVIEW_NOTICE_IDLE="ended {pr}",
        )

    def notice(self):
        event = {"type": "review_notice", "user": "UPEER", "channel": "D1", "channel_type": "im",
                 "thread_ts": "5.1", "ts": "9.9", "text": f"read {PR}"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](
                event, review_notice={"pr": PR, "refused": "", "room_user": "UKIRK"},
            )

    def test_it_resumes_the_codex_session_as_the_person_with_peer_authority(self):
        self.notice()
        self.assertEqual(1, len(self.runs))
        self.assertEqual("UKIRK", self.runs[0]["user_id"])
        self.assertTrue(self.runs[0]["resume_only"])
        payload = json.loads(self.runs[0]["prompt"].split("\n\n", 1)[-1].splitlines()[1])
        self.assertEqual("review_notice", payload["current_sender"]["authority"])
        self.assertEqual(PR, payload["review_notice_pr"])

    def test_a_refused_resume_leaves_the_note(self):
        def refuse(**kwargs):
            self.runs.append(kwargs)
            raise self.ns["_NoLiveSession"]()

        self.ns["_run_openai_fallback"] = refuse
        self.notice()
        self.assertEqual([f"ended {PR}"], self.posts)

    def test_it_never_starts_a_codex_session(self):
        self.session = None
        self.notice()
        self.assertEqual([], self.runs)
        self.assertEqual([f"ended {PR}"], self.posts)


class OneProviderPerThreadTest(unittest.TestCase):
    """A Claude work turn never runs beside the thread's Codex turn; a message that finds one waits, then reroutes."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.slack = mock.MagicMock()
        self.posts = []
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.lock = threading.Lock()
        self.state = {"codex_running": False, "openai": False}
        self.sent = []
        self.runs = []
        self.waits = []
        self.session = FakeSession()

        def send(session, text):
            self.sent.append((text, self.lock.locked()))

        def wait(thread_ts, queue_notice):
            self.waits.append(thread_ts)
            self.state["codex_running"] = False

        def run(**kwargs):
            self.runs.append(kwargs)
            return "codex-1", mock.MagicMock()

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=send,
            slack_client=self.slack,
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _openai_turn_lock=lambda thread: self.lock,
            _thread_turn_running=lambda thread: self.state["codex_running"] or self.lock.locked(),
            _wait_for_thread_turn=wait,
            use_openai_provider=lambda *args, **kwargs: self.state["openai"],
            _thread_uses_openai=lambda thread: self.state["openai"],
            _run_openai_fallback=run,
            REVIEW_NOTICE_IDLE="ended {pr}",
        )
        self.ns["_get_or_create_live_session"] = lambda *args, **kwargs: self.session

    def message(self, **kwargs):
        event = {"user": "UKIRK", "channel": "DKIRK", "channel_type": "im", "thread_ts": "5.1", "ts": "6.1",
                 "text": "carry on"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event, **kwargs)

    def test_a_message_during_a_codex_turn_waits_then_runs_on_claude(self):
        self.state["codex_running"] = True
        self.message()
        self.assertEqual(["5.1"], self.waits)
        self.assertEqual(1, len(self.sent))
        self.assertEqual([], self.runs)

    def test_a_claude_turn_holds_the_thread_lock_while_it_runs_and_releases_it(self):
        self.message()
        self.assertEqual([True], [held for _, held in self.sent])
        self.assertFalse(self.lock.locked())

    def test_a_queued_codex_turn_reroutes_when_the_thread_moved_to_claude(self):
        answers = iter([True, False, False, False])
        self.ns["_thread_uses_openai"] = lambda thread: next(answers)
        self.message()
        self.assertEqual([], self.runs)
        self.assertEqual(1, len(self.sent))
        self.assertFalse(self.lock.locked())

    def test_a_claude_message_queued_for_a_slot_reroutes_when_the_thread_moved_to_codex(self):
        answers = iter([False, True, True, True])
        self.ns["_thread_uses_openai"] = lambda thread: next(answers)
        admission = mock.MagicMock()
        self.ns["_turn_admission"] = admission
        self.message()
        self.assertEqual([], self.sent)
        self.assertEqual(1, len(self.runs))
        self.assertFalse(self.lock.locked())
        # The slot it waited for is given back before it waits for the thread.
        self.assertEqual(1, admission.acquire.call_count)
        self.assertEqual(1, admission.release.call_count)

    def test_a_provider_lookup_error_never_leaks_the_thread_lock(self):
        def broken(thread):
            if self.lock.locked():
                raise OSError("state file unreadable")
            return False

        self.ns["_thread_uses_openai"] = broken
        self.message()
        self.assertFalse(self.lock.locked())
        self.assertEqual([], self.sent)

    def notice_setup(self):
        self.session.channel = "DKIRK"
        self.session.review = False
        self.session.waking = 1  # the pin _start_review_notice takes; its runner, not the turn, releases it
        self.ns["_live_sessions"]["5.1"] = self.session
        self.ns["peer_review_config"] = lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"}))

    def notice(self):
        event = {"type": "review_notice", "user": "UPEER", "channel": "DKIRK", "channel_type": "im",
                 "thread_ts": "5.1", "ts": "9.9", "text": f"read {PR}"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event, review_notice={"pr": PR, "refused": "", "room_user": "UKIRK"})

    def test_a_notice_waits_for_the_codex_turn_then_wakes_its_session(self):
        self.notice_setup()
        self.state["codex_running"] = True
        self.notice()
        self.assertEqual(["5.1"], self.waits)
        self.assertEqual(1, len(self.sent))
        self.assertEqual(1, self.session.waking, "the turn leaves the runner's pin alone")

    def test_a_notice_wakes_only_the_session_it_was_sent_to(self):
        self.notice_setup()
        self.state["codex_running"] = True
        other = FakeSession()
        other.channel, other.review, other.waking = "DKIRK", False, False

        def replaced(thread_ts, queue_notice):
            self.waits.append(thread_ts)
            self.assertTrue(self.session.waking)
            self.ns["_live_sessions"]["5.1"] = other
            self.state["codex_running"] = False

        self.ns["_wait_for_thread_turn"] = replaced
        self.notice()
        self.assertEqual([], self.sent)
        self.assertEqual(1, self.session.waking, "the turn leaves the runner's pin alone")
        self.assertEqual([f"ended {PR}"], self.posts)

    def test_a_notice_never_moves_provider_while_it_waits(self):
        self.notice_setup()
        self.state["codex_running"] = True

        def switched(thread_ts, queue_notice):
            self.waits.append(thread_ts)
            self.state["codex_running"] = False
            self.state["openai"] = True

        self.ns["_wait_for_thread_turn"] = switched
        self.notice()
        self.assertEqual([], self.sent)
        self.assertEqual([], self.runs)
        self.assertEqual(1, self.session.waking, "the turn leaves the runner's pin alone")
        self.assertEqual([f"ended {PR}"], self.posts)

    def test_a_limit_replay_inside_a_claude_turn_reuses_the_held_lock(self):
        class NoReentry:
            def __init__(self):
                self.inner = threading.Lock()

            def acquire(self, blocking=True):
                if blocking and self.inner.locked():
                    raise AssertionError("the thread lock was taken twice")
                return self.inner.acquire(blocking)

            def release(self):
                self.inner.release()

            def locked(self):
                return self.inner.locked()

            __enter__ = lambda self: self.acquire()
            __exit__ = lambda self, *exc: self.release()

        self.lock = NoReentry()
        self.ns["_openai_turn_lock"] = lambda thread: self.lock
        self.session.limit_notices = set()

        def limited(session, text):
            session.limit_notices.add("limit")
            session._on_text("limit")

        self.ns["_send_to_claude"] = limited
        self.ns["_enter_limit_pause"] = lambda text: None
        self.ns["_fetch_thread_context"] = lambda *args: None
        self.message()
        self.assertEqual(1, len(self.runs))
        self.assertFalse(self.lock.locked())

if __name__ == "__main__":
    unittest.main()


class NoticeRoomTest(unittest.TestCase):
    """A hand-back may land in a configured work room, or in a default-served thread the agent works in."""

    def setUp(self):
        tree = ast.parse(BOT.read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_notice_room")
        self.config = {"channels": {"CWORK": {"name": "#work"}, "CREV": {"review_only": True}, "CBAD": "x"}}
        self.known = []
        self.ns = {
            "_load_model_config": lambda: self.config,
            "_known_default_thread": lambda channel, thread, kind: self.known.append((channel, thread, kind)) or thread == "1.0",
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(BOT), "exec"), self.ns)

    def test_a_listed_work_room_is_a_notice_room(self):
        self.assertTrue(self.ns["_notice_room"]("CWORK", "9.0"))
        self.assertEqual([], self.known)

    def test_a_listed_review_or_malformed_room_never_is(self):
        self.assertFalse(self.ns["_notice_room"]("CREV", "1.0"))
        self.assertFalse(self.ns["_notice_room"]("CBAD", "1.0"))
        self.assertEqual([], self.known, "a listed room never falls through to the default entry")

    def test_a_default_served_room_needs_a_thread_the_agent_works_in(self):
        self.assertTrue(self.ns["_notice_room"]("CENG", "1.0"))
        self.assertFalse(self.ns["_notice_room"]("CENG", "2.0"))
        self.assertEqual([("CENG", "1.0", "channel"), ("CENG", "2.0", "channel")], self.known)



class QuickLaneRoutingTest(unittest.TestCase):
    """A person's message answered by the quick lane never reaches a work session; a hand-off queues for one."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.posts, self.sent, self.created, self.quick, self.waits = [], [], [], [], []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.session = FakeSession()
        self.session.user_id = "UKIRK"
        self.outcome = "answered"
        self.queue_states = []
        self.existing_session = None

        def create(thread_ts, channel, **kwargs):
            self.created.append(kwargs)
            return self.session

        def wait(thread, deadline, cancelled, front):
            self.waits.append(front)
            return self.queue_states.pop(0)

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            _send_to_claude=lambda session, text: self.sent.append(text),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _thread_uses_openai=lambda thread: False,
            _get_openai_session=lambda thread: None,
            _get_session=lambda thread: self.existing_session,
            slack_client=self.slack,
            SESSIONS_FULL_REPLY="busy",
            QUEUED_WORK_NOTE="queued",
            QUEUED_WORK_EXPIRED="expired",
            QUEUED_WORK_MAX=8,
            _work_queue=[],
            _work_queue_lock=threading.Lock(),
            _quick_cancels={},
            _register_quick_cancel=lambda thread, cancel, add: None,
            needs_relevance_prefix=lambda **kwargs: False,
            relevance_prefix=lambda name, bot, **kwargs: "RELEVANCE\n",
            _queued_work_still_admitted=lambda user, channel, policy: True,
            _wait_in_work_queue=wait,
        )
        self.ns["_get_or_create_live_session"] = create
        self.ns["_quick_lane_for"] = lambda *args, **kwargs: "lane"
        self.ns["_run_quick_turn"] = lambda **kwargs: self.quick.append(kwargs) or self.outcome

    def message(self, channel="D1", channel_type="im", event_type="message"):
        event = {"type": event_type, "user": "UKIRK", "channel": channel, "channel_type": channel_type,
                 "thread_ts": "5.1", "ts": "5.1", "text": "what are you working on?"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event)

    def test_an_answered_question_never_touches_a_work_session(self):
        self.message()
        self.assertEqual(1, len(self.quick))
        self.assertEqual(("UKIRK", "lane"), (self.quick[0]["user_id"], self.quick[0]["lane"]))
        self.assertIn("CARGO_CHIEF_AUTHORITY_ENVELOPE", self.quick[0]["prompt"])
        self.assertNotIn("RELEVANCE", self.quick[0]["prompt"], "a DM is always addressed to the agent")
        self.assertEqual(([], []), (self.created, self.sent))
        self.assertEqual({}, self.ns["_quick_cancels"], "the stop hook is removed after the turn")

    def test_an_unmentioned_channel_message_carries_the_relevance_rule_and_gets_no_lookups(self):
        self.message(channel="C1", channel_type="channel")
        self.assertTrue(self.quick[0]["prompt"].startswith("RELEVANCE"))
        self.assertFalse(self.quick[0]["lookups"], "a message that may not be for the agent costs no API calls")
        self.quick.clear()
        self.message(channel="C1", channel_type="channel", event_type="app_mention")
        self.assertFalse(self.quick[0]["prompt"].startswith("RELEVANCE"))
        self.assertTrue(self.quick[0]["lookups"])

    def test_a_skip_is_silent_in_a_new_thread(self):
        self.outcome = "skipped"
        self.message()
        self.assertEqual(([], [], []), (self.created, self.sent, self.posts))

    def test_a_skip_in_a_thread_with_a_session_goes_to_that_session(self):
        self.outcome = "skipped"
        self.existing_session = {"session_id": "claude-1"}
        self.message()
        self.assertEqual(1, len(self.sent), "the thread's own session decides what to ignore")

    def test_a_stopped_quick_turn_ends_the_message(self):
        self.outcome = "stopped"
        self.message()
        self.assertEqual(([], []), (self.created, self.sent))

    def test_a_hand_off_goes_to_a_work_session(self):
        self.outcome = "handoff"
        self.message()
        self.assertEqual(1, len(self.created))
        self.assertEqual(1, len(self.sent))

    def full_until(self, attempts_needed):
        attempts = []

        def full(thread_ts, channel, **kwargs):
            attempts.append(kwargs)
            if len(attempts) < attempts_needed:
                raise self.ns["_SessionsFull"]()
            return self.session

        self.ns["_get_or_create_live_session"] = full
        return attempts

    def test_a_hand_off_with_every_session_busy_queues_once_and_retries_at_the_front(self):
        self.outcome = "handoff"
        self.full_until(3)
        self.queue_states = ["ready", "ready"]
        self.message()
        self.assertEqual([False, True], self.waits, "a lost race goes back in at the front")
        self.assertEqual(["queued"], self.posts)
        self.assertEqual(1, len(self.sent))

    def test_queued_work_past_the_deadline_says_so_and_a_stop_is_silent(self):
        self.outcome = "handoff"
        self.full_until(99)
        self.queue_states = ["expired"]
        self.message()
        self.assertEqual(["queued", "expired"], self.posts)
        self.posts.clear()
        self.queue_states = ["cancelled"]
        self.message()
        self.assertEqual(["queued"], self.posts)
        self.assertEqual([], self.sent)

    def test_a_stop_after_the_quick_turn_still_drops_the_message(self):
        def answer_then_stopped(**kwargs):
            kwargs["cancelled"].set()
            return "handoff"

        self.ns["_run_quick_turn"] = answer_then_stopped
        self.message()
        self.assertEqual(([], []), (self.created, self.sent))

    def test_a_queue_that_filled_while_noting_gets_the_busy_reply(self):
        self.outcome = "handoff"
        self.full_until(99)
        self.queue_states = ["full"]
        self.message()
        self.assertEqual(["queued", "busy"], self.posts)
        self.assertEqual([], self.sent)

    def test_a_full_queue_gets_the_busy_reply(self):
        self.outcome = "handoff"
        self.full_until(99)
        self.ns["_work_queue"].extend(object() for _ in range(8))
        self.message()
        self.assertEqual(["busy"], self.posts)
        self.assertEqual([], self.waits)

    def test_queued_work_whose_room_changed_is_dropped(self):
        self.outcome = "handoff"
        attempts = self.full_until(2)
        self.queue_states = ["ready"]
        self.ns["_queued_work_still_admitted"] = lambda user, channel, policy: False
        self.message()
        self.assertEqual(1, len(attempts))
        self.assertEqual([], self.sent)

    def test_without_the_quick_lane_a_full_house_still_gets_the_busy_reply(self):
        self.ns["_quick_lane_for"] = lambda *args, **kwargs: None
        self.full_until(99)
        self.message()
        self.assertEqual([], self.quick)
        self.assertEqual(["busy"], self.posts)


class PeerTurnRoutingTest(unittest.TestCase):
    """A peer agent's mention reaches only this thread's live Claude session, as its person, with no authority."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.posts, self.sent, self.created = [], [], []
        self.slack = mock.MagicMock()
        self.slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.session = FakeSession()
        self.session.user_id = "UKIRK"
        self.openai = False

        def existing(thread_ts, channel, **kwargs):
            self.created.append(kwargs)
            return self.session

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"})),
            _send_to_claude=lambda session, text: self.sent.append(text),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _thread_uses_openai=lambda thread: self.openai,
            _get_openai_session=lambda thread: None,
            slack_client=self.slack,
        )
        self.ns["_get_or_create_live_session"] = existing

    def peer(self, user="UPEER"):
        event = {"type": "app_mention", "user": user, "channel": "C1", "channel_type": "channel",
                 "thread_ts": "5.1", "ts": "5.9", "text": "<@UME> I am done with booking-agent dev"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](event, peer_turn={"room_user": "UKIRK"})

    def test_it_reaches_the_live_session_as_its_person_with_peer_authority(self):
        self.peer()
        self.assertEqual(1, len(self.created))
        self.assertTrue(self.created[0]["existing_only"], "a peer never spawns a session")
        self.assertEqual("UKIRK", self.created[0]["user_id"])
        self.assertEqual(1, len(self.sent))
        sender = json.loads(self.sent[0].split("[CARGO_CHIEF_AUTHORITY_ENVELOPE v1]\n")[1].split("\n")[0])["current_sender"]
        self.assertEqual(("UPEER", "peer_agent", False), (sender["slack_user_id"], sender["authority"], sender["named_approver"]))

    def test_only_a_listed_peer_bot_is_admitted(self):
        self.peer(user="USTRANGER")
        self.assertEqual(([], []), (self.created, self.sent))

    def test_a_codex_thread_is_not_woken(self):
        self.openai = True
        self.peer()
        self.assertEqual(([], []), (self.created, self.sent))

    def test_a_session_that_closed_meanwhile_is_left_quietly(self):
        def gone(thread_ts, channel, **kwargs):
            raise self.ns["_NoLiveSession"]()

        self.ns["_get_or_create_live_session"] = gone
        self.peer()
        self.assertEqual(([], []), (self.posts, self.sent))


class PeerTurnWaitsForIdleTest(unittest.TestCase):
    """A peer's message to a busy session waits for the thread's turn, then runs as its own turn."""

    def test_it_waits_once_then_runs_without_steering(self):
        room = Room(review_only=False)
        self.addCleanup(room.close)
        session = FakeSession(locked=True)
        session.user_id = "UKIRK"
        thread_lock = threading.Lock()
        thread_lock.acquire()
        sent, waits, queued = [], [], []

        def wait(thread_ts, queue_notice):
            waits.append(queue_notice)
            session.turn_lock.release()
            thread_lock.release()

        ns = load(
            resolve_room_policy=lambda config, channel, user: room.policy,
            peer_review_config=lambda config: mock.MagicMock(peer_bot_user_ids=frozenset({"UPEER"})),
            _send_to_claude=lambda s, text: sent.append((text, s.turn_lock.locked())),
            wait_for_turn_completion=lambda *args, **kwargs: True,
            _take_handoff=lambda *args, **kwargs: None,
            _openai_turn_lock=lambda thread: thread_lock,
            _thread_turn_running=lambda thread: thread_lock.locked(),
            _wait_for_thread_turn=wait,
            _thread_uses_openai=lambda thread: False,
            slack_client=mock.MagicMock(),
        )
        ns["_get_or_create_live_session"] = lambda *args, **kwargs: session
        event = {"type": "app_mention", "user": "UPEER", "channel": "C1", "channel_type": "channel",
                 "thread_ts": "5.1", "ts": "5.9", "text": "<@UME> done with dev"}
        with mock.patch.dict(os.environ, ENV, clear=True):
            ns["process_message_async"](event, peer_turn={"room_user": "UKIRK"})
        self.assertEqual([None], waits, "one silent wait")
        self.assertEqual(1, len(sent))
        self.assertTrue(sent[0][1], "it ran inside its own turn, not steered into the person's")
        self.assertFalse(thread_lock.locked())
