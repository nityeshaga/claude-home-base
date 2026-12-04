"""Seed a TEMP notepad for the page tests. Refuses to touch the live database.
Every name, address and item here is invented.
Usage: NOTEPAD_DB=/tmp/x.db python3 tests/page_seed.py [full|empty|stale|failed|running|empty-norun]"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import notepad  # noqa: E402

assert os.environ.get("NOTEPAD_DB") and os.path.realpath(os.environ["NOTEPAD_DB"]) != os.path.realpath(notepad.DEFAULT_DB), "temp db only"
which = sys.argv[1] if len(sys.argv) > 1 else "full"
A = "agent:email"
SHARED = "11111111-2222-4333-8444-555555555555"

ids = {}
if which == "full":
    ids["mom"] = notepad.add_item(
        "alice", "Her website contact emails have no reply yet.", added_by=A, waiting="Mom", department="email",
        action_label="Draft replies for me",
        action_instruction="Read the three unanswered contact-form emails on Mom's website and draft a reply to each in her voice. Do not send.",
        waiting_since="2026-09-22", rank=10, source_ref="gmail-thread:mom-site", session_id=SHARED, session_is_shared=True)["id"]
    ids["hosting"] = notepad.add_item(
        "alice", "The card payment failed. Update the card to keep the server running.", added_by=A, waiting="Acme Hosting",
        department="email", action_label="Find which card failed",
        action_instruction="Read the Acme Hosting payment emails and tell me which card failed, the amount, and the date the server gets suspended.",
        link_url="https://billing.example.com/invoice", waiting_since="2026-09-27", rank=20,
        source_ref="gmail-thread:hosting-pay", session_id=SHARED, session_is_shared=True)["id"]
    ids["domain"] = notepad.add_item(
        "alice", "The renewal for example.org failed. The domain expires on 14 Oct.", added_by=A, waiting="Example Registrar",
        department="email", action_label="Check the renewal for me",
        action_instruction="Find out why the auto-renewal for example.org failed and what I need to do before 14 Oct.",
        waiting_since="2026-09-29", rank=30, source_ref="gmail-thread:registrar", session_id=SHARED, session_is_shared=True)["id"]
    ids["own"] = notepad.add_item("alice", "Book the dentist for the second week of October.",
                                  added_by="alice", actor="alice", waiting_since="2026-09-28")["id"]
    ids["working"] = notepad.add_item(
        "alice", "The export PR needs your review before it can merge.", added_by="agent:developer",
        waiting="Developer agent", action_label="Review the PR with me",
        action_instruction="Walk me through the export PR and the open question on the confirmation copy.",
        waiting_since="2026-09-26", rank=15, session_id=SHARED, session_is_shared=True)["id"]
    notepad.attach_session(ids["working"], channel="D0AAAAAAAAA", thread_ts="1790650000.123456", status="working",
                           actor="seed")
    notepad.update_item(ids["working"], standing="Tests pass. It waits on your call about the confirmation screen copy.",
                        actor="seed")
    ids["seen"] = notepad.add_item(
        "alice", "Sam asked for the Q4 deck by Friday.", added_by=A, waiting="Sam at Northwind",
        department="email", action_label="Draft the reply to Sam",
        action_instruction="Draft a short reply to Sam confirming the deck by Friday.", waiting_since="2026-09-25",
        rank=40, source_ref="gmail-thread:ravi")["id"]
    notepad.mark_seen(ids["seen"], actor="seed")
    # someday: one from the email agent with a suggestion, one of her own notes
    ids["someday"] = notepad.add_item(
        "alice", "The chat Pro trial ended, and older messages are locked.", added_by=A, waiting="Team chat workspace",
        department="email", kind="someday", action_label="Decide: Pro or free",
        action_instruction="Lay out what Pro costs and what the free plan locks, and recommend one.",
        waiting_since="2026-09-22", rank=70, source_ref="gmail-thread:slack-trial", session_id=SHARED, session_is_shared=True)["id"]
    ids["somenote"] = notepad.add_item("alice", "Look into a faster search index.", added_by="alice", actor="alice",
                                       kind="someday", waiting_since="2026-09-30")["id"]
    # closed without her: one by the email agent on evidence, one by herself on the page
    ids["closed_ev"] = notepad.add_item(
        "alice", "The domain renewal failed.", added_by=A, waiting="Example Domains (example.com)", department="email",
        action_label="Renew it", action_instruction="Renew example.com.", waiting_since="2026-09-20", rank=50,
        source_ref="gmail-thread:example-domains")["id"]
    notepad.close_item(ids["closed_ev"], "evidence", why="The renewal receipt arrived this morning.", actor="agent:email")
    ids["closed_page"] = notepad.add_item(
        "alice", "An old invoice.", added_by=A, waiting="Old vendor", department="email", action_label="Pay it",
        action_instruction="Pay the invoice.", waiting_since="2026-09-20", rank=50, source_ref="gmail-thread:oldvendor")["id"]
    notepad.close_item(ids["closed_page"], "handled", why="from the notepad page", actor="page:alice")

if which == "stale":
    # a run that finished 30 hours ago: shift the module's clock, still writing through notepad.py
    from datetime import datetime, timedelta
    notepad.now = lambda: (datetime.now().astimezone() - timedelta(hours=30)).isoformat(timespec="seconds")
if which != "empty-norun":
    run = notepad.start_run("email", "alice", model="claude-opus-5-5", effort="medium", mode="list-only", actor="seed")
    if which == "full":
        mails = [("Substack", "Your weekly reader digest"), ("LinkedIn", "You appeared in 14 searches this week"),
                 ("Foodcart", "Your order is on its way"), ("Notion", "What's new in Notion 3.2"),
                 ("Example Bank", "Your e-statement for September"), ("Medium Daily Digest", "Stories picked for you"),
                 ("Dinnerly", "50% off tonight only"), ("Google Photos", "Relive this day in 2024"),
                 ("X", "Trending near you"), ("Product Hunt", "Top products of the week"),
                 ("Uber", "Your Tuesday evening trip"), ("GitHub", "[example/widgets] 3 new stars")]
        for frm, subj in mails:
            notepad.log_event("email_would_archive", actor="agent:email", run_id=run,
                              detail={"id": f"m-{frm.lower()[:6]}", "from": frm, "subject": subj,
                                      "reason": "Newsletter or notification. Nobody is waiting."})
    if which in ("full", "empty", "stale"):
        notepad.finish_run(run, status="ok", seconds=372, tokens_in=1_284_512, tokens_out=38_406,
                           tokens_cache_read=1_190_000, tokens_cache_write=80_000, subagents=7, cost_usd=4.12,
                           emails_archived=0 if which == "full" else 3, actor="seed")
    elif which == "failed":
        notepad.finish_run(run, status="failed", seconds=90, note="seed: failed run", actor="seed")
    # 'running' leaves it running
print(ids)
