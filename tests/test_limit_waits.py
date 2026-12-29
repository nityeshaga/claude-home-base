"""Work neither provider could run: why it failed, and starting it again when Claude's usage limit resets."""

import ast
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parents[1]))

from cargo_chief_safety import AuthorityPolicy, build_authority_envelope
from limit_waits import MAX_WAIT_SECONDS, LimitWaitStore, message_id
from openai_fallback import (
    CodexTurnResult, fallback_error_kind, fallback_error_reason, limit_reset_epoch, parse_codex_events,
    provider_error_reason,
)
from provider_control import use_openai_provider
from test_review_turn import BOT, ENV, FakeSession, Room, _globals_used, load


def event(ts="5.1", *, text="build it", user="UKIRK", **extra):
    return {"type": "message", "user": user, "channel": "D1", "channel_type": "im", "thread_ts": "5.1",
            "ts": ts, "text": text, **extra}


def functions(*names, **overrides):
    nodes = [node for node in ast.parse(BOT.read_text(encoding="utf-8")).body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {name: mock.MagicMock(name=name) for name in _globals_used(nodes)}
    namespace["message_id"] = message_id
    namespace.update({"time": time, "threading": threading}, **overrides)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), namespace)
    return namespace


class StoreCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "limit-waits.json"
        self.now = 1000.0
        self.store = LimitWaitStore(self.path, clock=lambda: self.now)

    def save(self, *args, not_before=2000.0, **kwargs):
        self.store.add(event(*args, **kwargs), not_before=not_before, stopped_at="10:00")


class LimitWaitStoreTest(StoreCase):
    def test_work_is_due_after_the_reset_and_survives_a_restart(self):
        self.save(blocks=["dropped"])
        self.assertEqual(([], []), self.store.due())
        self.now = 2000.0
        reopened = LimitWaitStore(self.path, clock=lambda: self.now)
        [entry], expired = reopened.due()
        self.assertEqual(("build it", "10:00", []), (entry["event"]["text"], entry["stopped_at"], expired))
        self.assertNotIn("blocks", entry["event"])
        self.assertEqual(0o600, stat.S_IMODE(self.path.stat().st_mode))

    def test_two_clicks_on_one_message_are_both_kept_and_a_repeat_delivery_is_not(self):
        self.save("5.1", text="first", client_msg_id="b1:1")
        self.save("5.1", text="second", client_msg_id="b1:2")
        self.save("5.1", text="second", client_msg_id="b1:2")
        self.store = LimitWaitStore(self.path, clock=lambda: 3000.0)
        self.save("5.1", text="first", client_msg_id="b1:1")
        [entry], _ = self.store.due()
        self.assertEqual("first\n\nsecond", entry["event"]["text"])
        self.assertTrue(self.store.has("5.1", message="b1:1"))

    def test_a_persons_messages_are_kept_together_and_another_persons_apart(self):
        self.save("5.1", text="first", files=[{"id": "F1"}])
        self.save("5.2", text="second", files=[{"id": "F2"}])
        self.save("5.3", text="other", user="UANN")
        self.now = 3000.0
        due, _ = self.store.due()
        self.assertEqual({"UKIRK": ("first\n\nsecond", 2), "UANN": ("other", 0)}, {
            entry["event"]["user"]: (entry["event"]["text"], len(entry["event"].get("files", ()))) for entry in due
        })
        self.assertTrue(self.store.remove("5.1", user="UANN"))
        self.assertFalse(self.store.remove("5.1", message="9.9"))
        self.assertTrue(self.store.has("5.1", message="5.2"))
        self.assertTrue(self.store.remove("5.1"))
        self.assertEqual({}, json.loads(self.path.read_text()))

    def test_work_waiting_over_a_week_expires(self):
        self.save()
        self.now += MAX_WAIT_SECONDS + 1
        due, [expired] = self.store.due()
        self.assertEqual(([], "5.1"), (due, expired["event"]["ts"]))

    def test_an_unreadable_file_is_set_aside(self):
        self.path.write_text("{not json")
        self.save()
        self.assertEqual(1, len(list(self.path.parent.glob("*.corrupt-*"))))
        self.assertEqual(1, len(json.loads(self.path.read_text())))

    def test_joined_work_keeps_what_marks_it_as_not_the_persons_words(self):
        self.store.add(event("5.1", text="brief"), not_before=1.0, stopped_at="10:00", handoff_from="4.1", note=True)
        self.store.add(event("5.2", text="and this"), not_before=1.0, stopped_at="10:05")
        [entry], _ = self.store.due()
        self.assertEqual(("4.1", True, "brief\n\nand this"),
                         (entry["handoff_from"], entry["note"], entry["event"]["text"]))

    def test_a_message_sent_again_after_a_restart_keeps_the_messages_joined_to_it(self):
        self.save("5.1", text="first")
        self.save("5.2", text="second")
        for ts in ("5.1", "5.2"):
            LimitWaitStore(self.path).add(event(ts, text="again"), not_before=9.0, stopped_at="11:00")
            [entry] = json.loads(self.path.read_text()).values()
            self.assertEqual(("first\n\nsecond", ["5.1"]), (entry["event"]["text"], entry["joined"]))

    def test_a_failed_write_never_leaves_removed_work_to_start(self):
        self.save()
        with mock.patch("review_requests.os.replace", side_effect=OSError("disk")), self.assertLogs("limit_waits"):
            self.assertTrue(self.store.remove("5.1"))
        self.now = 3000.0
        self.assertEqual(([], []), self.store.due())
        self.assertEqual({}, json.loads(self.path.read_text()), "written again, so a restart does not revive it")


class ErrorReasonTest(unittest.TestCase):
    def test_a_structured_error_is_quoted_with_its_status(self):
        detail = json.dumps({"type": "error", "status": 400, "error": {
            "type": "invalid_request_error", "message": "The 'gpt-6-sol' model requires a newer version of Codex."}})
        self.assertEqual("The 'gpt-6-sol' model requires a newer version of Codex (HTTP 400)", provider_error_reason(detail))

    def test_a_nested_error_event_keeps_its_message_and_status(self):
        line = json.dumps({"type": "error", "status": 400, "error": {"type": "invalid_request_error", "message": "Upgrade Codex"}})
        self.assertEqual("Upgrade Codex (HTTP 400)", parse_codex_events([line]).reason)

    def test_credentials_links_and_mentions_never_get_through(self):
        detail = {"error": {"code": "x", "message": "key sk-abc123 for a@b.co at https://x.test/y <!channel> " + "A" * 40}}
        reason = provider_error_reason(detail)
        for leaked in ("sk-abc123", "a@b.co", "https://", "<", "A" * 40):
            self.assertNotIn(leaked, reason)

    def test_a_link_or_mention_cannot_be_rebuilt_by_the_slack_formatter(self):
        reason = provider_error_reason({"error": {"type": "x", "message": "see [team](!channel) or [x](evil.test/a) now"}})
        self.assertFalse(set("[]()!<>") & set(reason), reason)

    def test_json_inside_free_text_is_not_a_provider_error(self):
        for text in ('stream error near {"type":"x","message":"customer Acme"} tail', '{"type":"x","message":"customer Acme"}',
                     'near {"error":{"type":"x","message":"customer Acme"}} tail'):
            self.assertNotIn("Acme", str(provider_error_reason(text)))
            self.assertNotIn("Acme", str(provider_error_reason({"message": text})))
        wrapped = 'unexpected status 400: {"error":{"type":"x","message":"bad model"}}'
        self.assertEqual("bad model", provider_error_reason({"message": wrapped}))

    def test_a_short_key_is_removed(self):
        self.assertNotIn("Q7ZK", provider_error_reason({"error": {"type": "x", "message": "key " + "Q7ZK" * 5}}))

    def test_free_text_is_never_quoted(self):
        self.assertEqual("OpenAI is rate limiting this account", provider_error_reason("429 too many requests: customer Acme"))
        self.assertIsNone(provider_error_reason("customer Acme said no"))

    def test_every_failure_has_a_reason(self):
        self.assertEqual("it ran out of time", fallback_error_reason(CodexTurnResult(error="Codex fallback timed out")))
        self.assertEqual("OpenAI gave no reason", fallback_error_reason(CodexTurnResult(error="exit 1")))


class LimitPauseTest(unittest.TestCase):
    def setUp(self):
        self.pause = {"until": 0.0, "announced": False, "reset": 0.0}
        self.stated = None
        self.ns = functions("_enter_limit_pause", "_limit_paused", _limit_pause=self.pause,
                            _limit_pause_lock=threading.Lock(), limit_reset_epoch=lambda text: self.stated,
                            LIMIT_PAUSE_FALLBACK=1800)

    def notice(self, stated=None):
        self.stated = stated
        self.ns["_enter_limit_pause"]("limit")

    def test_a_stated_reset_replaces_a_guess_and_never_the_reverse(self):
        soon, later = time.time() + 600, time.time() + 900
        self.notice()
        self.assertEqual(0.0, self.pause["reset"])
        self.notice(later)
        self.assertEqual((later, later), (self.pause["until"], self.pause["reset"]))
        self.notice()
        self.notice(soon)
        self.assertEqual((later, later), (self.pause["until"], self.pause["reset"]))

    def test_the_stated_reset_outlives_the_pause(self):
        past = time.time() - 5
        self.pause.update(until=past, reset=past)
        self.assertFalse(self.ns["_limit_paused"]())
        self.assertEqual(past, self.pause["reset"])
        self.notice()
        self.assertEqual(0.0, self.pause["reset"], "a new pause does not inherit an old reset")


class WaitForResetTest(StoreCase):
    def setUp(self):
        self.turn_journal = mock.MagicMock(frozen=False)
        super().setUp()
        self.posts = []
        slack = mock.MagicMock()
        slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
        self.pause = {"until": 2000.0, "announced": True, "reset": 2000.0}
        self.cancels = {}
        self.busy = False
        self.written = "E1"
        self.turns = []
        self.journal = []
        self.paused = False
        self.admitted = True

        def journal(method, *args, **kwargs):
            self.journal.append((method, args, kwargs))
            return self.written

        class Now:
            def __init__(self, target, args=(), kwargs=None, daemon=None):
                self.start = lambda: target(*args, **(kwargs or {}))

        self.ns = functions(
            "_wait_for_limit_reset", "_start_limit_wait", "_limit_wait_tick", "_drop_limit_wait", "_waits_for_limit",
            "_recover_interrupted_turns", "_audit_limit_wait", "_pinned_to_openai", "_usage_resume_dropped",
            "_register_quick_cancel", "_post_limit_note", "_settle_limit_wait",
            _limit_restarts={}, _turn_journal=self.turn_journal, _clear_eyes=lambda channel, ts: None,
            LIMIT_WAIT_ANSWERED_NOTE="answered",
            _limit_waits=self.store, _limit_pause=self.pause, _limit_pause_lock=threading.Lock(), slack_client=slack,
            _get_provider_override=lambda thread: None, _get_openai_session=lambda thread: None,
            _recovery_admitted=lambda entry: self.admitted, _journal=journal, _limit_paused=lambda: self.paused,
            _shutting_down=threading.Event(), threading=mock.MagicMock(Thread=Now, Event=threading.Event),
            time=mock.MagicMock(wraps=time, time=lambda: self.now), use_openai_provider=use_openai_provider,
            _quick_cancels=self.cancels, _live_sessions_lock=threading.Lock(), _thread_busy=lambda channel, thread: self.busy,
            process_message_async=lambda sent, **kwargs: self.turns.append((sent, kwargs)),
            LIMIT_WAIT_NOTE="waits until {when}", LIMIT_WAIT_NOW_NOTE="now", LIMIT_WAIT_AGAIN_NOTE="again", LIMIT_WAIT_NO_RESET_NOTE="no reset",
            LIMIT_WAIT_OPENAI_NOTE="on openai", LIMIT_WAIT_RESUMING_NOTE="resuming", LIMIT_WAIT_EXPIRED_NOTE="expired",
        )

    def run_failed_turn(self, restart=None, sent=None, cancelled=False):
        cancel = threading.Event()
        if cancelled:
            cancel.set()
        self.ns["_wait_for_limit_reset"](sent or event(), restart, handoff_from="4.1", cancelled=cancel)

    def test_a_reset_that_passed_during_the_codex_turn_still_restarts_the_work(self):
        self.now = 2500.0
        self.run_failed_turn()
        self.assertEqual(["now"], self.posts)
        self.ns["_limit_wait_tick"]()
        self.assertEqual(1, len(self.turns))

    def test_a_stop_that_lands_while_saving_wins(self):
        self.run_failed_turn(cancelled=True)
        self.assertEqual([], self.posts)
        self.assertFalse(self.store.has("5.1", message="5.1"))

    def test_a_stop_after_the_wait_is_gone_reaches_the_starting_turn(self):
        self.run_failed_turn()
        self.now = 2000.0
        dropped = []

        def turn(sent, handoff_from, restart_resume):
            dropped.append(self.ns["_usage_resume_dropped"](restart_resume, sent))
            [cancel] = self.cancels["5.1"]
            cancel.set()
            dropped.append(self.ns["_usage_resume_dropped"](restart_resume, sent))

        self.ns["process_message_async"] = turn
        self.ns["_limit_wait_tick"]()
        self.assertEqual(([False, True], {}), (dropped, self.cancels))

    def test_work_waits_while_its_thread_is_busy_or_the_journal_is_closed(self):
        self.run_failed_turn()
        self.now, self.busy = 2000.0, True
        self.ns["_limit_wait_tick"]()
        self.busy, self.written = False, None
        self.ns["_limit_wait_tick"]()
        self.assertEqual(([], True), (self.turns, self.store.has("5.1", message="5.1")))
        self.written = "E1"
        self.ns["_limit_wait_tick"]()
        self.assertEqual(1, len(self.turns))

    def test_a_thread_moved_to_openai_meanwhile_is_told_and_starts_nothing(self):
        self.run_failed_turn()
        self.now = 2000.0
        self.ns["_get_provider_override"] = lambda thread: "openai"
        self.ns["_limit_wait_tick"]()
        self.assertEqual(([], "on openai"), (self.turns, self.posts[-1]))
        self.assertFalse(self.store.has("5.1", message="5.1"))

    def test_a_thread_set_to_claude_is_saved_despite_an_old_codex_session(self):
        self.ns["_get_openai_session"] = lambda thread: "codex-1"
        self.ns["_get_provider_override"] = lambda thread: "claude"
        self.run_failed_turn()
        self.assertTrue(self.store.has("5.1", message="5.1"))

    def test_the_hard_limit_count_survives_the_wait(self):
        self.run_failed_turn({"limit_resumes": 3})
        self.now = 2000.0
        self.ns["_limit_wait_tick"]()
        self.assertEqual(3, self.turns[0][1]["restart_resume"]["limit_resumes"])
        self.assertEqual(3, self.journal[0][2]["limit_resumes"])

    def test_the_work_starts_once_after_the_reset_as_the_persons_request(self):
        self.run_failed_turn()
        self.assertEqual(["waits until 00:33 UTC on Jan 1"], self.posts)
        self.ns["_limit_wait_tick"]()
        self.assertEqual([], self.turns)
        self.now, self.paused = 2000.0, True
        self.ns["_limit_wait_tick"]()
        self.assertEqual([], self.turns, "a newer limit still holds it")
        self.paused = False
        self.ns["_limit_wait_tick"]()
        self.ns["_limit_wait_tick"]()
        [(sent, kwargs)] = self.turns
        self.assertEqual(("build it", "4.1"), (sent["text"], kwargs["handoff_from"]))
        restart = kwargs["restart_resume"]
        self.assertTrue(restart["usage_limit"] and restart["usage_resumed"])
        self.assertEqual("E1", restart["replaces"], "the turn replaces the entry journaled before the wait was dropped")
        self.assertEqual("resuming", self.posts[-1])

    def test_work_it_must_not_start_alone_is_left_to_the_person(self):
        self.run_failed_turn({"usage_resumed": True})
        self.pause["reset"] = 0.0
        self.run_failed_turn()
        self.ns["_get_openai_session"] = lambda thread: "codex-1"
        self.run_failed_turn()
        self.ns["_get_openai_session"] = lambda thread: None
        self.ns["_get_provider_override"] = lambda thread: "openai"
        self.run_failed_turn()
        self.assertEqual(["again", "no reset", "on openai", "on openai"], self.posts)
        self.assertFalse(self.store.has("5.1", message="5.1"))

    def test_a_person_no_longer_allowed_starts_nothing_and_hears_nothing(self):
        self.run_failed_turn()
        self.now, self.admitted = 2000.0, False
        self.ns["_limit_wait_tick"]()
        self.assertEqual(([], 1), (self.turns, len(self.posts)))
        self.assertFalse(self.store.has("5.1", message="5.1"))

    def test_work_stopped_after_it_was_read_does_not_start(self):
        self.run_failed_turn()
        self.now = 2000.0
        [entry], _ = self.store.due()
        self.store.remove("5.1")
        self.ns["_start_limit_wait"](entry)
        self.assertEqual([], self.turns)
        self.assertEqual(("remove", ("E1",)), self.journal[-1][:2])

    def test_an_answer_or_a_move_to_openai_after_the_restart_began_drops_it(self):
        for change, said in (("answer", "answered"), ("pin", "on openai")):
            self.posts.clear()
            self.run_failed_turn()
            dropped = []

            def turn(sent, restart_resume, **kwargs):
                dropped.append(self.ns["_usage_resume_dropped"](restart_resume, sent))
                if change == "answer":
                    self.ns["_settle_limit_wait"]("C1", "5.1", "UOTHER")
                    dropped.append(self.ns["_usage_resume_dropped"](restart_resume, sent))
                    self.ns["_settle_limit_wait"]("C1", "5.1", sent["user"])
                else:
                    self.ns["_get_provider_override"] = lambda thread: "openai"
                dropped.append(self.ns["_usage_resume_dropped"](restart_resume, sent))

            self.ns["process_message_async"] = turn
            self.now = 2500.0
            self.ns["_limit_wait_tick"]()
            self.assertEqual((False, True), (any(dropped[:-1]), dropped[-1]))
            self.assertEqual(said, self.posts[-1])
        self.assertEqual({}, self.ns["_limit_restarts"])

    def test_a_failed_note_does_not_break_the_turn_that_answered(self):
        self.run_failed_turn()
        self.ns["slack_client"].chat_postMessage.side_effect = RuntimeError("slack")
        self.ns["_settle_limit_wait"]("C1", "5.1", event()["user"])
        self.now = 2500.0
        self.ns["_limit_wait_tick"]()
        self.assertEqual([], self.turns)

    def test_work_stays_saved_while_the_journal_cannot_be_written(self):
        self.run_failed_turn()
        self.now = 2500.0
        self.turn_journal.frozen = True
        self.ns["_limit_wait_tick"]()
        self.assertEqual([], self.turns)
        self.turn_journal.frozen = False
        self.ns["_limit_wait_tick"]()
        self.assertEqual(1, len(self.turns))

    def test_a_removal_that_was_not_written_is_written_during_the_pause(self):
        self.run_failed_turn()
        with mock.patch("review_requests.os.replace", side_effect=OSError("disk")), self.assertLogs("limit_waits"):
            self.assertTrue(self.store.remove("5.1"))
        self.assertTrue(LimitWaitStore(self.path).has("5.1", message="5.1"))
        self.paused = True
        self.ns["_limit_wait_tick"]()
        self.assertFalse(LimitWaitStore(self.path).has("5.1", message="5.1"))

    def test_expired_work_is_dropped_and_said(self):
        self.run_failed_turn()
        self.now += MAX_WAIT_SECONDS + 1
        self.ns["_limit_wait_tick"]()
        self.assertEqual(([], "expired"), (self.turns, self.posts[-1]))

    def test_work_does_not_start_until_its_removal_is_written(self):
        self.run_failed_turn()
        self.now = 2000.0
        with mock.patch("review_requests.os.replace", side_effect=OSError("disk")), self.assertLogs("limit_waits"):
            self.ns["_limit_wait_tick"]()
        self.assertEqual([], self.turns)
        self.assertEqual(("remove", ("E1",)), self.journal[-1][:2])
        self.assertTrue(LimitWaitStore(self.path).has("5.1", message="5.1"))
        self.ns["_limit_wait_tick"]()
        self.assertEqual(1, len(self.turns))
        self.assertFalse(LimitWaitStore(self.path).has("5.1", message="5.1"))

    def test_a_restart_runs_saved_work_only_from_the_wait(self):
        self.run_failed_turn()
        planned = []
        self.ns["plan_recovery"] = lambda entries, has_session: planned.extend(entries) or []
        waiting = {"id": "J1", "thread_ts": "5.1", "event": event()}
        self.run_failed_turn(sent=event("5.2"))
        other = {"id": "J2", "thread_ts": "5.1", "event": event("5.9")}
        self.ns["_recover_interrupted_turns"]([waiting, other], "10:00")
        self.assertEqual([other], planned)
        self.assertIn(("remove", ("J1",), {}), self.journal)


class FailedTurnTest(unittest.TestCase):
    """Which turns are saved when the Codex fallback fails, through the real message handler."""

    def setUp(self):
        self.room = Room(review_only=False)
        self.addCleanup(self.room.close)
        self.waits, self.drops, self.prompts = [], [], []
        self.result, self.reply = "fail", "reply"

        def run(**kwargs):
            self.prompts.append(kwargs["prompt"])
            if self.result == "raise":
                raise RuntimeError("no runtime")
            kwargs["on_text"](self.reply)
            if self.result != "timeout":
                kwargs["on_outcome"]({"fail": "failed"}.get(self.result, "ran"))
            if self.result == "ok":
                kwargs["on_outcome"]("answered")
            if self.result == "late":
                raise RuntimeError("slack")
            return None, mock.MagicMock()

        self.ns = load(
            resolve_room_policy=lambda config, channel, user: self.room.policy,
            needs_relevance_prefix=lambda **kwargs: False,
            _thread_uses_openai=lambda thread: True, _run_openai_fallback=run,
            _take_handoff=lambda *args, **kwargs: None,
            _wait_for_limit_reset=lambda sent, restart, handoff_from, cancelled: self.waits.append((sent["ts"], restart)),
            _settle_limit_wait=lambda channel, thread, user: self.drops.append((thread, "answered", {"user": user})),
            _usage_resume_dropped=lambda restart, sent: self.dropped,
        )
        self.dropped = False

    def turn(self, sent=None, **kwargs):
        with mock.patch.dict(os.environ, ENV, clear=True):
            self.ns["process_message_async"](sent or event(), **kwargs)

    def test_a_failed_turn_is_saved_once_however_it_failed(self):
        self.turn()
        self.result = "raise"
        self.turn(event("5.2"))
        self.assertEqual([("5.1", None), ("5.2", None)], self.waits)
        self.assertEqual([], self.drops)

    def test_a_turn_codex_answered_clears_the_persons_wait(self):
        self.result = "ok"
        self.turn()
        self.assertEqual(([], [("5.1", "answered", {"user": "UKIRK"})]), (self.waits, self.drops))

    def test_a_codex_reply_that_posts_nothing_leaves_the_wait(self):
        self.result = "ok"
        for self.reply in ("SKIP", "  "):
            self.turn()
        self.assertEqual([], self.drops)

    def test_a_timeout_or_a_late_error_neither_saves_nor_clears(self):
        for self.result in ("timeout", "late"):
            self.turn()
        self.assertEqual(([], []), (self.waits, self.drops))

    def test_a_failure_is_saved_even_when_slack_is_down_too(self):
        self.result = "raise"
        self.ns["slack_client"].chat_postMessage.side_effect = RuntimeError("slack down")
        with self.assertRaises(RuntimeError):
            self.turn()
        self.assertEqual([("5.1", None)], self.waits)

    def test_restarted_work_that_was_stopped_never_reaches_codex(self):
        self.dropped = True
        self.turn(restart_resume={"at": "10:00", "attempt": 0, "usage_limit": True, "usage_resumed": True})
        self.assertEqual([], self.prompts)

    def test_chatter_not_addressed_to_the_agent_is_not_saved(self):
        self.ns["_get_session"] = lambda thread: None
        self.ns["_creation_opening"] = lambda *args: None
        self.ns["_fetch_thread_context"] = lambda *args: None
        self.turn(event(channel_type="channel"))
        self.assertEqual([], self.waits)

    def test_a_restarted_request_is_never_an_approver_and_says_what_it_is(self):
        self.turn(restart_resume={"at": "10:00", "attempt": 0, "usage_limit": True, "usage_resumed": True})
        self.assertIn('"usage_limit_resume_at": "10:00"', self.prompts[0].replace('":"', '": "'))
        self.assertNotIn("restart_resume_at", self.prompts[0])
        self.assertTrue(self.waits[0][1]["usage_resumed"])


class LimitedClaudeTurnTest(unittest.TestCase):
    """Claude hits its limit mid-turn, and the Codex replay of that turn fails."""

    def test_the_turn_is_saved(self):
        room = Room(review_only=False)
        self.addCleanup(room.close)
        session = FakeSession()
        waits = []

        def send(live, text):
            live.limit_notices = {"limit"}
            live._on_text("limit")

        def run(**kwargs):
            kwargs["on_outcome"]("failed")
            return None, None

        ns = load(
            resolve_room_policy=lambda config, channel, user: room.policy, _run_openai_fallback=run,
            _send_to_claude=send,
            wait_for_turn_completion=lambda *args, **kwargs: True, _take_handoff=lambda *args, **kwargs: None,
            _wait_for_limit_reset=lambda sent, restart, handoff_from, cancelled: waits.append(sent["ts"]),
        )
        ns["_get_or_create_live_session"] = lambda *args, **kwargs: session
        ns["_fetch_thread_context"] = lambda *args: None
        with mock.patch.dict(os.environ, ENV, clear=True):
            ns["process_message_async"](event())
        self.assertEqual(["5.1"], waits)


class AnsweredByClaudeTest(unittest.TestCase):
    """A Claude reply to the same person settles their waiting request; an error or a dead process does not."""

    def drops(self, succeeded, notice=False, **names):
        room = Room(review_only=False)
        self.addCleanup(room.close)
        session, drops = FakeSession(), []

        def send(live, text):
            try:
                live._on_text("text", notice=notice)
            except OSError:
                pass  # _deliver_text logs a failed post and goes on
            live.turn_succeeded = succeeded
            live.reporter.stopped = False

        ns = load(
            resolve_room_policy=lambda config, channel, user: room.policy, _send_to_claude=send,
            wait_for_turn_completion=lambda *args, **kwargs: True, _take_handoff=lambda *args, **kwargs: None,
            _settle_limit_wait=lambda *who: drops.append(who), **names,
        )
        ns["_get_or_create_live_session"] = lambda *args, **kwargs: session
        session.workspace = None
        with mock.patch.dict(os.environ, ENV, clear=True):
            ns["process_message_async"](event())
        return drops

    def test_only_a_reply_that_succeeded_counts(self):
        self.assertEqual([(event()["channel"], "5.1", event()["user"])], self.drops(True))
        self.assertEqual([], self.drops(False))

    def test_a_home_base_notice_is_not_an_answer(self):
        self.assertEqual([], self.drops(True, notice=True))

    def test_a_reply_slack_rejected_does_not_count(self):
        self.assertEqual([], self.drops(True, post_response=mock.Mock(side_effect=OSError("slack"))))

    def test_a_quick_answer_counts_and_a_skip_does_not(self):
        for outcome, count in (("answered", 1), ("skipped", 0)):
            quick = {"_quick_lane_for": lambda *args, **kwargs: {"on": True}, "_run_quick_turn": lambda **kwargs: outcome}
            self.assertEqual(count, len(self.drops(False, **quick)), outcome)


class FallbackRunnerTest(unittest.TestCase):
    """The Codex runner's own part: the posted reason, the failure callback and the saved session."""

    def run_turn(self, result, *, stopped=False, saved=None, cancelled=None, escalated=False, parked=False, on_text=None):
        self.texts, self.outcomes = [], []
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        workspace = mock.MagicMock(path=root)
        for name in ("escalation_message_file", "escalation_receipt_file", "escalation_attempt_file",
                     "parking_claim_file", "delegation_request_file", "implementation_claim_file",
                     "bundle_claim_file"):
            setattr(workspace, name, root / name)
        self.process = mock.MagicMock()

        def run(*args, on_process, **kwargs):
            if cancelled == "starting":
                cancel.set()
            if escalated:
                (root / "escalation_receipt_file").write_text("sent")
            if parked:
                (root / "parking_claim_file").write_text("plan")
            on_process(self.process)
            on_process(None)
            self.ran = True
            return result

        self.ran = False
        cancel = threading.Event()
        if cancelled == "before":
            cancel.set()
        ns = functions(
            "_run_openai_fallback", os=os, sys=sys, Path=Path, SafetyError=ValueError, CLAUDE_TIMEOUT=1, MAX_TURN_RUNTIME=1,
            prepare_thread_workspace=lambda *args, **kwargs: workspace, resolve_thread_bundle=lambda workspace: None,
            bundle_release_file=lambda claim: root / "release", run_codex_turn=run, CodexTurnResult=CodexTurnResult,
            _get_openai_session=lambda thread: saved, _get_openai_session_cwd=lambda thread: root.resolve(),
            _openai_stopped={"5.1"} if stopped else set(), _live_sessions_lock=threading.Lock(), _openai_processes={},
            _apply_bundle_release=lambda *args, **kwargs: None, delegation_verification_status=lambda path: None,
            fallback_error_kind=fallback_error_kind, fallback_error_reason=fallback_error_reason,
            preflight_room=lambda policy: [], PEER_AGENTS_ENV="PEERS",
        )
        ns["_run_openai_fallback"](
            policy=mock.MagicMock(root=root), channel="D1", thread_ts="5.1", user_id="UKIRK", prompt="p",
            on_text=on_text or self.texts.append, on_outcome=self.outcomes.append, cancelled=cancel,
        )
        return ns["_save_openai_session"].called

    def test_a_failed_first_turn_posts_why_and_does_not_pin_the_thread(self):
        saved = self.run_turn(CodexTurnResult(session_id="c1", error="exit 1", reason="the model is too new"))
        self.assertEqual((False, ["failed"]), (saved, self.outcomes))
        self.assertEqual(["OpenAI fallback could not complete this turn: the model is too new."], self.texts)

    def test_a_stop_while_codex_starts_ends_the_turn(self):
        self.run_turn(CodexTurnResult(session_id="c1", texts=["done"]), cancelled="before")
        self.assertEqual((False, [], ["ran"]), (self.ran, self.texts, self.outcomes))
        self.run_turn(CodexTurnResult(session_id="c1", error="exit 1"), cancelled="starting")
        self.process.terminate.assert_called_once()
        self.assertEqual(([], ["ran"]), (self.texts, self.outcomes))

    def test_a_failed_turn_that_already_escalated_does_not_run_again(self):
        self.run_turn(CodexTurnResult(session_id="c1", error="exit 1"), escalated=True)
        self.assertEqual(["ran"], self.outcomes)

    def test_a_slack_error_after_escalating_or_parking_does_not_make_it_a_failure(self):
        for how in ("escalated", "parked"):
            with self.subTest(how=how), self.assertRaises(OSError):
                self.run_turn(CodexTurnResult(session_id="c1", error="exit 1"),
                              on_text=mock.Mock(side_effect=OSError("slack")), **{how: True})
            self.assertEqual(["ran"], self.outcomes)

    def test_a_partly_posted_answer_still_counts(self):
        for effects, said in (([None, OSError("slack")], ["ran", "answered"]), ([OSError("slack")], ["ran"])):
            with self.subTest(said=said), self.assertRaises(OSError):
                self.run_turn(CodexTurnResult(session_id="c1", texts=["one", "two"]),
                              on_text=mock.Mock(side_effect=effects))
            self.assertEqual(said, self.outcomes)

    def test_only_a_thread_already_on_codex_keeps_a_failed_turns_session(self):
        self.assertFalse(self.run_turn(CodexTurnResult(session_id="c1", texts=["working"], error="exit 1")))
        self.assertTrue(self.run_turn(CodexTurnResult(session_id="c1", error="exit 1"), saved="c1"))

    def test_a_stopped_or_timed_out_turn_is_not_a_provider_failure(self):
        self.run_turn(CodexTurnResult(session_id="c1", error="exit 1"), stopped=True)
        self.assertEqual(["ran"], self.outcomes)
        self.assertTrue(self.run_turn(CodexTurnResult(session_id="c1", texts=["x"], error="Codex fallback timed out")))
        self.assertEqual(["ran"], self.outcomes)
        self.run_turn(CodexTurnResult(session_id="c1", texts=["done"]))
        self.assertEqual(["ran", "answered"], self.outcomes)


class StopTest(StoreCase):
    def test_stop_in_a_quiet_thread_cancels_the_wait_and_says_so(self):
        self.save()
        posts = []
        slack = mock.MagicMock()
        slack.chat_postMessage.side_effect = lambda **kwargs: posts.append(kwargs["text"])
        import re
        ns = functions("_maybe_stop_from_message", "_drop_limit_wait", "_audit_limit_wait", "_post_limit_note",
                       LIMIT_WAIT_STOPPED_NOTE="won't pick up", re=re, _limit_waits=self.store, slack_client=slack,
                       is_authorized=lambda user: True, SafetyError=ValueError, _live_sessions={}, _openai_processes={},
                       _quick_cancels={}, _handoff_stops=set(), _live_sessions_lock=threading.Lock(),
                       prepare_thread_workspace=mock.MagicMock(side_effect=ValueError("none")))
        self.assertTrue(ns["_maybe_stop_from_message"](event("5.4", text="stop")))
        self.assertEqual(["won't pick up"], posts)
        self.assertFalse(ns["_maybe_stop_from_message"](event("5.5", text="stop")), "nothing left to stop")
        self.save()
        process = mock.MagicMock()
        process.poll.return_value = None
        ns.update(_openai_processes={"5.1": process}, _openai_stopped=set())
        slack.chat_postMessage.side_effect = [RuntimeError("slack"), None]
        self.assertTrue(ns["_maybe_stop_from_message"](event("5.6", text="stop")))
        process.terminate.assert_called_once()


class EnvelopeTest(unittest.TestCase):
    def test_the_restarted_request_keeps_operator_authority_only(self):
        authority = AuthorityPolicy(frozenset({"UKIRK"}), frozenset({"UKIRK"}))
        text = build_authority_envelope(authority, sender_id="UKIRK", sender_name="Kirk", channel_id="C1",
                                        permission_mode="auto", message="m", usage_limit_resume="10:00")
        payload = json.loads(text.split("\n")[1])
        self.assertEqual(("authorized_operator", False),
                         (payload["current_sender"]["authority"], payload["current_sender"]["named_approver"]))
        self.assertEqual("10:00", payload["usage_limit_resume_at"])


if __name__ == "__main__":
    unittest.main()
