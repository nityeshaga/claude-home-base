"""Play each game in chapter 6 into the states worth printing; save a PNG and the game's words for each.
usage: capture.py <fmt> <board_width_px>
"""
import json, sys, pathlib
from playwright.sync_api import sync_playwright

FMT, W = sys.argv[1], int(sys.argv[2])
YH = 240 if W < 800 else 252
ROOT = pathlib.Path(__file__).parent
OUT = ROOT / "shots" / FMT
OUT.mkdir(parents=True, exist_ok=True)
meta = {"frames": {}}

CSS = """
.board{margin:0 !important;width:%dpx !important}
.say,#pile{display:none !important}
.xh{display:none !important}
.ctl,input[type=range]{display:none !important}
.two{padding-bottom:14px !important}
.yard{height:%dpx !important}
.chest{min-height:70px !important}
*{transition:none !important;animation:none !important}
""" % (W, YH)

HELP = """
window.B = id => document.getElementById(id);
window.setv = (id, sel, v) => { const e = B(id).querySelector(sel); e.value = v; e.dispatchEvent(new Event('input')); };
window.clk = (id, sel) => B(id).querySelector(sel).click();
window.say = id => B(id).querySelector('.say span').innerHTML;
window.hide = (id, sels) => { B(id).querySelectorAll('.xh').forEach(e => e.classList.remove('xh')); sels.forEach(s => B(id).querySelectorAll(s).forEach(e => e.classList.add('xh'))); };
// counter: lock away the least that keeps prices under 4 per cent
window.lockMin = () => { for (let l = 0; l <= 90; l += 10) { setv('ct', '.l', l); if (!B('ct').querySelector('.mt.p').classList.contains('bad')) return l; } return 90; };
// mayor
window.fields = () => [...B('my').querySelectorAll('svg g.t.f')].map(g => { const m = g.getAttribute('aria-label').match(/row (\\d+), place (\\d+)/); return { g, y: +m[1], x: +m[2] }; }).sort((a, b) => ((a.x - 4.6) ** 2 + 1.4 * (a.y - 3.3) ** 2) - ((b.x - 4.6) ** 2 + 1.4 * (b.y - 3.3) ** 2));
window.put = () => { const f = fields(); if (!f.length) return false; f[0].g.onclick(); return true; };
window.fill = () => { const nx = B('my').querySelector('.nx'); let n = 0; while (!nx.classList.contains('go') && put()) n++; return n; };
window.closeYear = () => B('my').querySelector('.nx').click();
window.myYear = () => B('my').querySelector('.yy').textContent;
window.myOver = () => B('my').querySelector('.nx').disabled;
"""


def main():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page(viewport={"width": 1300, "height": 900}, device_scale_factor=3, reduced_motion="reduce")
        pg.goto((ROOT / "src" / "index.html").as_uri())
        pg.add_style_tag(content=CSS)
        pg.evaluate(HELP)
        pg.evaluate("window.dispatchEvent(new Event('resize'))")
        pg.wait_for_timeout(400)

        def shot(name, bid, label, hide=()):
            hide = {"yd": [".two"], "rl": [".two"]}.get(bid, [])
            pg.evaluate("([id, s]) => hide(id, s)", [bid, list(hide)])
            pg.wait_for_timeout(120)
            pg.locator("#" + bid).screenshot(path=str(OUT / f"{name}.png"))
            meta["frames"][name] = {"label": label, "say": pg.evaluate("id => say(id)", bid)}
            print(name, "|", meta["frames"][name]["say"][:90])

        ev = pg.evaluate

        # ---- who gets the next sack
        ev("setv('fm','.t',90)")
        shot("fm1", "fm", "To start, you ask for no fixed sacks and take 90 per cent of whatever grows.")
        ev("setv('fm','.t',50)"); shot("fm2", "fm", "Your share, down to 50 per cent.", hide=[".two"])
        ev("setv('fm','.t',0)"); shot("fm3", "fm", "Your share, down to nothing.", hide=[".two"])
        ev("setv('fm','.d',14)"); shot("fm4", "fm", "A fixed 14 sacks, and no share of the rest.", hide=[".two"])
        ev("setv('fm','.t',50)"); shot("fm5", "fm", "A fixed 14 sacks, and 50 per cent of the rest.", hide=[".two"])
        ev("setv('fm','.t',30)"); shot("fm6", "fm", "Your share of the rest, down to 30 per cent.", hide=[".two"])

        # ---- a hundred crates
        shot("yd1", "yd", "To start: 64 eaten, 36 built.")
        ev("setv('yd','.ee',50)"); shot("yd2", "yd", "Eaten, down to 50.", hide=[".two", ".ctl"])
        ev("clk('yd','.tx')"); shot("yd3", "yd", "Foreigners tax your crates.", hide=[".two", ".ctl"])
        ev("setv('yd','.ee',70)"); shot("yd4", "yd", "Eaten, up to 70.", hide=[".two", ".ctl"])
        for i, c in enumerate(["China, 2007", "America, 2007", "Germany, 2015", "India, 2025"]):
            ev("t => [...B('yd').querySelectorAll('[data-p]')].find(b => b.textContent === t).click()", c)
            shot(f"yd{5+i}", "yd", c + ".", hide=[".two", ".ctl"])

        # ---- the counter
        shot("ct1", "ct", "2003, to start: 8.3 yuan for a dollar, and nothing locked away.")
        l = ev("lockMin()"); shot("ct2", "ct", f"You lock away {l} per cent of the new yuan.", hide=[".ctl"])
        for _ in range(3):
            ev("clk('ct','.nx')"); ev("lockMin()")
        ev("clk('ct','.nx')")  # closes 2006, 2007 arrives
        shot("ct3", "ct", "You hold at 8.3 for four years, locking away more each time. Then 2007 arrives.", hide=[".ctl"])
        for _ in range(3):
            ev("lockMin()"); ev("clk('ct','.nx')")
        ev("lockMin()"); ev("clk('ct','.nx')")  # closes 2010
        shot("ct4", "ct", "If you hold at 8.3 all the way to the end of 2010.", hide=[".two", ".ctl"])
        ev("clk('ct','.rs')")
        for r in [8.3, 8.0, 7.7, 7.4, 7.1, 6.8, 6.5, 6.2]:
            ev("r => setv('ct','.r',r)", r); ev("lockMin()"); ev("clk('ct','.nx')")
        shot("ct5", "ct", "Start over. This time you give a little less for a dollar every year, down to 6.2.", hide=[".two", ".ctl"])

        # ---- the dock shuts
        shot("sh1", "sh", "To start.")
        ev("clk('sh','.wt')"); shot("sh2", "sh", "If you wait a year.", hide=[".ctl"])
        ev("clk('sh','.rs')"); ev("clk('sh','.pn')"); shot("sh3", "sh", "Start over, and raise pay and pensions.", hide=[".ctl"])
        ev("clk('sh','.bd')"); ev("clk('sh','.bd')"); shot("sh4", "sh", "Then build more railways, twice.", hide=[".ctl"])
        ev("clk('sh','.wt')"); shot("sh5", "sh", "Then wait a year.", hide=[".ctl"])

        # ---- the mayor
        shot("my1", "my", "2010, to start.")
        n = ev("fill()"); ev("closeYear()")
        shot("my2", "my", f"You put up {n} blocks of flats and close the books for 2010.", hide=[".ctl"])
        ev("fill()"); ev("closeYear()")  # 2011
        ev("clk('my','[data-t=r]')"); ev("put()")
        shot("my3", "my", "2012. You try a road.", hide=[".ctl"])
        ev("clk('my','[data-t=f]')"); ev("fill()"); ev("closeYear()")  # 2012
        ev("fill()"); ev("closeYear()")  # 2013
        shot("my4", "my", "Flats again, and you close the books for 2013.", hide=[".ctl"])
        ev("clk('my','[data-t=r]')"); ev("put()"); ev("put()"); ev("put()")
        shot("my5", "my", "2014. Three more roads.", hide=[".ctl"])
        ev("clk('my','[data-t=f]')")
        for _ in range(12):
            if ev("myOver()"): break
            ev("fill()"); ev("closeYear()")
        shot("my6", "my", f"You keep making the target for as long as you can. This is {ev('myYear()')}.", hide=[".ctl"])
        # what you hear if you knock
        knocks = []
        darks = ev("[...B('my').querySelectorAll('svg g.t.f0')].filter(g => g.getAttribute('aria-label') === 'Flats, dark').length")
        for k in range(min(5, darks)):
            ev("k => [...B('my').querySelectorAll('svg g.t.f0')].filter(g => g.getAttribute('aria-label') === 'Flats, dark')[k].onclick()", k)
            knocks.append(ev("say('my')"))
        ev("[...B('my').querySelectorAll('svg g.t.f0')].find(g => g.getAttribute('aria-label') === 'Flats, lived in').onclick()")
        meta["knock_lit"] = ev("say('my')")
        ev("B('my').querySelector('svg g.t.o').onclick()"); meta["knock_old"] = ev("say('my')")
        meta["knocks"] = knocks

        # ---- the real yard
        shot("rl1", "rl", "2018.")
        ev("clk('rl','[data-g=h]')"); pg.wait_for_timeout(6000)
        shot("rl2", "rl", "2025.", hide=[".ctl"])
        notes = {}
        for y in [1978, 1983, 1993, 2001, 2007, 2009, 2011, 2018, 2021]:
            ev("y => setv('rl','.y',y)", y); notes[y] = ev("say('rl')")
        meta["rl_notes"] = notes

        # ---- Tokyo's list
        tk = []
        rows = pg.locator("#tk .rw")
        for i in range(rows.count()):
            r = rows.nth(i)
            q = r.locator(".q").inner_html()
            r.locator("button").first.click()
            tk.append({"q": q, "same": r.locator(".vd").inner_text().strip() == "The same", "a": r.locator(".a").inner_html()})
        meta["tk"] = tk
        meta["tk_intro"] = "For each line, say whether <b>China did the same</b> as Japan, or something different."

        # ---- cases
        cases = []
        cs = pg.locator("#cases .cs")
        for i in range(cs.count()):
            c = cs.nth(i)
            d = {"place": c.locator("h3").inner_html(), "when": c.locator(".tw").inner_html(),
                 "q": c.locator("div").nth(1).locator("> p").first.inner_html(),
                 "opts": [o.inner_html() for o in c.locator(".opt").all()]}
            c.locator(".opt").first.click()
            d["right"] = [("right" in (o.get_attribute("class") or "")) for o in c.locator(".opt").all()].index(True)
            d["ans"] = c.locator(".ans").inner_html()
            cases.append(d)
        meta["cases"] = cases

        # ---- the map: the drawing itself, and what each arrow says
        meta["map_svg"] = ev("document.getElementById('map').innerHTML")
        for i in [1, 10, 18, 8]:
            ev("i => document.querySelector('#map g.a[data-i=\"'+i+'\"]').onclick()", i)
        arrows = []
        for i in range(19):
            ev("i => document.querySelector('#map g.a[data-i=\"'+i+'\"]').onclick()", i)
            arrows.append(ev("document.querySelector('#m-say span').innerHTML"))
        meta["arrows"] = arrows

        (OUT / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
        br.close()


main()
