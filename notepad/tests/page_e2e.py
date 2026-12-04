"""End-to-end test of the notepad page against a temp notepad and a stub bot.
Never touches the live database or the real bot. Every name and item is invented.
Needs flask, waitress and playwright (`playwright install chromium`). Run: python3 tests/page_e2e.py"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
PAGE, STUB = int(os.environ.get("E2E_PAGE_PORT", "8951")), int(os.environ.get("E2E_STUB_PORT", "8961"))
UNDO_MS = 1500         # the page holds "I handled it" and the cross this long so they can be undone
BASE = f"http://127.0.0.1:{PAGE}"
TMP = tempfile.mkdtemp(prefix="notepad-e2e-")
STUB_LOG = os.path.join(TMP, "stub.jsonl")
SESSIONS = os.path.join(TMP, "sessions.json")
CONFIG = os.path.join(TMP, "config.json")
PEOPLE = {"alice": {"slack_user_id": "U0AAAAAAA"}, "bob": {"slack_user_id": "U0BBBBBBB"}}
# the page reads the same config the command does; the ledger path does not exist, so nothing is closed
PAGE_ENV = {"NOTEPAD_CONFIG": CONFIG, "NOTEPAD_CLOSED_LEDGER": os.path.join(TMP, "no-ledger.md"),
            "BOT_SESSIONS_JSON": SESSIONS, "NOTEPAD_PAGE_PORT": str(PAGE)}
OWN_SID = "99999999-8888-4777-8666-555555555555"
SHARED = "11111111-2222-4333-8444-555555555555"
sys.path.insert(0, ROOT)
results = []
LIVE = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""), flush=True)


def wait_up(url):
    for _ in range(60):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except Exception:
            time.sleep(0.1)
    raise SystemExit(f"{url} did not come up")


def post(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Requested-With": "fetch"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def stub_calls():
    if not os.path.exists(STUB_LOG):
        return []
    return [json.loads(l)["body"] for l in open(STUB_LOG) if l.strip()]


class Scenario:
    """A fresh temp db seeded by tests/page_seed.py, and a page server pointed at it."""

    def __init__(self, seed):
        self.db = os.path.join(TMP, f"{seed}-{time.time_ns()}.db")
        env = dict(os.environ, NOTEPAD_DB=self.db, **PAGE_ENV)
        out = subprocess.run([PY, os.path.join(ROOT, "tests/page_seed.py"), seed], env=env, capture_output=True, text=True, check=True)
        self.ids = eval(out.stdout.strip().splitlines()[-1]) if out.stdout.strip() else {}
        env.update(BOT_ACT_URL=f"http://127.0.0.1:{STUB}/command-center/act", UNDO_MS=str(UNDO_MS))
        self.proc = subprocess.Popen([PY, os.path.join(ROOT, "page/server.py")], env=env,
                                     stdout=subprocess.DEVNULL, stderr=open(os.path.join(TMP, "server.err"), "a"))
        LIVE.append(self)
        wait_up(BASE + "/health")
        health = json.loads(urllib.request.urlopen(BASE + "/health").read())
        if self.proc.poll() is not None or health.get("db") != self.db:
            raise SystemExit(f"port {PAGE} is answered by something else; set E2E_PAGE_PORT to a free port")
        os.environ.update(PAGE_ENV, NOTEPAD_DB=self.db)
        import notepad
        self.np = notepad

    def item(self, i):
        return self.np.get_item(i)

    def events(self, i, action=None):
        return self.np.events(item_id=i, action=action)

    def close(self):
        self.proc.terminate()
        self.proc.wait()


def main():
    json.dump({"1790650000.123456": OWN_SID}, open(SESSIONS, "w"))
    json.dump({"people": PEOPLE, "assistant_name": "Robin", "slack_workspace": "example-team"}, open(CONFIG, "w"))
    stub = subprocess.Popen([PY, os.path.join(ROOT, "tests/page_stub_bot.py"), str(STUB)],
                            env=dict(os.environ, STUB_LOG=STUB_LOG), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            run(browser)
            browser.close()
    finally:
        for sc in LIVE:
            if sc.proc.poll() is None:
                sc.proc.terminate()
        stub.terminate()
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    sys.exit(1 if failed else 0)


def phone(browser, block_seen=True, **kw):
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                              device_scale_factor=2, **kw)
    pg = ctx.new_page()
    if block_seen:
        pg.route("**/seen", lambda r: r.abort())
    return ctx, pg


def laptop(browser):
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.route("**/seen", lambda r: r.abort())
    return ctx, pg


def top(pg):
    """The id of the card on top of the deck, or None on the list view."""
    pg.wait_for_timeout(450)          # a card that is flying off or rising
    c = pg.locator(".card.top")
    return int(c.get_attribute("data-id")) if c.count() else None


def open_item(pg, item_id):
    """From wherever the page is, open one item as the top card."""
    pg.wait_for_timeout(450)
    if pg.locator(".card.top").count():
        pg.click("[data-do=home]")
    row = pg.locator(f'.rw[data-id="{item_id}"]')
    if not row.count() and pg.locator("[data-do=someday][aria-expanded=false]").count():
        pg.click("[data-do=someday]")
    row.click()
    pg.wait_for_selector(f'.card.top[data-id="{item_id}"]')
    pg.wait_for_timeout(400)


def swipe(pg, dx):
    """Drag the top card sideways by dx pixels and let go."""
    box = pg.locator(".card.top .cbody").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 60
    pg.mouse.move(x, y)
    pg.mouse.down()
    for i in range(1, 9):
        pg.mouse.move(x + dx * i / 8, y + 2 * i)
        pg.wait_for_timeout(15)
    pg.mouse.up()


def closed_after_undo_window(s, item_id):
    for _ in range(60):
        if s.item(item_id)["status"] != "open":
            return True
        time.sleep(0.1)
    return False


def run(browser):
    # ---- 1. seen marking, and session adoption on load ----
    s = Scenario("full")
    I = s.ids
    ctx, pg = phone(browser, block_seen=False)
    pg.goto(BASE + "/alice")
    w = s.item(I["working"])
    check("load: working item adopts its thread's own session from .sessions.json",
          w["session_id"] == OWN_SID and w["session_is_shared"] == 0, w)
    check("load: adoption logged as session_attached by page:alice",
          any(e["actor"] == "page:alice" for e in s.events(I["working"], "session_attached")))
    check("load: with new items the page opens on the first card, by rank", top(pg) == I["mom"], top(pg))
    pg.wait_for_timeout(2500)
    mom = s.item(I["mom"])
    check("seen: the top card (on screen >1s) gets seen_at", mom["seen_at"], mom)
    check("seen: event item_seen by page:alice",
          [e for e in s.events(I["mom"], "item_seen") if e["actor"] == "page:alice"])
    check("seen: the cards under it are not marked", not s.item(I["hosting"])["seen_at"] and not s.item(I["own"])["seen_at"])
    check("seen: the card does not move while she looks", top(pg) == I["mom"])
    pg.reload()
    pg.click("[data-do=home]")
    check("seen: on the next load it sits under Read, still open", pg.locator(f'.rw[data-kind=open][data-id="{I["mom"]}"]').count() == 1)
    check("headline: counts everything open, and splits it on the second line",
          pg.text_content("#sentence") == "Six things need you."
          and pg.text_content(".home .sub") == "Three are new, one is in progress and two are still open."
          and pg.title().startswith("Six things need you."), (pg.text_content("#sentence"), pg.text_content(".home .sub"), pg.title()))
    ctx.close()
    ctx, pg = phone(browser)
    pg.goto(BASE + "/alice")
    check("seen: the next visit opens on the next unseen card", top(pg) == I["hosting"], top(pg))
    # Later marks the card read without deciding
    ctx.close()
    ctx, pg = phone(browser, block_seen=False)
    pg.goto(BASE + "/alice")
    pg.click("[data-do=next]")
    pg.wait_for_timeout(700)
    check("later: the next card comes up", top(pg) == I["domain"], top(pg))
    check("later: the skipped card is marked seen at once", s.item(I["hosting"])["seen_at"])
    check("later: nothing else changed on it", s.item(I["hosting"])["status"] == "open")
    ctx.close()
    s.close()

    # ---- 2. every control, one by one ----
    s = Scenario("full")
    I = s.ids
    ctx, pg = phone(browser)
    pg.goto(BASE + "/alice")
    pg.wait_for_timeout(500)
    check("layout: no horizontal scroll at 390px (deck)", pg.evaluate("document.documentElement.scrollWidth") <= 390)
    SMALL = """[...document.querySelectorAll('button, input, a')].filter(e => {
        const r = e.getBoundingClientRect(); return r.width && r.height && !e.closest('[hidden],[aria-hidden=true],aside') && getComputedStyle(e).opacity !== '0'
          && (r.height < 40 || r.width < 40); }).map(e => e.outerHTML.slice(0, 80) + ' ' + Math.round(e.getBoundingClientRect().height))"""
    small = pg.evaluate(SMALL)
    check("layout: every tap target on the card view is at least 40px", not small, small)
    check("layout: the card shows both directions before she swipes",
          pg.text_content(".card.top .fl").strip() == "I handled it" and pg.text_content(".card.top .fr").strip() == "Draft replies for me")
    check("layout: the cross is in the card's top right corner",
          pg.evaluate("(() => { const c = document.querySelector('.card.top').getBoundingClientRect(), x = document.querySelector('.card.top .cx').getBoundingClientRect(); return x.right > c.right - 30 && x.top < c.top + 30; })()"))
    check("layout: her own instruction box sits below the card",
          pg.evaluate("document.querySelector('.tell').getBoundingClientRect().top >= document.querySelector('.card.top').getBoundingClientRect().bottom - 1"))

    # swipe right = suggested action; no thread yet -> a clean session, the job's shared session is not forked in
    n0 = len(stub_calls())
    swipe(pg, 40)
    pg.wait_for_timeout(500)
    check("swipe: a short drag does nothing", top(pg) == I["mom"] and len(stub_calls()) == n0)
    swipe(pg, 160)
    pg.wait_for_selector("#toast.on a")
    call = stub_calls()[n0]
    check("swipe right: a clean session, no thread, the job's shared session is not forked in",
          call["fork"] is False and call["session_id"] is None and call["thread_ts"] is None and call["channel"] is None, call)
    check("swipe right: the page sends the whole first message, built from tap-prompt.md",
          call["verbatim"] is True
          and call["instruction"].startswith(f"You're helping Alice make progress on item {I['mom']} of their notepad.")
          and "\nHeading: Mom\nDescription: Her website contact emails have no reply yet.\nDepartment: email\n" in call["instruction"]
          and "{{" not in call["instruction"], call["instruction"])
    check("swipe right: the message carries the suggested action, its instruction and what was clicked",
          "Suggested action: Draft replies for me\n" in call["instruction"] and "draft a reply to each" in call["instruction"]
          and "\n\nAlice clicked - Draft replies for me\n\n" in call["instruction"]
          and call["instruction"].endswith(f'run `notepad done {I["mom"]} --how handled --why "<one line>"`.'), call["instruction"])
    check("swipe right: display is the one line Slack shows, anchor_text names the item",
          call["display"] == "Alice clicked - Draft replies for me"
          and call["anchor_text"] == "Mom: Her website contact emails have no reply yet." and call["dry_run"] is False, call)
    check("swipe right: the body has exactly the fields of the contract",
          sorted(call) == ["anchor_text", "channel", "display", "dry_run", "fork", "instruction", "item_id", "session_id",
                           "thread_ts", "user_id", "verbatim"] and call["item_id"] == I["mom"], sorted(call))
    check("swipe right: user_id is Alice's", call["user_id"] == "U0AAAAAAA")
    m = s.item(I["mom"])
    check("swipe right: item is working with the thread stored", m["status"] == "working" and m["slack_channel"] == "D0STUBDM01" and m["slack_thread_ts"], m)
    href = pg.get_attribute("#toast a", "href")
    check("swipe right: the confirmation links to the thread",
          href == f"https://example-team.slack.com/archives/D0STUBDM01/p{m['slack_thread_ts'].replace('.', '')}", href)
    ev = [e["action"] for e in s.events(I["mom"]) if e["actor"] == "page:alice"]
    check("swipe right: events session_attached and act_started logged", "session_attached" in ev and "act_started" in ev, ev)
    check("swipe right: the next card comes up", top(pg) == I["hosting"], top(pg))

    # text box on Acme Hosting
    n0 = len(stub_calls())
    pg.fill(".tell input", "Just tell me the amount due")
    pg.click(".tell button")
    pg.wait_for_function(f"document.querySelector('.card.top') && document.querySelector('.card.top').dataset.id != '{I['hosting']}'")
    call = stub_calls()[n0]
    check("text box: her words are what was clicked, inside the same template",
          call["display"] == "Alice wrote - Just tell me the amount due"
          and "\n\nAlice wrote - Just tell me the amount due\n\n" in call["instruction"]
          and "Heading: Acme Hosting\n" in call["instruction"] and "Link: https://billing.example.com/invoice\n" in call["instruction"],
          call["instruction"])
    check("text box: item is working", s.item(I["hosting"])["status"] == "working")
    typed = [e for e in s.events(I["hosting"], "act_started") if e["detail"].get("typed")]
    check("text box: act_started event marks typed=true", typed)

    # text box on the working item with a thread -> resume, fork false
    n0 = len(stub_calls())
    open_item(pg, I["working"])
    check("in progress card: shows where the work stands and links the thread",
          "Tests pass." in pg.text_content(".card.top .status") and pg.get_attribute(".card.top .status a", "href").endswith("/D0AAAAAAAAA/p1790650000123456"))
    pg.fill(".tell input", "Approve the copy as is")
    pg.press(".tell input", "Enter")
    pg.wait_for_selector("#toast.on a")
    call = stub_calls()[n0]
    check("resume: thread item sends thread_ts, channel, its own session, fork=false",
          call["thread_ts"] == "1790650000.123456" and call["channel"] == "D0AAAAAAAAA"
          and call["session_id"] == OWN_SID and call["fork"] is False, call)

    # swipe left = I handled it, with an Undo window
    open_item(pg, I["domain"])
    swipe(pg, -160)
    pg.wait_for_selector("#toast.on [data-do=undo]")
    check("swipe left: the notepad is not touched while Undo is on offer", s.item(I["domain"])["status"] == "open")
    pg.click("#toast [data-do=undo]")
    check("undo: the card comes back", top(pg) == I["domain"], top(pg))
    time.sleep(UNDO_MS / 1000 + 0.6)
    check("undo: nothing was written", s.item(I["domain"])["status"] == "open" and not s.events(I["domain"], "item_closed"))
    swipe(pg, -160)
    check("swipe left: after the Undo window the item is closed", closed_after_undo_window(s, I["domain"]))
    pk = s.item(I["domain"])
    check("handled: status dealt_with, closed_how handled", pk["status"] == "dealt_with" and pk["closed_how"] == "handled", pk)
    check("handled: item_closed event by page:alice",
          [e for e in s.events(I["domain"], "item_closed") if e["actor"] == "page:alice" and e["detail"]["how"] == "handled"])

    # cross
    open_item(pg, I["own"])
    check("own note: the card leads with her line and offers no suggestion",
          pg.text_content(".card.top .who").startswith("Book the dentist") and pg.locator(".card.top .fr[disabled]").count() == 1)
    pg.click(".card.top .cx")
    check("cross: after the Undo window the item is dismissed", closed_after_undo_window(s, I["own"]))
    ow = s.item(I["own"])
    check("cross: closed_how dismissed", ow["status"] == "dealt_with" and ow["closed_how"] == "dismissed", ow)
    pg.wait_for_timeout(500)
    check("list: after she has been through the new ones it says so, and names the rest",
          pg.text_content("#sentence") == "Done for now." and "Three are in progress and one is still open." in pg.text_content(".home .sub"), pg.text_content(".home .sub"))
    small = pg.evaluate(SMALL)
    check("layout: every tap target on the list view is at least 40px", not small, small)
    check("layout: no horizontal scroll at 390px (list)", pg.evaluate("document.documentElement.scrollWidth") <= 390)

    # since you last looked
    since = pg.text_content(".since")
    check("since you last looked: an item the agent closed on evidence is named, with why",
          "Example Domains" in since and "The renewal receipt arrived this morning." in since and "Closed by Robin on the evidence" in since, since)
    check("since you last looked: what she closed herself is not repeated", "Old vendor" not in since and "Example Registrar" not in since, since)

    # add box
    pg.fill("#add-line", "Call the accountant about the tax date")
    pg.press("#add-line", "Enter")
    pg.wait_for_selector(".rw[data-kind=someday] >> text=Call the accountant about the tax date")
    added = [i for i in s.np.list_items("alice") if i["line"] == "Call the accountant about the tax date"]
    check("add: item created under Someday, added_by alice, waiting alice, no action",
          added and added[0]["added_by"] == "alice" and added[0]["waiting"] == "alice" and not added[0]["action_label"]
          and added[0]["kind"] == "someday", added)
    check("add: item_added event by page:alice",
          added and [e for e in s.events(added[0]["id"], "item_added") if e["actor"] == "page:alice"])
    code, body = post(BASE + "/alice/items", {"line": "   "})
    check("add: empty line refused with 400", code == 400, (code, body))

    # someday gets the same treatment
    open_item(pg, I["someday"])
    check("someday: opens as a card with the same controls",
          "Someday" in pg.text_content(".card.top .tag") and pg.text_content(".card.top .fr").strip() == "Decide: Pro or free"
          and "Someday" in pg.text_content(".bar .count"))
    n0 = len(stub_calls())
    swipe(pg, 160)
    pg.wait_for_selector("#toast.on a")
    sd = s.item(I["someday"])
    check("someday: swipe right starts the suggestion", len(stub_calls()) == n0 + 1 and sd["status"] == "working", sd)
    check("someday: acting on it moves it out of Someday", sd["kind"] == "needs_you"
          and [e for e in s.events(I["someday"], "item_promoted") if e["actor"] == "page:alice"], sd["kind"])
    open_item(pg, I["somenote"])
    n0 = len(stub_calls())
    swipe(pg, 160)
    pg.wait_for_selector(".card.top .err")
    check("someday note: swipe right with no suggestion starts nothing and says so",
          len(stub_calls()) == n0 and "no suggestion" in pg.text_content(".card.top .err"))
    swipe(pg, -160)
    check("someday note: swipe left closes it", closed_after_undo_window(s, I["somenote"]) and s.item(I["somenote"])["closed_how"] == "handled")

    # failed bot: the read card (Sam)
    post(f"http://127.0.0.1:{STUB}/stub/mode", {"fail": True, "delay": 0})
    before = s.item(I["seen"])
    n_ev = len(s.events(I["seen"]))
    open_item(pg, I["seen"])
    pg.click(".card.top .fr")
    pg.wait_for_selector(".card.top .err")
    msg = pg.text_content(".card.top .err")
    after = s.item(I["seen"])
    check("bot fails: the card comes back with a plain error", msg == "Could not start this. Nothing was changed." and top(pg) == I["seen"], msg)
    check("bot fails: item status unchanged, no thread stored",
          after["status"] == "open" and not after["slack_thread_ts"] and after["updated_at"] == before["updated_at"], after)
    new_ev = [e["action"] for e in s.events(I["seen"])][n_ev:]
    check("bot fails: exactly one act_failed event, nothing else", new_ev == ["act_failed"], new_ev)
    check("bot fails: controls usable again", pg.is_enabled(".card.top .fr"))

    # leaving the page inside the Undo window still saves the close
    post(f"http://127.0.0.1:{STUB}/stub/mode", {"fail": False, "delay": 0})
    pg.click(".card.top .fl")
    pg.wait_for_selector("#toast.on [data-do=undo]")
    pg.goto("about:blank")
    time.sleep(0.5)
    check("leaving the page: a pending 'I handled it' is saved on the way out", s.item(I["seen"])["closed_how"] == "handled", s.item(I["seen"])["status"])

    # bot unreachable
    s.close()
    env = dict(os.environ, NOTEPAD_DB=s.db, BOT_ACT_URL="http://127.0.0.1:1/command-center/act", **PAGE_ENV)
    s.proc = subprocess.Popen([PY, os.path.join(ROOT, "page/server.py")], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    LIVE.append(s)
    wait_up(BASE + "/health")
    note = added[0]["id"]
    code, body = post(f"{BASE}/items/{note}/act", {"text": "Find the date for me"})
    check("bot unreachable: 502, same plain error, status unchanged",
          code == 502 and body["error"] == "Could not start this. Nothing was changed." and s.item(note)["status"] == "open"
          and s.item(note)["kind"] == "someday", (code, body))
    ctx.close()
    s.close()

    # ---- 3. the laptop: the same deck from the keyboard ----
    s = Scenario("full")
    I = s.ids
    ctx, pg = laptop(browser)
    pg.goto(BASE + "/alice")
    check("laptop: no horizontal scroll at 1280px", pg.evaluate("document.documentElement.scrollWidth") <= 1280)
    check("laptop: the queue and the key list sit beside the card",
          pg.is_visible("aside.q") and pg.is_visible("aside.k") and "Draft replies for me" in pg.text_content("aside.k .kr"))
    n0 = len(stub_calls())
    pg.keyboard.press("ArrowRight")
    pg.wait_for_selector("#toast.on a")
    check("keys: right arrow starts the suggestion", len(stub_calls()) == n0 + 1 and s.item(I["mom"])["status"] == "working" and top(pg) == I["hosting"])
    pg.keyboard.press("ArrowLeft")
    pg.wait_for_selector("#toast.on [data-do=undo]")
    check("keys: left arrow is I handled it", top(pg) == I["domain"])
    pg.keyboard.press("z")
    check("keys: Z undoes it", top(pg) == I["hosting"] and s.item(I["hosting"])["status"] == "open")
    pg.keyboard.press("x")
    check("keys: X dismisses", closed_after_undo_window(s, I["hosting"]) and s.item(I["hosting"])["closed_how"] == "dismissed")
    check("keys: the next card is up", top(pg) == I["domain"])
    pg.keyboard.press("ArrowDown")
    check("keys: down arrow is Later", top(pg) == I["own"] and s.item(I["domain"])["status"] == "open")
    n0 = len(stub_calls())
    pg.keyboard.press("/")
    pg.keyboard.type("Find a slot in the second week")
    pg.keyboard.press("Enter")
    pg.wait_for_selector("#toast.on a")
    check("keys: slash focuses the box and Enter sends her instruction",
          len(stub_calls()) == n0 + 1 and stub_calls()[n0]["display"] == "Alice wrote - Find a slot in the second week")
    pg.click(f'aside.q button[data-id="{I["someday"]}"]') if pg.locator(".card.top").count() else open_item(pg, I["someday"])
    check("laptop: someday items open from the queue or the list", top(pg) == I["someday"])
    ctx.close()
    s.close()

    # ---- 4. double tap ----
    s = Scenario("full")
    I = s.ids
    post(f"http://127.0.0.1:{STUB}/stub/mode", {"fail": False, "delay": 1.5})
    n0 = len(stub_calls())
    with ThreadPoolExecutor(4) as ex:
        outs = list(ex.map(lambda _: post(f"{BASE}/items/{I['domain']}/act"), range(4)))
    calls = [c for c in stub_calls()[n0:] if c["item_id"] == I["domain"]]
    check("double tap: four simultaneous POSTs start exactly one session", len(calls) == 1, (len(calls), outs))
    code, body = post(f"{BASE}/items/{I['domain']}/act")
    calls = [c for c in stub_calls()[n0:] if c["item_id"] == I["domain"]]
    check("double tap: a repeat within 30s returns the same thread, no new session",
          code == 200 and body.get("repeat") and len(calls) == 1, (code, body))
    post(f"http://127.0.0.1:{STUB}/stub/mode", {"fail": False, "delay": 1.0})
    ctx, pg = phone(browser)
    pg.goto(BASE + "/alice")
    n0 = len(stub_calls())
    open_item(pg, I["hosting"])
    pg.dblclick(".card.top .fr")
    pg.wait_for_selector("#toast.on a", timeout=10000)
    check("double tap in the browser: one session", len([c for c in stub_calls()[n0:] if c["item_id"] == I["hosting"]]) == 1)
    post(f"http://127.0.0.1:{STUB}/stub/mode", {"fail": False, "delay": 0})
    code, _ = post(f"{BASE}/items/{I['own']}/handled")
    code2, body2 = post(f"{BASE}/items/{I['own']}/handled")
    check("double tap on I handled it: second is a harmless 200", code == 200 and code2 == 200, (code, code2, body2))
    check("double tap on I handled it: one item_closed event", len(s.events(I["own"], "item_closed")) == 1)
    pg.reload()
    pg.wait_for_timeout(400)
    check("closed items never appear", str(I["own"]) not in pg.evaluate("JSON.parse(document.getElementById('data').textContent).items.map(i => i.id).join(',')").split(","))
    code, body = post(f"{BASE}/items/{I['own']}/act")
    check("act on a closed item is refused", code == 409, (code, body))
    ctx.close()

    # who counts as a person looking
    n_open = len(s.np.events(action="page_opened"))
    ctx, pg = phone(browser)
    pg.goto(BASE + "/alice")
    check("page_opened: a headless check is not logged as a person looking", len(s.np.events(action="page_opened")) == n_open)
    ctx.close()
    ctx, pg = phone(browser, user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")
    pg.goto(BASE + "/alice")
    pg.reload()
    opens = s.np.events(action="page_opened")
    check("page_opened: her phone is logged once per visit, as page:alice",
          len(opens) == n_open + 1 and opens[-1]["actor"] == "page:alice", len(opens) - n_open)
    ctx.close()
    s.close()

    # ---- 5. empty state and run warnings ----
    for seed, expect_warn in (("empty", None), ("stale", "The last run finished on"), ("failed", "The last run failed at"),
                              ("running", "has not finished"), ("empty-norun", "")):
        s = Scenario(seed)
        ctx, pg = phone(browser)
        pg.goto(BASE + "/alice")
        warn = pg.locator("#unit .banner--warn")
        if expect_warn == "":
            check("no runs recorded at all: no warning and no run line",
                  warn.count() == 0 and pg.locator(".runbox").count() == 0 and pg.text_content("#sentence") == "All clear.")
        elif expect_warn:
            check(f"warning ({seed}): one plain line at the top",
                  warn.count() == 1 and expect_warn in warn.text_content(), warn.text_content() if warn.count() else None)
        else:
            check("empty: no warning when the run is fresh and ok", warn.count() == 0)
            check("empty: says nobody is waiting", "Nobody is waiting on you." in pg.text_content(".home .sub"))
            check("empty: header says all clear", pg.text_content("#sentence") == "All clear.")
            check("empty: the run is one line, with the details a tap away",
                  "3 emails listed for archiving." in pg.text_content(".runbox summary") and pg.locator(".runbox .stats").count() == 1)
        ctx.close()
        s.close()

    # ---- 6. routes ----
    s = Scenario("full")
    req = urllib.request.Request(BASE + "/", method="GET")
    opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *a, **k: None}))
    try:
        opener.open(req)
        code, loc = 200, None
    except urllib.error.HTTPError as e:
        code, loc = e.code, e.headers.get("Location")
    check("GET / redirects to /alice", code in (301, 302) and loc.endswith("/alice"), (code, loc))
    try:
        urllib.request.urlopen(BASE + "/someone")
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check("unknown person is a 404", code == 404)
    check("GET /bob renders", urllib.request.urlopen(BASE + "/bob").status == 200)
    html = urllib.request.urlopen(BASE + "/alice").read().decode()
    check("no-JS: the page carries a plain form for every control",
          "<noscript>" in html and f'action="/items/{s.ids["domain"]}/handled"' in html and f'action="/items/{s.ids["domain"]}/act"' in html
          and f'action="/items/{s.ids["someday"]}/dismiss"' in html)
    # no-JS fallback: a plain form post redirects back to the page
    req = urllib.request.Request(f"{BASE}/items/{s.ids['domain']}/dismiss", data=b"", method="POST")
    try:
        opener.open(req)
        code = 200
    except urllib.error.HTTPError as e:
        code = e.code
    check("no-JS form post answers 303 back to the page", code == 303 and s.item(s.ids["domain"])["closed_how"] == "dismissed", code)
    s.close()


if __name__ == "__main__":
    main()
