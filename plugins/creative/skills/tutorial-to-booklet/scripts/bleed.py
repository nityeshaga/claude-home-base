"""Carry section background colours out to the page edges.

Chromium's PDF printing cannot paint the page margins, so build the book with each coloured section's
tint laid only inside the text area. This script then reads where the colour sits on every page and
paints the same colour underneath, across the full page width, and up or down through the top and
bottom margins wherever the coloured section touches them (so a section that runs over several pages
is solid colour from edge to edge, and facing pages join through the fold).

usage: bleed.py in.pdf out.pdf --margins TOP,BOTTOM,INNER,OUTER --colour NAME=TINT[/BAND] [--colour ...]
                               [--skip 1] [--max-band 30]
  --margins   the page margins in mm, as the book's CSS sets them. Page 1 is a right-hand page, so its
              inner margin is on the left. For a plain A4 version with equal side margins, inner = outer.
  --colour    one per coloured section kind. TINT is the exact background hex of the section. BAND, if
              given, is the solid colour of heading bands inside it; those run edge to edge too.
  --skip      leave the first N pages alone (the cover). Default 1.
  --max-band  a solid block taller than this many mm is left at its own width, so one big dark panel
              does not become a full-width slab of ink. Default 30.
example (the chapter 6 booklet):
  bleed.py a5.pdf a5-bleed.pdf --margins 12,15,16,12 --colour green=#e1f3e9/#12a561 \
     --colour blue=#e5eafd/#2450e6 --colour dark=#e9e8e1/#14171c --colour red=#fde5e0/#e8391f

What the CSS has to do for this to work:
  - give each tint a hex that no picture or frame on those pages uses over a wide strip;
  - keep a strip of bare tint (padding, at least 2 mm) at the top and bottom of the section on every
    page it is on (box-decoration-break: clone does this), because the first and last sighting of bare
    tint are what bound the section on a page;
  - start each heading band with at least 1.5 mm of bare band colour (padding above the title).
Set DBG=1 to list what is painted on each page. Always look at the result: preview.py out.pdf dir
"""
import sys, subprocess, tempfile, glob, os, argparse
from PIL import Image
from pypdf import PdfReader, PdfWriter, PageObject
from pypdf.generic import DecodedStreamObject, NameObject

ap = argparse.ArgumentParser()
ap.add_argument("src"); ap.add_argument("dst")
ap.add_argument("--margins", required=True)
ap.add_argument("--colour", action="append", required=True)
ap.add_argument("--skip", type=int, default=1)
ap.add_argument("--max-band", type=float, default=30)
a = ap.parse_args()
MT, MB, MI, MO = (float(x) for x in a.margins.split(","))
def hexrgb(h): return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))
TINT, BAND = {}, {}
for c in a.colour:
    name, v = c.split("=")
    t, _, b = v.partition("/")
    TINT[name] = t
    if b: BAND[name] = b

DPI = 144
src = PdfReader(a.src); out = PdfWriter()
tmp = tempfile.mkdtemp()
subprocess.run(["pdftoppm", "-r", str(DPI), "-png", a.src, tmp + "/p"], check=True)
pngs = sorted(glob.glob(tmp + "/p-*.png"))
assert len(pngs) == len(src.pages), "pdftoppm did not render every page"
mm = DPI / 25.4
report = []
for i, page in enumerate(src.pages):
    W, H = float(page.mediabox.width), float(page.mediabox.height)
    rects = []
    if i >= a.skip:
        im = Image.open(pngs[i]).convert("RGB")
        px = im.load()
        left = MI if i % 2 == 0 else MO                     # page 1 (index 0) is a right-hand page
        textw = W / 72 * 25.4 - MI - MO
        x0, x1 = int((left + 0.4) * mm), int((left + textw - 0.4) * mm)
        top, bot = MT * mm, im.height - MB * mm
        def near(p, c): return sum((u - v) ** 2 for u, v in zip(p, c)) < 30
        # 1. where each tint shows on this page: every coloured section keeps a strip of bare tint at
        #    the top and bottom of each page it is on, so first and last sighting bound it
        span = {}
        for key, hx in TINT.items():
            c = hexrgb(hx)
            hit = [sum(near(px[x, y], c) for x in range(x0, x1, 3)) > (x1 - x0) / 3 * 0.25 for y in range(im.height)]
            need = int(1.5 * mm)                                  # a real strip, not a stray line in a picture
            ys = [y for y in range(im.height - need) if all(hit[y:y + need])]
            if ys: span[key] = [ys[0], ys[-1] + need]
        for key, (y0, y1) in span.items():
            p, q = y0, y1
            if p <= top + 2 * mm: p = 0
            if q >= bot - 2 * mm: q = im.height
            rects.append((hexrgb(TINT[key]), p / mm, q / mm))
            if key not in BAND: continue
            # 2. solid heading bands inside that section run edge to edge too
            c = hexrgb(BAND[key]); n = len(range(x0, x1, 3))
            share = [sum(near(px[x, y], c) for x in range(x0, x1, 3)) / n for y in range(y0, y1)]
            run = None
            for k, sh in enumerate(share + [0]):
                if sh >= 0.15 and run is None: run = k
                if sh < 0.15 and run is not None:
                    lead = int(1.3 * mm)                          # opens with a strip of bare band colour: a band, not a chart or a box outline
                    solid = k - run > lead and min(share[run + 1:run + lead]) >= 0.85
                    if solid and 3 * mm <= (k - run) < a.max_band * mm:
                        rects.append((c, (y0 + run) / mm, (y0 + k) / mm))
                    run = None
    if os.environ.get("DBG") and rects: print(i + 1, [(c, round(p), round(q)) for c, p, q in rects])
    ops = []
    for col, p, q in rects:
        y_pdf = H - q / 25.4 * 72; h_pdf = (q - p) / 25.4 * 72
        ops.append("%.4f %.4f %.4f rg 0 %.2f %.2f %.2f re f" % (col[0] / 255, col[1] / 255, col[2] / 255, y_pdf, W, h_pdf))
    new = PageObject.create_blank_page(width=W, height=H)
    if ops:
        st = DecodedStreamObject(); st.set_data(("q\n" + "\n".join(ops) + "\nQ\n").encode())
        new[NameObject("/Contents")] = out._add_object(st)
        report.append(i + 1)
    new.merge_page(page)
    out.add_page(new)
out.write(a.dst)
print("pages with colour carried to the edge:", report or "NONE - check the tint hexes against the rendered page")
