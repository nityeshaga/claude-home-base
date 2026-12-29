import ast
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import cargo_chief_safety as safety
from cargo_chief_safety import AuthorityPolicy, SafetyError, build_authority_envelope
from turn_journal import MAX_REDELIVERIES, TurnJournal, plan_recovery

BOT = Path(__file__).parents[1] / "bot.py"


def bot_source(name):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
	return ast.unparse(node)


def load_functions(names, **namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
	ns = {"threading": threading, "functools": __import__("functools"), "plan_recovery": plan_recovery,
	      "logger": mock.MagicMock(), "audit_logger": mock.MagicMock()}
	ns.update(namespace)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
	return ns


def event(ts, thread="100.1", text="hi", user="UKIRK"):
	return {"type": "app_mention", "user": user, "channel": "C1", "channel_type": "channel",
	        "thread_ts": thread, "ts": ts, "text": text, "blocks": ["dropped"]}


class TurnJournalTest(unittest.TestCase):
	def setUp(self):
		self.dir = tempfile.TemporaryDirectory()
		self.path = Path(self.dir.name) / "turn-journal.json"
		self.journal = TurnJournal(self.path)
		self.journal.start()

	def tearDown(self):
		self.dir.cleanup()

	def entries(self):
		return json.loads(self.path.read_text())["entries"]

	def test_an_entry_lives_from_arrival_to_removal(self):
		entry_id = self.journal.add(event("100.2"), handoff_from="99.9")
		[entry] = self.entries()
		self.assertEqual(("waiting", "100.1", "99.9", 0), (entry["state"], entry["thread_ts"], entry["handoff_from"], entry["attempt"]))
		self.assertNotIn("blocks", entry["event"], "only the keys a re-delivery needs are kept")
		self.journal.mark_running(entry_id, "claude")
		self.journal.set_status("C1", "100.1", "100.3")
		[entry] = self.entries()
		self.assertEqual(("running", "100.3"), (entry["state"], entry["status_ts"]))
		self.journal.remove(entry_id)
		self.assertEqual([], self.entries())

	def test_a_person_joining_resets_a_recorded_count(self):
		entry_id = self.journal.add(event("100.2"), note=True, limit_resumes=2)
		self.journal.reset_limit_resumes(entry_id)
		self.journal.reset_limit_resumes("missing")
		self.assertEqual([0], [entry["limit_resumes"] for entry in TurnJournal(self.path).start()])

	def test_a_continuations_count_survives_a_restart(self):
		self.journal.add(event("100.2"), note=True, limit_resumes=2)
		self.journal.add(event("100.3"))
		previous = TurnJournal(self.path).start()
		self.assertEqual([2, 0], [entry["limit_resumes"] for entry in previous])

	def test_the_file_is_private(self):
		self.journal.add(event("100.2"))
		self.assertEqual(0o600, stat.S_IMODE(os.stat(self.path).st_mode))

	def test_a_status_line_attaches_only_to_a_running_turn_in_that_thread(self):
		waiting = self.journal.add(event("100.2"))
		self.journal.set_status("C1", "100.1", "100.3")
		self.assertIsNone(self.entries()[0]["status_ts"])
		self.journal.mark_running(waiting, "claude")
		self.journal.set_status("C2", "100.1", "100.3")
		self.assertIsNone(self.entries()[0]["status_ts"])

	def test_leftovers_survive_until_a_turn_replaces_them(self):
		first = self.journal.add(event("100.2"))
		self.journal.mark_running(first, "codex")
		restarted = TurnJournal(self.path)
		[left] = restarted.start()
		self.assertEqual((first, "running", "codex"), (left["id"], left["state"], left["provider"]))
		self.assertEqual(1, len(self.entries()), "a second restart before the resume still finds it")
		restarted.add(event("100.2"), attempt=1, replaces=first)
		[entry] = self.entries()
		self.assertEqual(1, entry["attempt"])
		self.assertNotEqual(first, entry["id"])

	def test_a_corrupt_journal_is_kept_aside_and_a_malformed_one_starts_empty(self):
		self.path.write_text("{not json")
		self.assertEqual([], TurnJournal(self.path).start())
		[kept] = list(self.path.parent.glob("turn-journal.json.corrupt-*"))
		self.assertEqual("{not json", kept.read_text(), "the evidence is never overwritten")
		self.path.write_text(json.dumps({"entries": [{"id": "x", "state": "running"}, "junk"]}))
		self.assertEqual([], TurnJournal(self.path).start())


def entry(entry_id, ts, state="waiting", attempt=0, thread="100.1", status=None):
	return {"id": entry_id, "event": {"ts": ts, "thread_ts": thread}, "channel": "C1", "thread_ts": thread,
	        "handoff_from": None, "attempt": attempt, "state": state, "status_ts": status, "added_at": 0}


class JournalWriteFailureTest(unittest.TestCase):
	def setUp(self):
		self.dir = tempfile.TemporaryDirectory()
		self.path = Path(self.dir.name) / "turn-journal.json"
		self.journal = TurnJournal(self.path)
		self.journal.start()

	def tearDown(self):
		self.dir.cleanup()

	def test_a_failed_add_leaves_no_orphan_and_never_brings_back_what_it_replaced(self):
		old = self.journal.add(event("100.2"))
		with mock.patch("turn_journal.json.dump", side_effect=OSError("disk full")):
			with self.assertRaises(OSError):
				self.journal.add(event("100.3"), replaces=old)
		self.journal.add(event("100.4"))
		kept = sorted(entry["event"]["ts"] for entry in json.loads(self.path.read_text())["entries"])
		self.assertEqual(["100.4"], kept, "neither the failed add nor the entry whose turn now runs comes back")
		self.assertEqual([], list(self.path.parent.glob("*.writing")), "no temp file with message text is left")

	def test_a_replaced_entry_a_failed_add_left_on_disk_goes_with_the_next_removal(self):
		old = self.journal.add(event("100.2"))
		with mock.patch("turn_journal.os.replace", side_effect=OSError("disk full")):
			with self.assertRaises(OSError):
				self.journal.add(event("100.3"), replaces=old)
		self.assertEqual(1, len(json.loads(self.path.read_text())["entries"]))
		self.journal.remove(None)
		self.assertEqual([], json.loads(self.path.read_text())["entries"])


class JournalStartFailureTest(unittest.TestCase):
	def setUp(self):
		self.dir = tempfile.TemporaryDirectory()
		self.path = Path(self.dir.name) / "turn-journal.json"

	def tearDown(self):
		self.dir.cleanup()

	def test_an_unreadable_journal_is_never_written_over(self):
		self.path.write_text(json.dumps({"entries": []}))
		journal = TurnJournal(self.path)
		with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
			with self.assertRaises(PermissionError):
				journal.start()
		journal.add(event("100.2"))
		self.assertEqual({"entries": []}, json.loads(self.path.read_text()))
		self.assertEqual([], list(self.path.parent.glob("*.corrupt-*")), "a read failure is not corruption")

	def test_a_corrupt_journal_that_cannot_be_set_aside_is_never_written_over(self):
		self.path.write_text("{not json")
		journal = TurnJournal(self.path)
		with mock.patch("turn_journal.os.replace", side_effect=OSError("busy")):
			with self.assertRaises(OSError):
				journal.start()
		journal.add(event("100.2"))
		self.assertEqual("{not json", self.path.read_text())


class PlanRecoveryTest(unittest.TestCase):
	def test_a_running_turn_with_a_saved_session_resumes_then_waiting_messages_follow_in_order(self):
		entries = [entry("w2", "100.5"), entry("r", "100.2", "running", status="100.3"), entry("w1", "100.4")]
		[plan] = plan_recovery(entries, lambda thread, provider: True)
		self.assertEqual("r", plan["resume"]["id"])
		self.assertEqual(["w1", "w2"], [item["id"] for item in plan["redeliver"]])
		self.assertEqual(["100.3"], plan["status"])
		self.assertFalse(plan["park"])

	def test_a_running_turn_with_no_saved_session_is_delivered_again_first(self):
		[plan] = plan_recovery([entry("w", "100.4"), entry("r", "100.2", "running")], lambda thread, provider: False)
		self.assertIsNone(plan["resume"])
		self.assertEqual(["r", "w"], [item["id"] for item in plan["redeliver"]])

	def test_only_the_provider_the_turn_ran_on_can_resume_it(self):
		running = entry("r", "100.2", "running")
		running["provider"] = "codex"
		asked = []
		[plan] = plan_recovery([running], lambda thread, provider: asked.append(provider) or False)
		self.assertEqual((["codex"], None, ["r"]), (asked, plan["resume"], [item["id"] for item in plan["redeliver"]]))

	def test_a_recovery_cut_off_again_parks_but_messages_that_never_ran_still_go(self):
		[plan] = plan_recovery([entry("r", "100.2", "running", attempt=1), entry("w", "100.4")], lambda thread, provider: True)
		self.assertEqual((True, None, ["w"]), (plan["park"], plan["resume"], [item["id"] for item in plan["redeliver"]]))
		self.assertEqual(2, len(plan["entries"]))

	def test_a_message_that_never_ran_is_redelivered_up_to_the_cap(self):
		entries = [entry("ok", "100.2", attempt=MAX_REDELIVERIES - 1), entry("over", "100.3", attempt=MAX_REDELIVERIES)]
		[plan] = plan_recovery(entries, lambda thread, provider: True)
		self.assertEqual(["ok"], [item["id"] for item in plan["redeliver"]])
		self.assertEqual(1, plan["dropped"])

	def test_each_thread_gets_its_own_plan(self):
		plans = plan_recovery([entry("a", "100.2", thread="100.1"), entry("b", "200.2", thread="200.1")], lambda t, provider: True)
		self.assertEqual(["100.1", "200.1"], [plan["thread_ts"] for plan in plans])


class RestartEnvelopeTest(unittest.TestCase):
	def test_a_restart_turn_runs_as_the_person_but_never_as_an_approver(self):
		authority = AuthorityPolicy(frozenset({"UKIRK"}), frozenset({"UKIRK"}))
		text = build_authority_envelope(authority, sender_id="UKIRK", sender_name="Kirk", channel_id="C1",
		                                permission_mode="auto", message="note", restart_resume="2026-12-02 13:29 PST")
		payload = json.loads(text.split("\n")[1])
		self.assertEqual(("authorized_operator", False), (payload["current_sender"]["authority"], payload["current_sender"]["named_approver"]))
		self.assertEqual("2026-12-02 13:29 PST", payload["restart_resume_at"])

	def test_an_unauthorized_person_gets_no_restart_turn(self):
		with self.assertRaises(safety.SafetyError):
			build_authority_envelope(AuthorityPolicy(frozenset({"UKIRK"}), frozenset()), sender_id="UGONE", sender_name="x",
			                         channel_id="C1", permission_mode="auto", message="note", restart_resume="now")

	def test_the_harness_prompt_explains_the_restart_turn(self):
		source = Path(safety.__file__).read_text(encoding="utf-8")
		self.assertIn("A turn whose envelope has restart_resume_at", source)
		self.assertIn("never satisfies an approval gate: ask again", source)


class JournaledWrapperTest(unittest.TestCase):
	def setUp(self):
		self.journal = mock.MagicMock()
		self.journal.add.return_value = "E1"
		self.calls = []
		self.shutdown = threading.Event()
		self.ns = load_functions({"_journaled", "_journal"}, _turn_journal=self.journal, _journal_turn=threading.local(),
		                         _shutting_down=self.shutdown)

		def turn(*args):
			self.calls.append((args, getattr(self.ns["_journal_turn"], "entry", None)))

		self.wrapped = self.ns["_journaled"](turn)

	def test_a_person_turn_is_journaled_for_its_lifetime(self):
		self.wrapped({"ts": "1"}, handoff_from="9")
		self.journal.add.assert_called_once_with({"ts": "1"}, handoff_from="9", attempt=0, replaces=None, note=False,
		                                         limit_resumes=0, usage_resumed=False)
		self.assertEqual("E1", self.calls[0][1], "the turn sees its own entry")
		self.journal.remove.assert_called_once_with("E1")

	def test_an_exception_still_removes_the_entry(self):
		def boom(*args):
			raise RuntimeError("x")
		with self.assertRaises(RuntimeError):
			self.ns["_journaled"](boom)({"ts": "1"})
		self.journal.remove.assert_called_once_with("E1")

	def test_review_notice_and_peer_turns_are_never_journaled(self):
		self.wrapped({"ts": "1"}, review_admission=object())
		self.wrapped({"ts": "1"}, review_notice={"pr": "x"})
		self.wrapped({"ts": "1"}, peer_turn={"room_user": "U"})
		self.journal.add.assert_not_called()

	def test_a_restart_turn_replaces_the_entry_it_recovers(self):
		self.wrapped({"ts": "1"}, restart_resume={"at": "now", "attempt": 1, "replaces": "OLD", "note": True})
		self.journal.add.assert_called_once_with({"ts": "1"}, handoff_from=None, attempt=1, replaces="OLD", note=True,
		                                         limit_resumes=0, usage_resumed=False)
		self.assertEqual({"at": "now", "attempt": 1, "replaces": "OLD", "note": True}, self.calls[0][0][5])

	def test_a_continuation_records_how_many_ran_before_it(self):
		self.wrapped({"ts": "1"}, restart_resume={"at": "now", "attempt": 0, "replaces": "OLD", "note": True,
		                                          "turn_limit": True, "limit_resumes": 2})
		self.assertEqual(2, self.journal.add.call_args.kwargs["limit_resumes"])

	def test_a_turn_the_shutdown_unwinds_keeps_its_entry(self):
		def unwound_by_shutdown(*args):
			self.shutdown.set()
		self.ns["_journaled"](unwound_by_shutdown)({"ts": "1"})
		self.journal.remove.assert_not_called()

	def test_a_journal_failure_never_breaks_the_turn(self):
		self.journal.add.side_effect = OSError("disk")
		self.wrapped({"ts": "1"})
		self.assertEqual(1, len(self.calls))
		self.journal.remove.assert_not_called()

	def test_a_restart_turn_it_could_not_record_still_clears_the_entry_it_replaced(self):
		self.journal.add.side_effect = OSError("disk")
		self.wrapped({"ts": "1"}, restart_resume={"at": "now", "attempt": 0, "replaces": "OLD"})
		self.assertEqual(1, len(self.calls))
		self.journal.remove.assert_called_once_with(None)


class RecoverThreadTest(unittest.TestCase):
	def setUp(self):
		self.journal = mock.MagicMock()
		self.turns, self.posts, self.updates, self.refused = [], [], [], set()
		slack = mock.MagicMock()
		slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
		self.ns = load_functions(
			{"_recover_thread", "_journal"}, _turn_journal=self.journal, slack_client=slack,
			_shutting_down=threading.Event(), _recovery_admitted=lambda item: item["id"] not in self.refused,
			_update_status_line=lambda channel, ts, text: self.updates.append((ts, text)),
			process_message_async=lambda event, **kwargs: self.turns.append((event, kwargs)),
			RESTART_STATUS_LINE="interrupted", RESTART_RESUMING_NOTE="resuming", RESTART_PARK_NOTE="parked",
			RESTART_DROPPED_NOTE="dropped", RESTART_RESUME_NOTE="restarted at {at}",
		)

	def plan(self, **overrides):
		base = {"channel": "C1", "thread_ts": "100.1", "status": [], "park": False, "resume": None,
		        "redeliver": [], "dropped": 0, "entries": []}
		base.update(overrides)
		base["entries"] = base["entries"] or [item for item in [base["resume"], *base["redeliver"]] if item]
		return base

	def full(self, entry_id, ts, attempt=0):
		item = entry(entry_id, ts, attempt=attempt)
		item["event"] = event(ts)
		item["event"]["files"] = [{"id": "F1"}]
		return item

	def test_a_resume_marks_the_status_line_says_so_and_resumes_before_redelivering(self):
		resume, waiting = self.full("r", "100.2"), self.full("w", "100.4")
		self.ns["_recover_thread"](self.plan(status=["100.3"], resume=resume, redeliver=[waiting]), "13:29")
		self.assertEqual([("100.3", "interrupted")], self.updates)
		self.assertEqual(["resuming"], self.posts)
		(first, first_kwargs), (second, second_kwargs) = self.turns
		self.assertEqual("restarted at 13:29", first["text"])
		self.assertNotIn("files", first, "the resume note carries no attachments")
		self.assertEqual({"at": "13:29", "attempt": 1, "replaces": "r", "note": True}, first_kwargs["restart_resume"])
		self.assertIsNone(first_kwargs["handoff_from"])
		self.assertEqual("hi", second["text"], "a message that never ran goes again as sent")
		self.assertEqual({"at": "13:29", "attempt": 1, "replaces": "w"}, second_kwargs["restart_resume"])
		self.journal.remove.assert_not_called()

	def test_a_parked_thread_says_so_and_still_delivers_messages_that_never_ran(self):
		running, waiting = self.full("r", "100.2", attempt=1), self.full("w", "100.4")
		self.ns["_recover_thread"](self.plan(park=True, redeliver=[waiting], entries=[running, waiting]), "13:29")
		self.assertEqual(["parked"], self.posts)
		self.assertEqual(["w"], [kwargs["restart_resume"]["replaces"] for _, kwargs in self.turns])
		self.journal.remove.assert_called_once_with("r")

	def test_a_resume_note_still_waiting_at_a_second_restart_goes_again_as_a_note(self):
		waiting_note = self.full("n", "100.2", attempt=1)
		waiting_note["note"] = True
		waiting_note["event"]["text"] = "restarted at 13:29"
		self.ns["_recover_thread"](self.plan(redeliver=[waiting_note]), "14:05")
		[(sent, kwargs)] = self.turns
		self.assertEqual("restarted at 14:05", sent["text"])
		self.assertNotIn("files", sent)
		self.assertEqual({"at": "14:05", "attempt": 2, "replaces": "n", "note": True}, kwargs["restart_resume"])

	def test_a_recovered_continuation_keeps_its_count_so_a_restart_neither_resets_nor_spends_it(self):
		resume, waiting_note = self.full("r", "100.2"), self.full("n", "100.4")
		resume["limit_resumes"] = 2
		waiting_note.update(note=True, limit_resumes=1)
		self.ns["_recover_thread"](self.plan(resume=resume, redeliver=[waiting_note]), "13:29")
		self.assertEqual([2, 1], [kwargs["restart_resume"]["limit_resumes"] for _, kwargs in self.turns])

	def test_a_request_restarted_after_a_usage_limit_never_starts_on_openai(self):
		waiting = self.full("w", "100.2")
		waiting["usage_resumed"] = True
		self.ns.update(_pinned_to_openai=lambda thread: True, LIMIT_WAIT_OPENAI_NOTE="on openai",
		               _audit_limit_wait=mock.Mock(),
		               _post_limit_note=lambda channel, thread, text: self.posts.append(text))
		self.ns["_recover_thread"](self.plan(redeliver=[waiting]), "13:29")
		self.assertEqual(([], ["on openai"]), (self.turns, self.posts))
		self.journal.remove.assert_called_once_with("w")

	def test_a_saved_note_keeps_the_persons_own_text_and_files(self):
		waiting = self.full("w", "100.2")
		waiting.update(usage_resumed=True, note=True)
		waiting["event"]["text"] = "restarted at 13:00\n\nand this"
		self.ns["_pinned_to_openai"] = lambda thread: False
		self.ns["_recover_thread"](self.plan(redeliver=[waiting]), "13:29")
		[(sent, kwargs)] = self.turns
		self.assertEqual(("restarted at 13:00\n\nand this", [{"id": "F1"}]), (sent["text"], sent["files"]))
		self.assertTrue(kwargs["restart_resume"]["note"])

	def test_work_already_restarted_after_a_usage_limit_stays_marked(self):
		resume = self.full("r", "100.2")
		resume["usage_resumed"] = True
		self.ns["_recover_thread"](self.plan(resume=resume), "13:29")
		self.assertTrue(self.turns[0][1]["restart_resume"]["usage_resumed"])

	def test_a_resumed_handoff_thread_keeps_its_handoff_origin(self):
		resume = self.full("r", "100.2")
		resume["handoff_from"] = "99.1"
		self.ns["_recover_thread"](self.plan(resume=resume), "13:29")
		self.assertEqual("99.1", self.turns[0][1]["handoff_from"])

	def test_a_thread_whose_person_or_room_no_longer_qualifies_hears_nothing(self):
		resume = self.full("r", "100.2")
		self.refused.add("r")
		self.ns["_recover_thread"](self.plan(status=["100.3"], resume=resume), "13:29")
		self.assertEqual(([], [], []), (self.posts, self.updates, self.turns))
		self.journal.remove.assert_called_once_with("r")

	def test_messages_over_the_cap_leave_the_journal_before_anything_runs(self):
		over, ok = self.full("over", "100.2", attempt=2), self.full("ok", "100.3")
		order = []
		self.journal.remove.side_effect = lambda entry_id: order.append(("remove", entry_id))
		self.ns["process_message_async"] = lambda event, **kwargs: order.append(("turn", kwargs["restart_resume"]["replaces"]))
		self.ns["_recover_thread"](self.plan(redeliver=[ok], dropped=1, entries=[over, ok]), "13:29")
		self.assertEqual([("remove", "over"), ("turn", "ok")], order)
		self.assertEqual(["dropped"], self.posts)


class SavedSessionTest(unittest.TestCase):
	def check(self, provider, on_codex, claude=None, codex=None):
		ns = load_functions({"_has_saved_session"}, _thread_uses_openai=lambda thread: on_codex,
		                    _get_session=lambda thread: claude, _get_openai_session=lambda thread: codex)
		return ns["_has_saved_session"]("100.1", provider)

	def test_a_session_counts_only_on_the_provider_the_thread_still_routes_to(self):
		self.assertTrue(self.check("claude", False, claude="s"))
		self.assertFalse(self.check("claude", True, claude="s"), "a Codex-routed thread never resumes a Claude turn")
		self.assertFalse(self.check("codex", True, claude="s"), "an older Claude session is not the Codex turn's")
		self.assertTrue(self.check("codex", True, codex="c"))


class RecoveryAdmittedTest(unittest.TestCase):
	def check(self, user="UKIRK", review_only=False, allowed=True, room_error=False):
		policy = mock.MagicMock(review_only=review_only)

		def resolve(config, channel, person):
			if room_error:
				raise safety.SafetyError("room gone")
			return policy

		ns = load_functions(
			{"_recovery_admitted"}, SafetyError=safety.SafetyError, _load_model_config=dict,
			AuthorityPolicy=mock.MagicMock(from_env=lambda: AuthorityPolicy(frozenset({"UKIRK", "UPEER"}), frozenset())),
			_is_peer_bot=lambda person: person == "UPEER", resolve_room_policy=resolve,
			_channel_allowed=lambda channel, channel_type: allowed,
		)
		return ns["_recovery_admitted"]({"channel": "C1", "event": {"user": user, "channel_type": "channel"}})

	def test_only_a_person_still_served_in_a_work_room_is_recovered(self):
		self.assertTrue(self.check())
		self.assertFalse(self.check(user="UGONE"))
		self.assertFalse(self.check(user="UPEER"), "a peer bot is never a person, even if listed")
		self.assertFalse(self.check(review_only=True))
		self.assertFalse(self.check(allowed=False))
		self.assertFalse(self.check(room_error=True))


class RestartWiringTest(unittest.TestCase):
	def setUp(self):
		self.source = BOT.read_text(encoding="utf-8")
		self.process = bot_source("process_message_async")

	def test_every_turn_goes_through_the_journal(self):
		self.assertIn("\nprocess_message_async = _journaled(process_message_async)\n", self.source)

	def test_a_turn_is_marked_running_just_before_either_provider_starts(self):
		self.assertIn("_journal_running('codex')\n                    audit_session_id, fallback_workspace = _run_openai_fallback(", self.process)
		self.assertIn("_journal_running('claude')\n                    _send_to_claude(session, text)\n                    if not wait_for_turn_completion(", self.process)
		self.assertIn("elif fallback_requested:\n                        fallback_started()\n                        _journal_running('codex')", self.process)

	def test_a_forwarded_reply_leaves_the_journal(self):
		self.assertIn("if forward:\n        _journal_forget()", self.process)

	def test_a_restart_turn_skips_routes_the_relevance_rule_the_quick_lane_and_the_queue_note(self):
		self.assertIn("(not peer_turn) and (not restart_resume) and (not thread_message):\n        route_result = _reply_routes.claim(", self.process)
		self.assertIn("(not restart_note) and (not thread_message) and needs_relevance_prefix(", self.process)
		self.assertIn("harness_turn=bool(review or handoff_from or review_notice or peer_turn or forward or restart_note or usage_resume or thread_message)", self.process)
		self.assertIn("restart_resume=None if limit_resume or usage_resume else (restart_resume or {}).get('at')", self.process)
		self.assertIn("turn_limit_resume=(restart_resume or {}).get('at') if limit_resume else None", self.process)

	def test_a_resume_note_never_hands_off_or_steers_but_a_redelivered_message_is_a_persons(self):
		self.assertIn("restart_note = bool((restart_resume or {}).get('note'))", self.process)
		self.assertEqual(2, self.process.count("from_handoff=harness_chained or restart_note"))
		self.assertIn("if session and session.turn_lock.locked() and (peer_turn or restart_note or usage_resume or thread_message):\n                raise _RerouteAfterTurn()", self.process)

	def test_the_exit_signal_freezes_the_journal(self):
		main = bot_source("main")
		signal_handler = main.split("def exit_on_signal")[1].split("signal.signal(")[0]
		self.assertLess(signal_handler.index("_shutting_down.set()"), signal_handler.index("_pr_event_listener.stop_all()"))
		self.assertTrue(signal_handler.rstrip().endswith("sys.exit(0)"))
		self.assertIn("if _shutting_down.is_set():\n        return None", bot_source("_journal"))

	def test_the_status_line_is_journaled_and_startup_recovers_once_ready(self):
		self.assertIn("_journal('set_status', channel, thread_ts, result['ts'])", bot_source("_post_status_line"))
		main = bot_source("main")
		self.assertLess(main.index("interrupted = _journal('start') or []"), main.index("serve_http("))
		self.assertIn("target=_recover_interrupted_turns, args=(interrupted, restarted_at)", main)


class TurnLimitEnvelopeTest(unittest.TestCase):
	def test_a_continuation_runs_as_the_person_but_never_as_an_approver(self):
		authority = AuthorityPolicy(frozenset({"UKIRK"}), frozenset({"UKIRK"}))
		text = build_authority_envelope(authority, sender_id="UKIRK", sender_name="Kirk", channel_id="C1",
		                                permission_mode="auto", message="note", turn_limit_resume="2026-12-12 10:00 PST")
		payload = json.loads(text.split("\n")[1])
		self.assertEqual(("authorized_operator", False), (payload["current_sender"]["authority"], payload["current_sender"]["named_approver"]))
		self.assertEqual("2026-12-12 10:00 PST", payload["turn_limit_resume_at"])
		self.assertNotIn("restart_resume_at", payload, "a continuation is not a restart")

	def test_an_unauthorized_person_gets_no_continuation(self):
		with self.assertRaises(safety.SafetyError):
			build_authority_envelope(AuthorityPolicy(frozenset({"UKIRK"}), frozenset()), sender_id="UGONE", sender_name="x",
			                         channel_id="C1", permission_mode="auto", message="note", turn_limit_resume="now")

	def test_the_harness_prompt_explains_the_continuation(self):
		source = Path(safety.__file__).read_text(encoding="utf-8")
		self.assertIn("A turn whose envelope has turn_limit_resume_at", source)


class StartLimitResumeTest(unittest.TestCase):
	def setUp(self):
		self.turns = []
		self.cancel = threading.Event()
		self.unregistered = []
		self.continuation = {"at": "10:00", "limit": "3h00m", "replaces": "E1", "cancel": self.cancel, "count": 2,
		                     "usage_resumed": True}
		self.pending = {"100.1": self.continuation}
		self.ns = load_functions({"_start_limit_resume"}, TURN_LIMIT_RESUME_NOTE="limit {limit} at {at}",
		                         process_message_async=lambda event, **kwargs: self.turns.append((event, kwargs)),
		                         _register_quick_cancel=lambda thread, cancel, add: self.unregistered.append((thread, cancel, add)),
		                         _live_sessions_lock=threading.Lock(), _limit_resumes=self.pending)
		self.ns["_start_limit_resume"](dict(event("100.2"), files=[{"id": "F1"}]), self.continuation, handoff_from="99.1")
		for _ in range(50):
			if self.unregistered and not self.pending:
				break
			threading.Event().wait(0.02)

	def test_the_continuation_is_the_persons_turn_with_the_note_and_the_original_authority(self):
		[(sent, kwargs)] = self.turns
		self.assertEqual("limit 3h00m at 10:00", sent["text"])
		self.assertEqual("UKIRK", sent["user"], "it runs as the person who started the stopped turn")
		self.assertNotIn("files", sent)
		self.assertEqual("99.1", kwargs["handoff_from"], "a handoff turn keeps its handoff origin")
		self.assertEqual({"at": "10:00", "attempt": 0, "replaces": "E1", "note": True, "turn_limit": True,
		                  "pending": self.continuation, "limit_resumes": 2, "usage_resumed": True}, kwargs["restart_resume"])

	def test_once_the_turn_ends_a_stop_or_a_message_no_longer_reaches_it(self):
		self.assertEqual([("100.1", self.cancel, False)], self.unregistered)
		self.assertEqual({}, self.pending)


class StartLimitResumeFailureTest(unittest.TestCase):
	def test_a_continuation_that_cannot_start_is_released_and_told(self):
		cancel, unregistered, removed, dropped = threading.Event(), [], [], []
		continuation = {"at": "10:00", "limit": "3h00m", "replaces": "E1", "cancel": cancel, "count": 1,
		                "usage_resumed": False}
		pending = {"100.1": continuation}
		broken = mock.MagicMock()
		broken.Thread.return_value.start.side_effect = RuntimeError("can't start new thread")
		ns = load_functions({"_start_limit_resume"}, TURN_LIMIT_RESUME_NOTE="n {limit} {at}", threading=broken,
		                    _register_quick_cancel=lambda thread, c, add: unregistered.append(add),
		                    _live_sessions_lock=threading.Lock(), _limit_resumes=pending,
		                    _journal=lambda method, entry: removed.append((method, entry)),
		                    _drop_limit_resume=lambda restart, sent, reason: dropped.append(reason))
		ns["_start_limit_resume"](event("100.2"), continuation, handoff_from=None)
		self.assertEqual(([False], {}, [("remove", "E1")], ["start_failed"]), (unregistered, pending, removed, dropped))


class NoteThreadWorkTest(unittest.TestCase):
	def test_newer_work_cancels_a_pending_continuation_and_its_journal_entry(self):
		cancel, removed, work_at = threading.Event(), [], {}
		pending = {"100.1": {"cancel": cancel, "entry": "E2"}}
		ns = load_functions({"_note_thread_work"}, time=__import__("time"), _live_sessions_lock=threading.Lock(),
		                    _limit_resumes=pending, _thread_work_at=work_at,
		                    _journal=lambda method, entry: removed.append((method, entry)))
		ns["_note_thread_work"]("100.1")
		self.assertTrue(cancel.is_set())
		self.assertEqual(({}, [("remove", "E2")]), (pending, removed))
		self.assertIn("100.1", work_at)

	def test_work_steered_into_a_running_continuation_keeps_it_and_its_journal_entry(self):
		cancel, removed, work_at = threading.Event(), [], {}
		running = {"cancel": cancel, "entry": "E2", "running": True}
		pending = {"100.1": running}
		ns = load_functions({"_note_thread_work"}, time=__import__("time"), _live_sessions_lock=threading.Lock(),
		                    _limit_resumes=pending, _thread_work_at=work_at,
		                    _journal=lambda method, entry: removed.append((method, entry)))
		ns["_note_thread_work"]("100.1")
		self.assertFalse(cancel.is_set())
		self.assertEqual(({"100.1": running}, [("reset_limit_resumes", "E2")]), (pending, removed),
		                 "its entry stays, with the count reset so a restart keeps the person's reset")
		self.assertIn("100.1", work_at, "its stop still sees that a person joined")


class ProgressBundlesTest(unittest.TestCase):
	def bundles(self, resolve, claim_text=None):
		with tempfile.TemporaryDirectory() as tmp:
			claim = Path(tmp) / "bundle-claim.txt"
			if claim_text is not None:
				claim.write_text(claim_text)
			workspace = mock.MagicMock(root=Path(tmp), bundle_claim_file=claim)
			ns = load_functions({"_progress_bundles"}, Path=Path, SafetyError=SafetyError, resolve_thread_bundle=resolve,
			                    _validated_bundle_path=lambda root, name: Path("/w") / name)
			return ns["_progress_bundles"](workspace)

	def test_the_bound_bundle_and_a_pending_claim(self):
		self.assertEqual([Path("/w/CN-1-a"), Path("/w/CN-2-b")],
		                 self.bundles(lambda workspace: Path("/w/CN-1-a"), "CN-2-b\n"))

	def test_an_unreadable_or_malformed_state_file_reads_as_no_bound_bundle(self):
		for error in (PermissionError("denied"), AttributeError("list"), SafetyError("unsafe")):
			def resolve(workspace, error=error):
				raise error
			self.assertEqual([Path("/w/CN-2-b")], self.bundles(resolve, "CN-2-b"))


class LimitResumeDroppedTest(unittest.TestCase):
	def check(self, cancelled=False, stopped=False, shutting=False, admitted=True, work_at=None, starting=False):
		cancel, shutdown = threading.Event(), threading.Event()
		if cancelled:
			cancel.set()
		if shutting:
			shutdown.set()
		ns = load_functions(
			{"_limit_resume_dropped"}, _shutting_down=shutdown, _live_sessions_lock=threading.Lock(),
			_handoff_stops={"100.1"} if stopped else set(), _recovery_admitted=lambda entry: admitted,
			_thread_work_at={} if work_at is None else {"100.1": work_at},
		)
		self.pending = {"cancel": cancel, "since": 10.0}
		return ns["_limit_resume_dropped"]({"pending": self.pending}, event("100.2"), starting=starting)

	def test_it_runs_when_nothing_changed_since_the_stop(self):
		self.assertIsNone(self.check())
		self.assertNotIn("running", self.pending, "only the last check, as the turn begins, marks it running")

	def test_the_last_check_marks_it_running_unless_newer_work_superseded_it(self):
		self.assertIsNone(self.check(starting=True))
		self.assertTrue(self.pending["running"])
		self.assertEqual("superseded", self.check(work_at=11.0, starting=True))
		self.assertNotIn("running", self.pending)
		for dropped in ({"shutting": True}, {"admitted": False}):
			self.assertIsNotNone(self.check(starting=True, **dropped))
			self.assertNotIn("running", self.pending, "a continuation dropped at its last check is never marked")

	def test_a_stop_a_newer_message_a_shutdown_or_a_revocation_drops_it(self):
		self.assertEqual("cancelled", self.check(cancelled=True))
		self.assertEqual("stopped", self.check(stopped=True))
		self.assertEqual("shutdown", self.check(shutting=True))
		self.assertEqual("not_admitted", self.check(admitted=False))

	def test_work_started_after_the_limit_supersedes_it_but_earlier_work_does_not(self):
		self.assertEqual("superseded", self.check(work_at=11.0), "a message steered in during the stop")
		self.assertIsNone(self.check(work_at=9.0), "the stopped turn's own messages came before the limit")


class DropLimitResumeTest(unittest.TestCase):
	def drop(self, reason):
		slack = mock.MagicMock()
		audit = mock.MagicMock()
		ns = load_functions({"_drop_limit_resume", "_audit_limit_resume_drop"}, slack_client=slack, audit_logger=audit,
		                    _clear_eyes=lambda channel, ts: None, TURN_LIMIT_NOT_CONTINUED_NOTE="codex note")
		ns["_drop_limit_resume"]({}, event("100.2"), reason)
		return slack, audit

	def test_a_drop_is_audited_with_the_person_and_its_reason(self):
		slack, audit = self.drop("cancelled")
		self.assertIn("UKIRK", audit.info.call_args.args)
		self.assertIn("OUTCOME:dropped_%s", audit.info.call_args.args[0])
		self.assertEqual("cancelled", audit.info.call_args.args[-1])
		slack.chat_postMessage.assert_not_called()

	def test_a_codex_routed_or_unstartable_continuation_tells_the_person(self):
		for reason in ("codex", "start_failed"):
			slack, _ = self.drop(reason)
			self.assertEqual("codex note", slack.chat_postMessage.call_args.kwargs["text"])


class LimitResumeReadyTest(unittest.TestCase):
	def check(self, admitted=True, saved=False, alive=True, stopped=False, moved=False, shutting=False, codex=False):
		shutdown = threading.Event()
		if shutting:
			shutdown.set()
		ns = load_functions(
			{"_limit_resume_ready"}, _shutting_down=shutdown, _live_sessions_lock=threading.Lock(),
			_handoff_stops={"100.1"} if stopped else set(), _recovery_admitted=lambda entry: admitted,
			_has_saved_session=lambda thread, provider: saved and provider == "claude",
			_thread_uses_openai=lambda thread: codex,
		)
		session = mock.MagicMock(bundle_moved=moved, stop_done=None if alive else threading.Event())
		session.proc.poll.return_value = None if alive else 0
		return ns["_limit_resume_ready"](event("100.2"), session)

	def test_a_live_or_saved_session_can_be_continued(self):
		self.assertTrue(self.check())
		self.assertTrue(self.check(alive=False, saved=True), "a killed process resumes its saved session")
		self.assertFalse(self.check(alive=False, saved=False), "nothing to continue in")

	def test_a_stop_a_handed_off_bundle_a_shutdown_or_a_person_no_longer_served_blocks_it(self):
		self.assertFalse(self.check(stopped=True))
		self.assertFalse(self.check(moved=True))
		self.assertFalse(self.check(shutting=True))
		self.assertFalse(self.check(admitted=False))
		self.assertFalse(self.check(codex=True), "a Codex session never saw the stopped turn")


class TurnLimitWiringTest(unittest.TestCase):
	def setUp(self):
		self.process = bot_source("process_message_async")

	def test_only_a_persons_work_continues_and_only_after_the_locks_are_released(self):
		self.assertIn("home_base_turn = bool(review or review_notice or peer_turn or thread_message or forward)", self.process)
		self.assertIn("home_base_turn=home_base_turn, resumes=resumes", self.process)
		self.assertIn("continues = limit_outcome == 'continue' and _limit_resume_ready(event, session)", self.process)
		release = self.process.index("_turn_admission.release()")
		self.assertLess(release, self.process.index("_start_limit_resume(event, continuation, handoff_from=handoff_from)"))

	def test_the_continuation_is_armed_only_after_the_person_is_told_and_hands_over_its_journal_entry(self):
		post = self.process.index("+ stop_tail")
		armed = self.process.index("continuation = {")
		self.assertLess(post, armed, "a failed notice post leaves nothing armed")
		self.assertIn("_register_quick_cancel(thread_ts, continuation['cancel'], add=True)", self.process)
		self.assertIn("_limit_resumes[thread_ts] = continuation", self.process)
		self.assertIn("'since': limit_hit_at", self.process)
		self.assertIn("'count': resumes + 1", self.process)
		self.assertIn("_journal_turn.entry = None", self.process[armed:])

	def test_a_newer_person_message_cancels_and_every_wait_is_rechecked(self):
		quick_end = self.process.index("quick_handed_off = True")
		self.assertLess(quick_end, self.process.index("_note_thread_work(thread_ts)"), "only a message that becomes work")
		self.assertLess(self.process.index("thread_ts = forward['thread']"), self.process.index("_note_thread_work(thread_ts)"))
		self.assertEqual(2, self.process.count("dropped = _limit_resume_dropped(restart_resume, event) if limit_resume else None"))
		# The last check, as its turn begins, marks it running so newer work joins it instead of removing it.
		self.assertEqual(1, self.process.count(
			"dropped = _limit_resume_dropped(restart_resume, event, starting=True) if limit_resume else None"))
		self.assertLess(self.process.index("dropped = _limit_resume_dropped("), self.process.index("_drop_limit_resume(restart_resume, event, dropped or 'codex')"))
		spawn = self.process.index("session = _get_or_create_live_session(")
		self.assertLess(self.process.index("held_thread_lock = _take_thread_turn(thread_ts)\n                    dropped ="), spawn)
		self.assertIn("elif quick_handed_off or limit_resume or usage_resume:", self.process)
		self.assertIn("queue_cancel = restart_resume['pending']['cancel'] if limit_resume else quick_cancel", self.process)

	def test_the_count_carries_through_continuations_and_only_a_persons_message_resets_it(self):
		self.assertIn("limit_resume = bool((restart_resume or {}).get('turn_limit'))", self.process)
		self.assertIn("count_from = restart_resume['pending']['since'] if limit_resume else time.monotonic()", self.process)
		self.assertIn("person_joined = _thread_work_at.get(thread_ts, 0.0) > count_from", self.process)
		self.assertIn("resumes = 0 if person_joined else (restart_resume or {}).get('limit_resumes', 0)", self.process)
		# Only a message that becomes a person's work notes thread work; home-base, review and peer turns never do.
		self.assertIn("if not (review or handoff_from or review_notice or peer_turn or restart_resume or thread_message):\n"
		              "        _note_thread_work(thread_ts)", self.process)
		self.assertEqual(1, self.process.count("_note_thread_work("))

	def test_progress_is_read_before_the_stop_note_and_counts_only_posted_agent_text(self):
		outcome = self.process.index("limit_outcome = continues_after_limit(")
		self.assertLess(outcome, self.process.index("+ stop_tail"))
		self.assertIn("progressed=lambda: posted_during_turn or _bundles_progressed(", self.process)
		# Counted before the reporter's stop flush, which posts held narration through on_text.
		limit_hit = self.process.index("limit_hit_at = time.monotonic()")
		counted = self.process.index("posted_during_turn = texts_posted > posted_before")
		self.assertLess(limit_hit, counted)
		self.assertLess(counted, self.process.index("session.reporter.finish(state='stopped')", limit_hit))
		self.assertIn("post_response(channel, text_block, thread_ts=thread_ts)\n        texts_posted += 1", self.process)
		self.assertEqual(1, self.process.count("texts_posted += 1"))
		self.assertLess(self.process.index("posted_before = texts_posted"), self.process.index("_journal_running('claude')"))

	def test_each_turn_starts_with_no_output_seen_and_no_interrupt_pending(self):
		self.assertIn("session._turn_done.clear()\n                    session.turn_output_seen = False\n                    session.interrupting = False", self.process)
		self.assertIn("session.interrupting = True", bot_source("_interrupt_session"))


if __name__ == "__main__":
	unittest.main()
