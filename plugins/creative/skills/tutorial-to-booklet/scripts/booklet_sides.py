"""Turn an A5 book PDF (reading order) into the files a single-sided printer needs to make a folded booklet.
usage: booklet_sides.py book-a5.pdf outdir

Writes into outdir:
  padded.pdf            the book with blank pages added at the back until the count divides by 4
  fronts.pdf backs.pdf  one upright A4 page per sheet side, two A5 pages turned sideways on each,
                        sheets in order 1..N (sheet 1 is the outside of the booklet)
  gate-fronts.pdf gate-backs.pdf   sheets 1 and 2 only, for the two-sheet test on plain paper
  rest-fronts.pdf rest-backs.pdf   sheets 3..N, to send once the test sheets are confirmed
  sheets.md             which four pages sit on each sheet, to give the reader as a check table

The page transforms were proven on paper on a rear-feed inkjet with no automatic double-sided:
backs are turned a further 180 degrees. Send fronts and backs each as one job in order 1..N and do
not reorder these files by hand; SKILL.md section 8 explains why, and how to test on two sheets first.
"""
import sys, pathlib
from pypdf import PdfReader, PdfWriter, Transformation, PageObject

PW, PH = 595.28, 841.89          # portrait A4, in points
src_path, out = sys.argv[1], pathlib.Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)

r = PdfReader(src_path)
w0, h0 = float(r.pages[0].mediabox.width), float(r.pages[0].mediabox.height)
assert abs(w0 - PH / 2) < 2 and abs(h0 - PW) < 2, f"pages are {w0:.0f}x{h0:.0f}pt, not A5 (420x595)"
pad = PdfWriter()
for p in r.pages: pad.add_page(p)
real = len(pad.pages)
while len(pad.pages) % 4: pad.add_blank_page(width=w0, height=h0)
pad.write(out / "padded.pdf")
src = PdfReader(out / "padded.pdf"); n = len(src.pages); N = n // 4

def sheet(l, r_, back):
    land = PageObject.create_blank_page(width=PH, height=PW)
    for k, x in ((l, 0), (r_, PH / 2)):
        land.merge_transformed_page(src.pages[k], Transformation().translate(x, 0))
    pg = PageObject.create_blank_page(width=PW, height=PH)
    t = Transformation().rotate(90).translate(PW, 0)
    if back:
        t = Transformation().rotate(270).translate(0, PH)
    pg.merge_transformed_page(land, t)
    return pg

fronts = [sheet(n - 1 - 2 * s, 2 * s, False) for s in range(N)]
backs = [sheet(2 * s + 1, n - 2 - 2 * s, True) for s in range(N)]
def write(name, pages):
    if not pages: return
    w = PdfWriter()
    for p in pages: w.add_page(p)
    w.write(out / name)
write("fronts.pdf", fronts); write("backs.pdf", backs)
write("gate-fronts.pdf", fronts[:2]); write("gate-backs.pdf", backs[:2])
write("rest-fronts.pdf", fronts[2:]); write("rest-backs.pdf", backs[2:])

def nm(k): return "cover" if k == 1 else (f"{k}" if k <= real else "blank")
rows = ["| Sheet | Outer side | Inner side |", "|---|---|---|"]
for s in range(N):
    rows.append(f"| {s + 1} | {nm(n - 2 * s)} and {nm(2 * s + 1)} | {nm(2 * s + 2)} and {nm(n - 1 - 2 * s)} |")
note = (f"\n{real} pages" + (f", padded to {n} with {n - real} blank at the back" if n != real else "") +
        f", on {N} sheets. Sheet 1 is the outside, sheet {N} the centre. "
        f"The two page numbers on any side add up to {n + 1}.\n")
(out / "sheets.md").write_text("\n".join(rows) + "\n" + note)
print("\n".join(rows)); print(note)
