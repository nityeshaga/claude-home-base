"""Lay chapter 6 out as a book and render it to PDF.
usage: build.py a5|a4
"""
import json, re, sys, pathlib, copy
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from pypdf import PdfReader

FMT = sys.argv[1]
ROOT = pathlib.Path(__file__).parent
META = json.loads((ROOT / "shots" / FMT / "meta.json").read_text())
SRC = BeautifulSoup((ROOT / "src" / "index.html").read_text(), "lxml")
H = {int(y): (int(a), int(b), int(c)) for y, a, b, c in
     re.findall(r"(\d{4}):\[(\d+),(\d+),(\d+)\]", (ROOT / "src" / "app.js").read_text())}

A5 = FMT == "a5"
P = dict(
    pw=148 if A5 else 210, ph=210 if A5 else 297,
    mt=12 if A5 else 20, mb=15 if A5 else 23,
    mi=16 if A5 else 20, mo=12 if A5 else 20,
    fs=9.7 if A5 else 11.4, lh=1.44 if A5 else 1.5,
    ind=0 if A5 else 44,
    h2=25 if A5 else 42, h1=40 if A5 else 62,
    doorcols=2 if A5 else 4, keycols=1 if A5 else 2,
    casecols="1fr" if A5 else "44mm 1fr",
)
P["tw"] = P["pw"] - P["mi"] - P["mo"]
P["th"] = P["ph"] - P["mt"] - P["mb"]



# Captions as they read on paper: the move in the label, the result underneath, no screen instructions.
PAPER = {
 "fm1": ("Say you ask for no fixed sacks, and take 90 per cent of whatever grows.",
         "You take nine sacks in every ten, which sounds like a lot. It’s nine tenths of very little."),
 "fm2": ("Take 50 per cent instead.",
         "You take 50 per cent and get 11 sacks, nearly what you got before. And he’s growing 22."),
 "fm3": ("Take nothing at all.",
         "<b>Thirty sacks, the most this field can do.</b> Every extra hour is worth an extra sack to him. The trouble is that you get none, and the cities are hungry."),
 "fm4": ("Now ask for a fixed 14 sacks, and no share of the rest.",
         "<b>You get 14, and he still grows thirty.</b> That’s more than you got by taking nine in ten, and he keeps 16. Asking for 14 didn’t slow him down at all, because he owes them whether he works or not."),
 "fm5": ("Keep the 14, and take 50 per cent of the rest as well.",
         "They grew 22 and you’ve left them 4. <b>A family needs about 7 to get to the next harvest.</b> First they eat the seed, and then they leave."),
 "fm6": ("Keep the 14, and take 30 per cent of the rest.",
         "Now you want 14 and 30 per cent of the rest. <b>4 sacks that he could have grown aren’t there.</b> You get 18 and he’s left with 8. The owing didn’t do that. Taking a cut of the <em>next</em> sack did."),
 "yd1": ("Start with 64 eaten and 36 built.",
         "Your people eat 64 and you build with 36. All hundred are spoken for. Now suppose wages don’t keep up with what people make, so they buy less of it."),
 "yd2": ("Eaten falls to 50.",
         "<b>14 crates that nobody here is using.</b> You didn’t touch the harbour. They go to sea because they’re what’s left, and foreigners, who’ve sent you nothing for them, give you IOUs."),
 "yd3": ("Now foreigners tax your crates.",
         "They tax you, and they do buy less from you. So you earn less of their money, and you buy less from them, or your own money gets cheaper, or the crates go by way of Vietnam. <b>You’re still eating 50 and building 36, so 14 are still left over.</b> A tax only changes that number if it changes how much is eaten or how much is built."),
 "yd4": ("Eaten rises to 70.",
         "<b>You’re using 106 crates and you only made a hundred.</b> The white ones with the green edge came in from the sea. Nobody gives crates away, so you’ve signed for them, 6 IOUs. It needn’t be stupid, if what you’re building will pay."),
 "ct1": ("It’s 2003. You give 8.3 yuan for a dollar, and lock nothing away.",
         "At 8.3 yuan to the dollar, $120 billion turns up, and you have to buy it all or the price will move. You pay with yuan you’ve just printed, so prices rise by 5 per cent."),
 "ct2": ("You make the banks lock away 30 per cent of the new yuan.",
         "That’s the trick. The drawer fills up, and prices behave. The banks get next to nothing for what’s locked away, so they give savers next to nothing. <b>They’re really earning −0.9%.</b>"),
 "ct3": ("You hold at 8.3 for four years, locking away more each time. Then 2007 arrives.",
         "2007. It’s turning into a flood. The whole world is sure that the yuan will have to rise, and wants to be holding some when it does. At this setting prices would go up by 5.7%. You can lock more away, or let the yuan climb."),
 "ct4": ("Suppose you hold at 8.3 all the way to the end of 2010.",
         "<b>The end of 2010, and there’s $2,830 billion in your chest.</b> You kept the factories full, which is what China did. Savers lost money in 8 of the 8 years. And a dollar fetches 6.7 yuan today, <b>so the chest is worth 19 per cent less than you gave for it.</b> The longer you held it, the more it would cost to let go."),
 "ct5": ("Suppose instead you give a little less for a dollar every year, down to 6.2.",
         "<b>The end of 2010, and there’s $1,461 billion in your chest.</b> You let go by degrees. It cost you some factories, and your savers and shoppers did better than the real ones. <b>It’s roughly what Rogoff was telling them to do.</b>"),
 "sh1": ("2009.",
         "Two years ago 8 crates went to sea. Now the foreigners will take 3, and 6 are sitting on the dock. You could wait for the ships to come back. Or you could find somebody at home to take them."),
 "sh2": ("Suppose you wait a year.",
         "<b>2010.</b> Nobody makes a crate twice if it didn’t sell once, so 6 fewer were made, and those people went home. And people with no wages buy less, so 3 fewer get eaten, and now there are 3 new ones nobody wants."),
 "sh3": ("Suppose instead you raise pay and pensions.", None),
 "sh4": ("Then you build more railways, twice.",
         "<b>All hundred are spoken for, and everyone’s back at work.</b> You build 45 now and eat 52. It took you less than a year, which is about what it took them. Now the railway’s finished, the ships haven’t come back, and it’s nearly January."),
 "sh5": ("And then another year goes by.", None),
 "my1": ("2010.",
         "2010. Your city made 100 last year and has to make 108 this year. The town will do 60 by itself."),
 "my2": ("You sell 5 fields for flats, and close the books for 2010.", None),
 "my3": ("2012. You try a road.", None),
 "my4": ("More flats, and you close the books for 2013.", None),
 "my5": ("2014. You build three more roads. This is the fourth.", None),
 "rl1": ("2018.", None),
 "rl2": ("2025.",
         "<b>One more gets eaten. Three more get sent.</b> In dollars, the crates going to sea went from 90 billion to 816 billion in seven years. Watch how slowly the red comes back."),
}
for _k, (_l, _s) in PAPER.items():
    _f = META["frames"][_k]
    _f["label"] = _l
    if _s is not None:
        assert _s[:12].replace("<b>", "")[:6] in _f["say"].replace("<b>", ""), (_k, _f["say"][:40])
        _f["say"] = _s


def frag(html):
    return BeautifulSoup(html, "lxml").body.contents if html.strip() else []


def put(tag, html):
    for n in list(frag(html)):
        tag.append(n)


# ---------------------------------------------------------------- pieces
def bar(y, cls="bar"):
    hh, gv, bd = H[y]
    s = 100 - hh - gv - bd
    k = 100 / max(100, hh + gv + bd)
    seg = f'<i class="e" style="width:{hh*k}%"></i><i class="g" style="width:{gv*k}%"></i><i class="b" style="width:{bd*k}%"></i>'
    if s > 0:
        seg += f'<i class="s" style="width:{s*k}%"></i>'
    return f'<span class="{cls}">{seg}</span>'


def sg(v):
    return ("−" if v < 0 else "") + str(abs(v))


def marker(y):
    hh, gv, bd = H[y]
    s = 100 - hh - gv - bd
    return (f'<div class="secbar"><p class="mk"><b class="yr">{y}</b>{bar(y)}'
            f'<span class="fig">Of every 100 things China made: <b class="e">{hh+gv}</b> eaten, '
            f'<b class="b">{bd}</b> built, <b class="s">{sg(s)}</b> sent</span></p></div>')


def plate(names, extra=""):
    out = ['<div class="plate">']
    for i, n in enumerate(names):
        f = META["frames"][n]
        out.append(f'<div class="fr"><p class="mv"><b class="n">{i+1}</b>{f["label"]}</p>'
                   f'<img src="shots/{FMT}/{n}.png" alt=""><p class="sy">{f["say"]}</p></div>')
    out.append(extra + "</div>")
    return "".join(out)


def yearrows(years):
    out = ['<div class="yrs">']
    for y in years:
        hh, gv, bd = H[y]
        s = 100 - hh - gv - bd
        note = META["rl_notes"].get(str(y), "")
        note = re.sub(r"^\d{4}\.\s*", "", note)
        if note.startswith(f"{y}. Households"):
            note = ""
        sent = f'<b class="s">{sg(s)}</b> sent' if s >= 0 else f'<b class="s">{-s}</b> came in'
        out.append(f'<div class="yr1"><b class="yr">{y}</b><div>{bar(y, "bar big")}'
                   f'<p class="nums"><b class="e">{hh}</b> households, <b class="g">{gv}</b> state, '
                   f'<b class="b">{bd}</b> built, {sent}</p>'
                   + (f'<p class="nt">{note}</p>' if note else "") + "</div></div>")
    out.append("</div>")
    return "".join(out)


def tokyo():
    q = ['<div class="quiz"><p class="mv">' + META["tk_intro"].replace("say whether", "tick whether") + "</p>"]
    for i, r in enumerate(META["tk"]):
        q.append(f'<div class="qr"><p><b class="n">{i+1}</b>{r["q"]}</p>'
                 '<p class="tick"><span><i></i>The same</span><span><i></i>Different</span></p></div>')
    q.append("</div>")
    a = ['<div class="answers"><h3 class="ah">The seven, answered</h3>']
    for i, r in enumerate(META["tk"]):
        v = ('<b class="vd y"><img src="src/img/thumb.webp" alt="">The same</b>' if r["same"]
             else '<b class="vd">Different</b>')
        a.append(f'<div class="ar"><p class="aq"><b class="n">{i+1}</b>{r["q"]}</p>{v}<p class="aa">{r["a"]}</p></div>')
    same = sum(1 for r in META["tk"] if r["same"])
    words = ["None", "One", "Two", "Three", "Four", "Five", "Six", "Seven"]
    a.append(f'<p class="sy"><b>{words[same]} red thumbs out of seven.</b></p></div>')
    return "".join(q) + "".join(a)


def cases():
    L = "ABC"
    q = ['<div class="cases">']
    for c in META["cases"]:
        opts = "".join(f'<li><i></i><b>{L[i]}</b><span>{o}</span></li>' for i, o in enumerate(c["opts"]))
        q.append(f'<div class="cs"><div><h3>{c["place"]}</h3><p class="tw">{c["when"]}</p></div><div><p>{c["q"]}</p><ul class="opts">{opts}</ul></div></div>')
    q.append('</div><div class="answers"><h3 class="ah">What happened</h3>')
    for c in META["cases"]:
        r = c["right"]
        c["ans"] = c["ans"].replace("leave both sliders alone", "leave eating and building alone")
        q.append(f'<div class="ca"><div><h3>{c["place"]}</h3></div><div><p class="right"><b>{L[r]}</b><span>{c["opts"][r]}</span></p><p>{c["ans"]}</p></div></div>')
    q.append("</div>")
    return "".join(q)


MAPQ = [
    ("Wages don’t keep up with what people make, so households can’t buy it all. <b>Find the arrow that gets thin.</b>",
     "<b>The red one, what’s eaten.</b> The crates have to leave by the other two."),
    ("2007. <b>Find the arrow the crates pour out along.</b>",
     "<b>Exports.</b> Dollars come back for them, and go by way of the counter into the chest."),
    ("The chest is full of dollars that earn nothing. <b>Find the arrow they leave by.</b>",
     "<b>Lent out again.</b> A surplus in crates on one green road is a loan on the other."),
    ("2009. Nobody abroad is buying, and 20 million people have gone home. <b>Find the arrow Beijing opens up instead.</b>",
     "<b>The blue one.</b> And when the things it was building ran out of people to use them, the crates went back to green."),
]


def mapsvg(blank):
    s = BeautifulSoup('<svg class="map" viewBox="0 -84 1410 796">' + META["map_svg"] + "</svg>", "lxml").svg
    for g in s.select("g.a"):
        g["class"] = ["a", "cov"] if blank else ["a"]
        for a in ("tabindex", "role"):
            del g[a]
    for h in s.select(".hitp"):
        h.decompose()
    out = str(s).replace('href="img/', 'href="src/img/').replace("viewbox", "viewBox") \
        .replace("markerwidth", "markerWidth").replace("markerheight", "markerHeight") \
        .replace("markerunits", "markerUnits").replace("refx", "refX").replace("refy", "refY")
    if blank:  # marker ids must not collide between the two drawings
        out = re.sub(r'id="(a[hebs])"', r'id="\1x"', out)
        out = re.sub(r"url\(#(a[hebs])\)", r"url(#\1x)", out)
    return out


def mapblock():
    qs = "".join(f'<li>{q}</li>' for q, _ in MAPQ)
    ans = "".join(f'<li>{a}</li>' for _, a in MAPQ)
    key = "".join(f"<li>{a}</li>" for a in META["arrows"])
    return (f'<div class="mapq"><p class="mv">Four things to find on the map over the page.</p><ol>{qs}</ol></div>'
            f'<div class="turn"><div class="in"><p class="mv">The map</p>{mapsvg(False)}</div></div>'
            f'<div class="turn"><div class="in"><p class="mv">Nineteen arrows, with the words taken off. Write on each blank what travels along it, then check against the last page.</p>{mapsvg(True)}</div></div>'
            f'<div class="answers"><h3 class="ah">The four arrows</h3><ol class="mapa">{ans}</ol>'
            f'<h3 class="ah">All nineteen, and what each one does</h3><ul class="key">{key}</ul></div>')


def knocks():
    li = "".join(f"<li>{k}</li>" for k in META["knocks"])
    return f'<div class="knock"><p class="mv">Behind the dark windows</p><ul>{li}</ul></div>'


# ---------------------------------------------------------------- the book
doc = BeautifulSoup("<!doctype html><html lang='en'><head><meta charset='utf-8'><title>The largest catch-up ever run</title></head><body></body></html>", "lxml")
body = doc.body
body["class"] = FMT

for w in SRC.select(".wide, .swipe"):
    w.decompose()

# cover
put(body, '<div class="cover"><p class="tw">Lucky or Good, file 6 of 9<br>China, 1978–2026</p>'
          '<h1>The largest<br>catch-up<br>ever run</h1><img src="src/img/hero.jpg" alt=""></div>')
put(body, '<div class="front"><h2 class="fh">In this file</h2><ol class="toc" id="toc"></ol>'
          '</div></div>')

toc = []
last_y = None
for sec in SRC.select("body > section"):
    sec = copy.copy(sec)
    kind = [c for c in sec.get("class", []) if c in ("paper", "green", "blue", "dark", "red")][0]
    y = sec.get("data-y")
    sid = sec.get("id", "open")
    new = doc.new_tag("section")
    new["class"] = ["s-" + kind, "sec-" + sid] + (["end"] if "end" in sec.get("class", []) else [])
    if y and int(y) != last_y:
        put(new, marker(int(y)))
        last_y = int(y)
    elif "end" not in sec.get("class", []):
        put(new, '<div class="secbar"></div>')
    for ch in list(sec.children):
        new.append(ch)
    body.append(new)

    h2 = new.find("h2")
    if h2:
        k = len(toc)
        toc.append(h2.get_text(" ", strip=True).replace("\xa0", " "))
        pm = doc.new_tag("span"); pm["class"] = "pm"; pm.string = f"@@{k}@@"
        h2.insert_before(pm)

    def swap(bid, html):
        b = new.find(id=bid)
        if b:
            b.replace_with(*frag(html))

    swap("fm", plate(["fm1", "fm2", "fm3", "fm4", "fm5", "fm6"]))
    swap("yd", plate(["yd1", "yd2", "yd3", "yd4", "yd5", "yd6", "yd7", "yd8"]))
    swap("ct", plate(["ct1", "ct2", "ct3", "ct4", "ct5"]))
    swap("sh", plate(["sh1", "sh2", "sh3", "sh4", "sh5"]))
    swap("my", plate(["my1", "my2", "my3", "my4", "my5", "my6"], knocks()))
    swap("tk", tokyo())
    if new.find(id="rl"):
        f1, f2 = META["frames"]["rl1"], META["frames"]["rl2"]
        swap("rl",
             '<div class="plate"><div class="fr"><p class="mv"><b class="n">1</b>2018.</p>'
             f'<img src="shots/{FMT}/rl1.png" alt=""><p class="sy">{f1["say"]}</p>'
             '<p class="tick guess"><span><i></i>They’ll be eaten</span><span><i></i>They’ll be sent</span><span><i></i>Half and half</span></p></div>'
             '<div class="fr"><p class="mv"><b class="n">2</b>How it got to 2018, a few years at a time.</p>'
             + yearrows([1978, 1983, 1988, 1993, 1998, 2001, 2004, 2007, 2009, 2011, 2014, 2018]) + "</div>"
             '<div class="fr"><p class="mv"><b class="n">3</b>2025.</p>'
             f'<img src="shots/{FMT}/rl2.png" alt=""><p class="sy">{f2["say"]}</p></div>'
             '<div class="fr"><p class="mv"><b class="n">4</b>Every year from 2018.</p>'
             + yearrows(list(range(2018, 2026))) + "</div></div>")
    mb = new.select_one(".mapb")
    if mb:
        mb.replace_with(*frag(mapblock()))
    cz = new.find(id="cases")
    if cz:
        intro = cz.find_previous("p")
        if intro:
            intro.string = "Pick an answer to each. What happened is over the page."
        cz.replace_with(*frag(cases()))
    hp = new.select_one(".hpg")
    if hp:
        put(hp, "<i></i>" * 40)

# endnotes (left out when NONOTES is set)
import os
if not os.environ.get('NONOTES'):
    ft = SRC.select_one("footer")
    k = len(toc)
    toc.append(ft.summary.get_text(strip=True))
    put(body, f'<section class="notes"><div class="secbar"></div><span class="pm">@@{k}@@</span><h2>{ft.summary.get_text(strip=True)}</h2>'
              + "".join(str(p) for p in ft.select(".col > p")) + "</section>")


for im in body.select("img[src^='img/']"):
    im["src"] = "src/" + im["src"]

CSS = (ROOT / "book.css").read_text()
for kk, v in P.items():
    CSS = CSS.replace("{{%s}}" % kk, str(v))
if A5:
    CSS += ("@page :left{margin-left:%smm;margin-right:%smm}@page :right{margin-left:%smm;margin-right:%smm}"
            % (P["mo"], P["mi"], P["mi"], P["mo"]))
style = doc.new_tag("style"); style.string = CSS
doc.head.append(style)


def render(pages=None, final=False):
    t = doc.find(id="toc")
    t.clear()
    for i, name in enumerate(toc):
        put(t, f'<li><span>{name}</span><b>{pages[i] if pages else ""}</b></li>')
    if final:
        for pm in doc.select(".pm"):
            pm.decompose()
    html = ROOT / f"book-{FMT}.html"
    html.write_text(str(doc))
    pdf = ROOT / "out" / f"catch-up-{FMT}.pdf"
    pdf.parent.mkdir(exist_ok=True)
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        pg.goto(html.as_uri())
        pg.evaluate("document.fonts.ready")
        pg.wait_for_timeout(800)
        pg.pdf(path=str(pdf), prefer_css_page_size=True, print_background=True)
        br.close()
    return pdf


pdf = render()
r = PdfReader(str(pdf))
where = {}
for i, pgx in enumerate(r.pages):
    for m in re.findall(r"@@(\d+)@@", pgx.extract_text() or ""):
        where[int(m)] = i + 1
missing = [toc[i] for i in range(len(toc)) if i not in where]
if missing:
    print("NO PAGE FOUND FOR:", missing)
pdf = render([where.get(i, "") for i in range(len(toc))], final=True)
n = len(PdfReader(str(pdf)).pages)
print(FMT, "pages:", n, "->", pdf)
for i, name in enumerate(toc):
    print(f"  {where.get(i,'?'):>3}  {name}")
