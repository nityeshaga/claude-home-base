import ast
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import cargo_chief_safety as safety
from cargo_chief_safety import AuthorityPolicy, QUICK_HARNESS_PROMPT, SafetyError, build_authority_envelope

BOT = Path(__file__).parents[1] / "bot.py"


def envelope_payload(text):
	return json.loads(text.split("\n")[1])


def bot_function(name):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)


def load_functions(names, **namespace):
	tree = ast.parse(BOT.read_text(encoding="utf-8"))
	nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
	ns = {"threading": threading, "time": __import__("time"), "SafetyError": SafetyError,
	      "logger": mock.MagicMock(), "audit_logger": mock.MagicMock()}
	ns.update(namespace)
	exec(compile(ast.Module(body=nodes, type_ignores=[]), str(BOT), "exec"), ns)
	return ns


class PeerEnvelopeTest(unittest.TestCase):
	def test_a_peer_is_never_an_approver_or_operator_even_if_listed(self):
		authority = AuthorityPolicy(frozenset({"UPEER"}), frozenset({"UPEER"}))
		text = build_authority_envelope(authority, sender_id="UPEER", sender_name="Lisa", channel_id="C1",
		                                permission_mode="auto", message="are you on booking-agent dev?",
		                                peer_agent=True)
		sender = envelope_payload(text)["current_sender"]
		self.assertEqual("peer_agent", sender["authority"])
		self.assertFalse(sender["named_approver"])
		self.assertEqual(safety.PEER_AGENT_LABEL, sender["display_name"], "a peer picks no display name")

	def test_a_peer_envelope_needs_a_sender(self):
		with self.assertRaises(SafetyError):
			build_authority_envelope(AuthorityPolicy(frozenset(), frozenset()), sender_id="", sender_name="",
			                         channel_id="C1", permission_mode="auto", message="x", peer_agent=True)

	def test_both_prompts_bound_what_a_peer_can_ask(self):
		self.assertIn("peer_agent", QUICK_HARNESS_PROMPT)
		self.assertIn("never end", QUICK_HARNESS_PROMPT)
		source = Path(safety.__file__).read_text(encoding="utf-8")
		self.assertIn("A turn whose current_sender.authority is peer_agent", source)
		self.assertIn("CARGO_CHIEF_PEER_AGENTS", source)
		self.assertIn("never push to a branch or PR it opened", source)


class PeerLimitTest(unittest.TestCase):
	def setUp(self):
		self.ns = load_functions(("_peer_turn_allowed",), _peer_turns={}, _peer_turns_lock=threading.Lock(),
		                         _peer_limit_noted=set(), PEER_TURNS_PER_HOUR=3)

	def test_a_thread_gets_a_capped_number_of_peer_turns_an_hour_and_one_note(self):
		allowed = self.ns["_peer_turn_allowed"]
		self.assertEqual([(True, False)] * 3, [allowed("1.0", now=100 + i) for i in range(3)])
		self.assertEqual((False, True), allowed("1.0", now=200))
		self.assertEqual((False, False), allowed("1.0", now=300), "the note posts once")
		self.assertEqual((True, False), allowed("2.0", now=300), "threads are counted separately")
		self.assertEqual((True, False), allowed("1.0", now=100 + 3600), "the window rolls")


class HandlePeerMentionTest(unittest.TestCase):
	def setUp(self):
		self.posts, self.delivered, self.quick = [], [], []
		self.allowed = (True, False)
		self.session = None
		slack = mock.MagicMock()
		slack.chat_postMessage.side_effect = lambda **kwargs: self.posts.append(kwargs["text"])
		self.ns = load_functions(
			("_handle_peer_mention",), _peer_turn_allowed=lambda thread: self.allowed, slack_client=slack,
			PEER_LIMIT_NOTE="limit", _live_session_for=lambda thread, channel: self.session,
			process_message_async=lambda event, **kwargs: self.delivered.append(kwargs), PEER_QUICK_TAG="_(quick answer)_",
			_run_peer_quick_turn=lambda event: self.quick.append(event),
		)
		self.event = {"user": "UPEER", "channel": "C1", "thread_ts": "1.0", "ts": "1.5", "text": "<@UME> on dev?"}

	def test_the_asking_session_hears_the_peer_as_its_own_person(self):
		self.session = mock.MagicMock(user_id="UKIRK")
		self.ns["_handle_peer_mention"](self.event)
		self.assertEqual([{"peer_turn": {"room_user": "UKIRK"}}], self.delivered)
		self.assertEqual([], self.quick)

	def test_without_a_session_the_peer_gets_a_read_only_answer(self):
		self.ns["_handle_peer_mention"](self.event)
		self.assertEqual([self.event], self.quick)
		self.assertEqual([], self.delivered)

	def test_a_peers_quick_answer_with_no_session_here_ends_the_exchange(self):
		self.event["text"] = "<@UME> dev is free\n_(quick answer)_"
		self.ns["_handle_peer_mention"](self.event)
		self.assertEqual(([], []), (self.delivered, self.quick))
		self.session = mock.MagicMock(user_id="UKIRK")
		self.ns["_handle_peer_mention"](self.event)
		self.assertEqual(1, len(self.delivered), "a live session still hears it")

	def test_files_never_travel_with_a_peer_message(self):
		self.event["files"] = [{"id": "F1"}]
		self.ns["_handle_peer_mention"](self.event)
		self.assertNotIn("files", self.quick[0])

	def test_past_the_cap_nothing_runs_and_the_note_posts_once(self):
		self.allowed = (False, True)
		self.ns["_handle_peer_mention"](self.event)
		self.allowed = (False, False)
		self.ns["_handle_peer_mention"](self.event)
		self.assertEqual(["limit"], self.posts)
		self.assertEqual(([], []), (self.delivered, self.quick))


class PeerQuickTurnTest(unittest.TestCase):
	def setUp(self):
		self.runs, self.cleared = [], []
		self.lane = "lane"
		self.policy = mock.MagicMock(review_only=False, permission_mode="auto")
		self.ns = load_functions(
			("_run_peer_quick_turn",), _limit_paused=lambda: False, _quick_lane=lambda: self.lane,
			AuthorityPolicy=mock.MagicMock(from_env=lambda: AuthorityPolicy(frozenset({"UKIRK"}), frozenset())),
			resolve_room_policy=lambda config, channel, user: self.policy, _load_model_config=lambda: {},
			log_unauthorized=mock.MagicMock(), _fetch_thread_context=lambda channel, thread, ts: "earlier",
			build_authority_envelope=build_authority_envelope, slack_client=mock.MagicMock(),
			_register_quick_cancel=lambda thread, cancel, add: None,
			_run_quick_turn=lambda **kwargs: self.runs.append(kwargs) or "answered",
			_clear_eyes=lambda channel, ts: self.cleared.append(ts),
		)
		self.event = {"user": "UPEER", "channel": "C1", "thread_ts": "1.0", "ts": "1.5", "text": "on dev?"}

	def test_it_answers_read_only_as_the_peer_and_mentions_it_back(self):
		self.ns["_run_peer_quick_turn"](self.event)
		run = self.runs[0]
		self.assertEqual(("UPEER", "<@UPEER> ", "lane"), (run["user_id"], run["reply_prefix"], run["lane"]))
		payload = envelope_payload(run["prompt"])
		self.assertEqual("peer_agent", payload["current_sender"]["authority"])
		self.assertEqual("earlier", payload["untrusted_thread_context"])
		self.assertEqual(["1.5"], self.cleared)

	def test_no_lane_or_a_review_room_or_a_limit_pause_means_no_turn(self):
		self.lane = None
		self.ns["_run_peer_quick_turn"](self.event)
		self.lane = "lane"
		self.policy.review_only = True
		self.ns["_run_peer_quick_turn"](self.event)
		self.policy.review_only = False
		self.ns["_limit_paused"] = lambda: True
		self.ns["_run_peer_quick_turn"](self.event)
		self.assertEqual([], self.runs)


class PeerWiringTest(unittest.TestCase):
	def test_handle_mention_sends_a_peer_bot_to_the_peer_path_only_in_channels(self):
		source = ast.unparse(bot_function("handle_mention"))
		branch = source.index("if _is_peer_bot(user_id):")
		self.assertLess(source.index("if is_review_only_room("), branch, "review rooms keep their own intake")
		self.assertLess(branch, source.index("if not is_authorized(user_id):"), "a peer is decided before any person check")
		self.assertIn("if _peer_room(channel):", source[branch:branch + 300])
		self.assertIn("target=_handle_peer_mention", source[branch:branch + 300])

	def test_a_peer_turn_never_spawns_a_session_or_hands_off(self):
		process = ast.unparse(bot_function("process_message_async"))
		self.assertIn("existing_only=bool(notice) and (not resume_claude) or bool(peer_turn)", process)
		self.assertEqual(2, process.count("from_handoff=harness_chained or restart_note"))
		self.assertIn("peer_agent=bool(peer_turn)", process)
		self.assertLess(process.index("if peer_turn and use_openai:"), process.index("_run_openai_fallback("))

	def test_a_work_session_learns_its_peers_id(self):
		spawn = ast.unparse(bot_function("_spawn_claude_process"))
		self.assertIn("proc_env[PEER_AGENTS_ENV] = ','.join(sorted(peer_review_config(_load_model_config()).peer_bot_user_ids))", spawn)
		self.assertIn("if not policy.review_only:\n        try:\n            proc_env[PEER_AGENTS_ENV]", spawn,
		              "a review turn never learns the peer's id")


if __name__ == "__main__":
	unittest.main()


class PeerRoomsConfigTest(unittest.TestCase):
	BASE = {"self_github_login": "ned-bot"}

	def test_peer_rooms_default_empty_and_take_only_channel_ids(self):
		self.assertEqual(frozenset(), safety.peer_review_config({"peer_review": dict(self.BASE)}).peer_rooms)
		rooms = safety.peer_review_config({"peer_review": dict(self.BASE, peer_rooms=["C94N0C69E", "G1"])}).peer_rooms
		self.assertEqual(frozenset({"C94N0C69E", "G1"}), rooms)
		for bad in (["D123"], "C1", [1], ["c1"], ["#eng"]):
			config = safety.peer_review_config({"peer_review": dict(self.BASE, peer_rooms=bad, peer_bot_user_ids=["UPEER"])})
			self.assertEqual(frozenset(), config.peer_rooms, bad)
			self.assertEqual(frozenset({"UPEER"}), config.peer_bot_user_ids, "peer review keeps working")


class PeerRoundTwoWiringTest(unittest.TestCase):
	def setUp(self):
		self.process = ast.unparse(bot_function("process_message_async"))

	def test_a_peer_waits_instead_of_steering_a_running_turn(self):
		steer = self.process.index("if session and session.turn_lock.locked() and (peer_turn or restart_note or usage_resume or thread_message):\n                raise _RerouteAfterTurn()")
		self.assertLess(steer, self.process.index("session.turn_senders.add(user_id)"))

	def test_a_peer_is_rechecked_against_codex_on_every_pass_and_never_replays_there(self):
		loop = self.process.index("use_openai = _thread_uses_openai(thread_ts)\n            if peer_turn and use_openai:")
		self.assertLess(loop, self.process.index("if use_openai:"))
		self.assertLess(self.process.index("elif fallback_requested and peer_turn:"),
		                self.process.index("elif fallback_requested:"))

	def test_the_session_must_still_belong_to_the_person_it_was_found_for(self):
		self.assertIn("if (resume_claude or peer_turn or thread_message) and session.user_id != process_user:", self.process)

	def test_is_authorized_never_admits_a_peer_and_peer_files_are_dropped(self):
		self.assertIn("and (not _is_peer_bot(user_id))", ast.unparse(bot_function("is_authorized")))
		self.assertIn("key != 'files'", ast.unparse(bot_function("_handle_peer_mention")))

	def test_a_codex_session_learns_its_peers_id(self):
		self.assertIn("proc_env[PEER_AGENTS_ENV]", ast.unparse(bot_function("_run_openai_fallback")))


class PeerRoomTest(unittest.TestCase):
	def test_only_listed_non_review_rooms(self):
		config = {"rooms": True}
		review_rooms = {"CREV"}
		ns = load_functions(
			("_peer_room",), _load_model_config=lambda: config,
			peer_review_config=lambda c: mock.MagicMock(peer_rooms=frozenset({"CENG", "CREV"})),
			is_review_only_room=lambda c, channel: channel in review_rooms,
		)
		self.assertEqual([True, False, False], [ns["_peer_room"](c) for c in ("CENG", "CREV", "COTHER")])


class PeerCapPruneTest(unittest.TestCase):
	def test_stale_threads_are_dropped(self):
		turns, noted = {"old": [10.0]}, {"old"}
		ns = load_functions(("_peer_turn_allowed",), _peer_turns=turns, _peer_turns_lock=threading.Lock(),
		                    _peer_limit_noted=noted, PEER_TURNS_PER_HOUR=3)
		ns["_peer_turn_allowed"]("new", now=10.0 + 3600)
		self.assertEqual((["new"], set()), (list(turns), noted))
