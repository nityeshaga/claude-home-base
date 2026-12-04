// The notepad page as a deck of cards.
// Left = I handled it. Right = the suggested action. Cross = dismiss. The box under the card = your own instruction.
// On a laptop the arrow keys do the same. All data comes from the JSON block the server prints; every change is a POST.
(() => {
  const D = JSON.parse(document.getElementById("data").textContent);
  const items = D.items, someday = D.someday, AI = D.assistant || "Your AI";
  const W = ["No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve"];
  const $ = (s) => document.querySelector(s);
  const unit = $("#unit");
  const esc = (t) => String(t == null ? "" : t).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const words = (n) => W[n] || String(n);
  const tally = { started: 0, handled: 0, dismissed: 0 };
  let view = "home", deckKind = "needs", queue = [], pos = 0, decided = {}, busy = false, errs = {};
  let somedayOpen = false, runOpen = false, enter = "fresh", toastT, justDragged = false, pending = null, seenT;

  const AR = {
    l: '<svg class="ar" viewBox="0 0 20 20" aria-hidden="true"><path d="M16 10H4M9 5l-5 5 5 5"/></svg>',
    r: '<svg class="ar" viewBox="0 0 20 20" aria-hidden="true"><path d="M4 10h12M11 5l5 5-5 5"/></svg>',
    n: '<svg class="ar" viewBox="0 0 20 20" aria-hidden="true"><path d="M7.5 4.5L13 10l-5.5 5.5"/></svg>',
  };
  const find = (id) => items.find((x) => x.id === id) || someday.find((x) => x.id === id);
  const cur = () => find(queue[pos]);
  const groups = () => ({
    needs: items.filter((x) => x.state === "new"),
    moving: items.filter((x) => x.state === "moving"),
    open: items.filter((x) => x.state === "open"),
  });
  // The count is everything open on the notepad. The second line splits it.
  function headline() {
    const g = groups(), n = g.needs.length, m = g.moving.length, k = g.open.length, total = n + m + k, lc = (x) => words(x).toLowerCase();
    if (!total) return { h: "All clear.", sub: "Nobody is waiting on you." };
    const parts = [];
    if (n && n < total) parts.push((n === 1 ? "one is" : lc(n) + " are") + " new");
    if (m) parts.push((m === 1 ? "one is" : lc(m) + " are") + " in progress");
    if (k) parts.push((k === 1 ? "one is" : lc(k) + " are") + " still open");
    let sub = parts.length > 2 ? parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1] : parts.join(" and ");
    sub = sub ? sub.charAt(0).toUpperCase() + sub.slice(1) + "." : "";
    return { h: words(total) + (total === 1 ? " thing needs you." : " things need you."), sub };
  }

  async function post(url, body, keepalive) {
    const opts = { method: "POST", headers: { "X-Requested-With": "fetch", "Accept": "application/json" }, keepalive: !!keepalive };
    if (body) opts.body = body;
    try {
      const r = await fetch(url, opts);
      const data = await r.json().catch(() => ({}));
      return { ok: r.ok && data.ok, status: r.status, data };
    } catch (e) { return { ok: false, status: 0, data: {} }; }
  }
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));

  // ---------- drawing ----------
  function banner() { return D.warning ? '<div class="banner banner--warn" role="alert">' + esc(D.warning) + "</div>" : ""; }
  function tagOf(it) {
    if (it.state === "moving") return '<p class="tag tag--moving"><i></i>' + (it.justStarted ? "Started just now" : "In progress") + "</p>";
    if (it.mine) return '<p class="tag tag--plain">' + (it.some ? "Someday, your note" : "Your note") + "</p>";
    if (it.some) return '<p class="tag tag--plain">Someday</p>';
    if (it.urgent) return '<p class="tag tag--urgent"><i></i>Urgent</p>';
    return '<p class="tag tag--plain"></p>';
  }
  function card(it, cls) {
    const top = cls.indexOf("top") >= 0;
    const waited = !it.since ? "" : it.mine ? "Noted " + it.since : it.some ? "On your notepad since " + it.since
      : it.days === 0 ? "Since today" : "Waiting " + it.age + ", since " + it.since;
    const note = [it.mine ? "" : it.note, waited].filter(Boolean).map(esc).join(". ");
    let h = '<article class="card ' + cls + '" data-id="' + it.id + '"' + (top ? "" : ' aria-hidden="true"') + ">"
      + '<div class="stamp stamp--r">Do it</div><div class="stamp stamp--l">Handled</div>'
      + '<button class="cx" data-do="dismiss" aria-label="Dismiss" title="Dismiss"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9"/></svg></button>'
      + '<div class="cbody">' + tagOf(it) + '<h1 class="who' + (it.mine && it.line.length > 34 ? " who--long" : "") + '">' + esc(it.mine ? it.line : it.name) + "</h1>"
      + (note ? '<p class="note">' + note + ".</p>" : "") + (it.mine ? "" : '<p class="line">' + esc(it.line) + "</p>");
    if (it.quote) h += '<p class="quote">You said: “' + esc(it.quote) + "”</p>";
    if (it.link) h += '<div><a class="ext" href="' + esc(it.link.url) + '" target="_blank" rel="noopener">' + esc(it.link.label) + "</a></div>";
    if (it.standing) h += '<p class="status">' + (it.standing.at ? "<b>" + esc(it.standing.at) + ".</b> " : "") + esc(it.standing.text)
      + (it.thread ? ' <a href="' + esc(it.thread) + '" target="_blank" rel="noopener">Open the Slack thread</a>' : "") + "</p>";
    if (top && errs[it.id]) h += '<p class="err" role="alert">' + esc(errs[it.id]) + "</p>";
    return h + '</div><div class="cfoot"><button class="fl" data-do="handled">' + AR.l + "<span>I handled it</span></button>"
      + (it.action ? '<button class="fr" data-do="act"><span>' + esc(it.action) + "</span>" + AR.r + "</button>"
                   : '<button class="fr" disabled><span>No suggestion. Type below.</span></button>')
      + "</div></article>";
  }
  function sideQueue() {
    const g = groups(), id = queue[pos];
    const sec = (label, list, kind) => list.length ? "<h2>" + label + "</h2>" + list.map((it) =>
      '<button data-do="open" data-kind="' + kind + '" data-id="' + it.id + '" class="' + (it.id === id ? "cur" : "") + '"><span>' + esc(it.mine ? it.line : it.name)
      + "</span><i>" + (it.mine ? "" : kind === "someday" ? esc(it.since) : esc(it.age)) + "</i></button>").join("") : "";
    return '<aside class="q">' + sec("Needs you", g.needs, "needs") + sec("In progress", g.moving, "moving") + sec("Read, still open", g.open, "open") + sec("Someday", someday, "someday") + "</aside>";
  }
  function sideKeys(it) {
    const single = queue.length === 1;
    return '<aside class="k"><button class="kl" data-do="handled"><kbd>←</kbd>I handled it</button>'
      + (it.action ? '<button class="kr" data-do="act"><kbd>→</kbd>' + esc(it.action) + "</button>" : "")
      + '<button data-do="dismiss"><kbd>X</kbd>Dismiss</button>'
      + '<button data-do="next"><kbd>↓</kbd>' + (single ? "Back to the list" : "Later") + "</button>"
      + '<button data-do="focus"><kbd>/</kbd>Type an instruction</button>'
      + '<button data-do="undo"><kbd>Z</kbd>Undo</button>'
      + "<p>You can also drag the card left or right with the mouse.</p></aside>";
  }
  function deck() {
    const it = cur(), single = queue.length === 1;
    const behind = queue.slice(pos + 1, pos + 3).map(find).filter(Boolean);
    let h = sideQueue() + '<div class="mid"><div class="bar"><button class="tbtn" data-do="home">' + esc(D.short_date) + '</button><span class="sp"></span>'
      + (single ? "" : '<span class="count">' + (deckKind === "someday" ? "Someday, " : "") + (pos + 1) + " of " + queue.length + "</span>")
      + '<button class="later" data-do="next">' + (single ? "List" : "Later") + AR.n + "</button></div>";
    if (!single) h += '<div class="segs">' + queue.map((q, i) => '<i class="' + (i === pos ? "cur" : decided[q] && decided[q] !== "later" ? "done" : "") + '"></i>').join("") + "</div>";
    h += banner() + '<div class="stack"><div class="glow glow--l"></div><div class="glow glow--r"></div>'
      + behind.slice().reverse().map((b, i, arr) => card(b, "under" + (arr.length - i))).join("") + card(it, "top " + enter) + "</div>"
      + '<form class="tell" data-do="tell"><label class="sr" for="tell">Tell ' + esc(AI) + ' what to do</label><input id="tell" type="text" autocomplete="off" enterkeyhint="send" placeholder="'
      + esc(it.action ? "Or tell " + AI + " what to do instead" : "Tell " + AI + " what to do with this") + '"><button type="submit" disabled>Send</button></form>'
      + '<p class="hintm">Swipe left if you handled it. Swipe right to let ' + esc(AI) + ' do it.</p></div>' + sideKeys(it);
    return h;
  }
  function rows(list, kind) {
    return '<div class="rows">' + list.map((it) => {
      const second = kind === "moving" && it.standing ? (it.standing.at ? esc(it.standing.at) + ". " : "") + esc(it.standing.text)
        : it.mine ? "Your note" + (it.since ? ", " + esc(it.since) : "") : esc(it.line);
      return '<button class="rw" data-do="open" data-id="' + it.id + '" data-kind="' + kind + '">' + (kind === "moving" ? '<i class="led"></i>' : kind === "needs" ? '<i class="led o"></i>' : "")
        + '<span class="a"><b>' + esc(it.mine ? it.line : it.name) + "</b><span>" + second + '</span></span><span class="dd">' + (it.mine ? "" : kind === "someday" ? esc(it.since) : esc(it.age)) + "</span></button>";
    }).join("") + "</div>";
  }
  function runBox() {
    const r = D.run; if (!r || !r.line) return "";
    let h = '<details class="runbox' + (r.bad ? " bad" : "") + '"' + (runOpen ? " open" : "") + "><summary><i></i>" + esc(r.line) + " <u>Details</u></summary>"
      + '<dl class="stats"><div><dt>Time</dt><dd>' + esc(r.time || "–") + "</dd></div><div><dt>Tokens in / out</dt><dd>" + esc(r.tokens_in || "–") + " / " + esc(r.tokens_out || "–") + "</dd></div>"
      + "<div><dt>Sub-agents</dt><dd>" + (r.subagents == null ? "–" : esc(r.subagents)) + "</dd></div>"
      + (r.email_count == null ? "" : "<div><dt>Emails " + esc(r.email_verb) + "</dt><dd>" + esc(r.email_count) + "</dd></div>") + "</dl>";
    if (r.emails && r.emails.length) h += '<ul class="emails">' + r.emails.map((m) => "<li><b>" + esc(m.from) + "</b><span>" + esc(m.subject) + "</span>" + (m.reason ? "<span>" + esc(m.reason) + "</span>" : "") + "</li>").join("") + "</ul>";
    return h + "</details>";
  }
  function home() {
    const g = groups(), hd = headline(), did = tally.started + tally.handled + tally.dismissed;
    let head = hd.h, sub = hd.sub;
    if (did && !g.needs.length) {
      head = "Done for now.";
      const p = [];
      if (tally.started) p.push("started " + words(tally.started).toLowerCase());
      if (tally.handled) p.push("handled " + words(tally.handled).toLowerCase());
      if (tally.dismissed) p.push("dismissed " + words(tally.dismissed).toLowerCase());
      sub = "You " + p.join(p.length > 2 ? ", " : " and ").replace(/, ([^,]*)$/, " and $1") + "." + (hd.sub && hd.h !== "All clear." ? " " + hd.sub : "");
    }
    let h = '<div class="bar"><span>' + esc(D.date) + "</span></div>" + banner() + '<div class="home"><h1 id="sentence">' + esc(head) + "</h1>" + (sub ? '<p class="sub">' + esc(sub) + "</p>" : "");
    if (g.needs.length) h += '<h2 class="sec-h">Needs you</h2>' + rows(g.needs, "needs") + '<button class="big" data-do="go" data-kind="needs">' + (g.needs.length === 1 ? "Look at it" : "Swipe through all " + words(g.needs.length).toLowerCase()) + "</button>";
    if (g.moving.length) h += '<h2 class="sec-h">In progress</h2>' + rows(g.moving, "moving");
    if (g.open.length) h += '<h2 class="sec-h">Read, still open</h2>' + rows(g.open, "open") + (g.open.length > 1 ? '<button class="big big--q" data-do="go" data-kind="open">Swipe through these ' + words(g.open.length).toLowerCase() + "</button>" : "");
    if (D.since.length) h += '<h2 class="sec-h">Since you last looked</h2><ul class="since">' + D.since.map((r) => "<li><b>" + esc(r.who) + ".</b> " + esc(r.text)
      + (r.thread ? ' <a href="' + esc(r.thread) + '" target="_blank" rel="noopener">Open the thread</a>' : "") + '<span class="why">' + esc(r.label) + "</span></li>").join("") + "</ul>";
    h += '<div class="foot"><form class="add" data-do="add"><label class="sr" for="add-line">Add a note to your notepad</label><input id="add-line" type="text" autocomplete="off" enterkeyhint="done" maxlength="500" placeholder="Add a note to your notepad"><button type="submit" disabled>Add</button></form>';
    if (someday.length) h += '<button class="some-t" data-do="someday" aria-expanded="' + somedayOpen + '">Someday <span>' + someday.length + (somedayOpen ? ", hide" : ", show") + "</span></button>"
      + (somedayOpen ? rows(someday, "someday") + '<button class="big big--q" data-do="go" data-kind="someday">' + (someday.length === 1 ? "Look at it" : "Swipe through these " + words(someday.length).toLowerCase()) + "</button>" : "");
    return h + runBox() + "</div></div>";
  }
  function render() {
    const isDeck = view === "deck" && queue.length && cur();
    unit.className = "unit " + (isDeck ? "deck" : "list");
    unit.innerHTML = isDeck ? deck() : home();
    enter = "";
    watchSeen();
  }

  // ---------- moving through the deck ----------
  function start(kind, id) {
    const g = groups();
    const list = kind === "needs" ? g.needs : kind === "open" ? g.open : kind === "someday" ? someday : null;
    queue = list ? list.map((x) => x.id) : [id];
    deckKind = kind; pos = Math.max(0, queue.indexOf(id)); decided = {}; view = queue.length ? "deck" : "home"; enter = "fresh";
  }
  function advance(how) {
    const id = queue[pos]; if (how) decided[id] = how;
    if (pos + 1 < queue.length) { pos++; enter = "rise"; } else { view = "home"; }
    render(); if (view === "home") window.scrollTo(0, 0);
  }
  function toast(html, ms) { const t = $("#toast"); const cut = html.search(/ <(a|button)[ >]/); t.innerHTML = cut < 0 ? "<span>" + html + "</span>" : "<span>" + html.slice(0, cut) + "</span>" + html.slice(cut + 1); t.classList.add("on"); clearTimeout(toastT); toastT = setTimeout(() => t.classList.remove("on"), ms || 5000); }
  function hideToast() { clearTimeout(toastT); $("#toast").classList.remove("on"); }
  function fly(dir) {
    const c = document.querySelector(".card.top"); if (!c) return;
    c.classList.remove("dragging", "settle", "rise", "fresh", "back", "backr", "shake"); c.classList.add("fly");
    const far = Math.max(520, window.innerWidth);
    if (dir === "right") { c.querySelector(".stamp--r").style.opacity = 1; c.style.transform = "translate(" + far + "px,30px) rotate(20deg)"; }
    else if (dir === "left") { c.querySelector(".stamp--l").style.opacity = 1; c.style.transform = "translate(" + -far + "px,30px) rotate(-20deg)"; }
    else if (dir === "up") { c.style.transform = "translateY(-60px) scale(.86)"; c.style.opacity = 0; }
    else { c.style.transform = "translateY(26px) scale(.9)"; c.style.opacity = 0; }
  }
  // seen: the top card on screen for one second. It moves to "Read, still open" on the next load, not now.
  function markSeen(it) { if (it.state === "new" && !it.seenSent) { it.seenSent = true; post("/items/" + it.id + "/seen"); } }
  function watchSeen() {
    clearTimeout(seenT);
    if (view !== "deck") return;
    const it = cur();
    if (it && it.state === "new" && !it.seenSent) seenT = setTimeout(() => { if (view === "deck" && cur() === it && document.visibilityState === "visible") markSeen(it); }, 1000);
  }

  // ---------- the four controls ----------
  function doAct(typed) {
    if (busy || view !== "deck") return;
    const it = cur(), id = it.id;
    if (!typed && !it.action) { errs[id] = "There is no suggestion on this one. Type an instruction below."; enter = "shake"; render(); return; }
    commit();
    busy = true; delete errs[id];
    toast("Starting…", 20000); fly("right");
    let body = null;
    if (typed) { body = new FormData(); body.append("text", typed); }
    Promise.all([post("/items/" + id + "/act", body), wait(320)]).then(([r]) => {
      busy = false;
      if (!r.ok) {
        errs[id] = r.data && r.data.busy ? "Already starting." : (r.data && r.data.error) || "Could not start this. Nothing was changed.";
        hideToast(); enter = "backr"; render(); return;
      }
      it.state = "moving"; it.urgent = false; it.justStarted = true; it.thread = r.data.thread || it.thread;
      it.standing = { at: "Just now", text: "Started. " + AI + " is on it in Slack." };
      if (it.some) { someday.splice(someday.indexOf(it), 1); it.some = false; items.push(it); }
      tally.started++;
      toast("Started. " + esc(AI) + " is on it in Slack." + (it.thread ? ' <a href="' + esc(it.thread) + '" target="_blank" rel="noopener">Open the thread</a>' : ""), 6000);
      advance("started");
    });
  }
  // "I handled it" and the cross leave the page at once, and reach the notepad when the Undo window closes.
  function doClose(how) {
    if (busy || view !== "deck") return;
    const it = cur();
    commit();
    busy = true; fly(how === "handled" ? "left" : "up");
    setTimeout(() => {
      busy = false;
      const from = it.some ? someday : items, idx = from.indexOf(it);
      from.splice(idx, 1); tally[how]++;
      pending = { it, from, idx, how, timer: setTimeout(commit, D.undo_ms) };
      toast((how === "handled" ? "Marked as handled." : "Dismissed.") + ' <button data-do="undo">Undo</button>', D.undo_ms);
      advance(how);
    }, 300);
  }
  function commit(leaving) {
    const p = pending; if (!p) return;
    pending = null; clearTimeout(p.timer);
    post("/items/" + p.it.id + "/" + (p.how === "handled" ? "handled" : "dismiss"), null, leaving === true).then((r) => {
      if (r.ok || leaving === true) return;
      p.from.splice(Math.min(p.idx, p.from.length), 0, p.it); tally[p.how]--;
      toast("Could not save that. " + esc(p.it.mine ? "Your note" : p.it.name) + " is back on the list.", 7000); render();
    });
  }
  function undo() {
    const p = pending; if (!p) return;
    pending = null; clearTimeout(p.timer); hideToast();
    p.from.splice(Math.min(p.idx, p.from.length), 0, p.it); tally[p.how]--; delete decided[p.it.id];
    const i = queue.indexOf(p.it.id);
    if (i >= 0) { pos = i; view = "deck"; enter = "back"; }
    render();
  }
  function doLater() {
    if (busy || view !== "deck") return;
    const it = cur();
    if (queue.length === 1) { view = "home"; render(); return; }
    busy = true; fly("down");
    setTimeout(() => { busy = false; if (it.state === "new") { markSeen(it); it.state = "open"; } advance("later"); }, 300);
  }
  async function addNote(form) {
    const input = form.querySelector("input"), line = input.value.trim(); if (!line) return;
    const body = new FormData(); body.append("line", line);
    input.disabled = true;
    const r = await post("/" + D.person + "/items", body);
    if (r.ok && r.data.item) { someday.unshift(r.data.item); somedayOpen = true; toast("Added to Someday."); render(); }
    else { input.disabled = false; toast(esc((r.data && r.data.error) || "Could not add this. Nothing was changed."), 6000); }
  }
  addEventListener("pagehide", () => commit(true));
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden") commit(true); });

  // ---------- input ----------
  document.addEventListener("click", (e) => {
    const el = e.target.closest("[data-do]"); if (!el || el.tagName === "FORM") return;
    if (justDragged) { justDragged = false; e.preventDefault(); return; }
    const what = el.dataset.do;
    if (what === "act") doAct();
    else if (what === "handled") doClose("handled");
    else if (what === "dismiss") doClose("dismissed");
    else if (what === "next") doLater();
    else if (what === "home") { view = "home"; render(); }
    else if (what === "open") { start(el.dataset.kind, +el.dataset.id); render(); window.scrollTo(0, 0); }
    else if (what === "go") { const g = groups(), a = el.dataset.kind === "needs" ? g.needs : el.dataset.kind === "someday" ? someday : g.open; if (a.length) { start(el.dataset.kind, a[0].id); render(); window.scrollTo(0, 0); } }
    else if (what === "undo") undo();
    else if (what === "focus") { const i = $(".tell input"); if (i) i.focus(); }
    else if (what === "someday") { somedayOpen = !somedayOpen; render(); }
  });
  document.addEventListener("toggle", (e) => { if (e.target.classList && e.target.classList.contains("runbox")) runOpen = e.target.open; }, true);
  document.addEventListener("input", (e) => { const f = e.target.closest("form"); if (f) f.querySelector("button").disabled = !e.target.value.trim(); });
  document.addEventListener("submit", (e) => {
    e.preventDefault();
    const f = e.target, v = f.querySelector("input").value.trim(); if (!v) return;
    if (f.dataset.do === "add") addNote(f); else doAct(v);
  });
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT") { if (e.key === "Escape") e.target.blur(); return; }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "z" || e.key === "Z") { undo(); return; }
    if (view !== "deck") { if (e.key === "ArrowRight" || e.key === "Enter") { const g = groups(); if (g.needs.length && !e.target.closest("button,a,summary")) { start("needs", g.needs[0].id); render(); } } return; }
    if (e.key === "ArrowRight") { e.preventDefault(); doAct(); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); doClose("handled"); }
    else if (e.key === "x" || e.key === "X") doClose("dismissed");
    else if (e.key === "ArrowDown" || e.key === " ") { e.preventDefault(); doLater(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); if (pos > 0 && !busy) { pos--; enter = "back"; render(); } }
    else if (e.key === "/") { e.preventDefault(); const i = $(".tell input"); if (i) i.focus(); }
    else if (e.key === "Escape") { view = "home"; render(); }
  });

  // dragging the card
  let drag = null;
  unit.addEventListener("pointerdown", (e) => {
    const c = e.target.closest(".card.top");
    if (!c || busy || e.target.closest("a,input,.cx") || (e.pointerType === "mouse" && e.button !== 0)) return;
    drag = { c, x: e.clientX, y: e.clientY, dx: 0, on: false, pid: e.pointerId };
  });
  unit.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.pid) return;
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    if (!drag.on) {
      if (Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        drag.on = true; try { drag.c.setPointerCapture(drag.pid); } catch (err) { /* older Safari */ }
        drag.c.classList.remove("rise", "fresh", "back", "backr", "shake", "settle"); drag.c.classList.add("dragging");
      } else if (Math.abs(dy) > 16) { drag = null; return; } else return;
    }
    drag.dx = dx;
    drag.c.style.transform = "translate(" + dx + "px," + dy * 0.18 + "px) rotate(" + dx / 20 + "deg)";
    const k = Math.min(1, Math.abs(dx) / 110);
    drag.c.querySelector(".stamp--r").style.opacity = dx > 0 ? k : 0;
    drag.c.querySelector(".stamp--l").style.opacity = dx < 0 ? k : 0;
    const gr = $(".glow--r"), gl = $(".glow--l");
    if (gr) gr.style.opacity = dx > 0 ? k * 0.55 : 0;
    if (gl) gl.style.opacity = dx < 0 ? k * 0.55 : 0;
  });
  function endDrag(e) {
    if (!drag || (e && e.pointerId !== drag.pid)) return;
    const d = drag; drag = null; if (!d.on) return;
    justDragged = true; setTimeout(() => { justDragged = false; }, 60);
    document.querySelectorAll(".glow").forEach((g) => { g.style.opacity = 0; });
    if (d.dx > 110) doAct(); else if (d.dx < -110) doClose("handled");
    else { d.c.classList.remove("dragging"); d.c.classList.add("settle"); d.c.style.transform = ""; d.c.querySelectorAll(".stamp").forEach((s) => { s.style.opacity = 0; }); }
  }
  unit.addEventListener("pointerup", endDrag); unit.addEventListener("pointercancel", endDrag);

  // ---------- first paint ----------
  const g0 = groups();
  somedayOpen = !g0.needs.length && !g0.moving.length && !g0.open.length;
  if (g0.needs.length) start("needs", g0.needs[0].id);
  render();
})();
