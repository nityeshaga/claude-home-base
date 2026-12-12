"""Contact sheets of every page of a PDF, 12 pages to a sheet, so a whole book can be looked over in a few images.
usage: preview.py book.pdf outdir [first last]
Prints the sheet paths. Read each one. Zoom a single page with: pdftoppm -r 110 -f N -l N -png book.pdf outdir/z
"""
import sys, subprocess, glob, pathlib, shutil
from PIL import Image

pdf, out = sys.argv[1], pathlib.Path(sys.argv[2])
rng = ["-f", sys.argv[3], "-l", sys.argv[4]] if len(sys.argv) > 4 else []
shutil.rmtree(out, ignore_errors=True); out.mkdir(parents=True)
subprocess.run(["pdftoppm", "-r", "50", "-png", *rng, pdf, str(out / "p")], check=True)
fs = sorted(glob.glob(str(out / "p-*.png")))
assert fs, "pdftoppm made no pages"
for k in range(0, len(fs), 12):
    ims = [Image.open(f) for f in fs[k:k + 12]]
    w, h = ims[0].size
    s = Image.new("RGB", ((w + 6) * 6, (h + 6) * 2), "#666")
    for i, im in enumerate(ims):
        s.paste(im, ((i % 6) * (w + 6), (i // 6) * (h + 6)))
    p = out / f"sheet{k // 12}.png"
    s.save(p); print(p, "pages", pathlib.Path(fs[k]).stem[2:], "to", pathlib.Path(fs[min(k + 11, len(fs) - 1)]).stem[2:])
