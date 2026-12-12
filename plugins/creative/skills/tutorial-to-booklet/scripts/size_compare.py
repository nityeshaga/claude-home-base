"""One image showing an A4 page beside an A5 spread at the same scale, so the two sizes can be judged on a screen.
usage: size_compare.py a4.pdf A4_PAGE a5.pdf A5_LEFT_PAGE out.png
A5_LEFT_PAGE should be an even page number; it is shown with the page after it, as they face each other in the booklet.
Pick pages that show the same content in both, ideally one with a captured frame, since frames are where A5 gets small.
"""
import sys, subprocess, tempfile
from PIL import Image, ImageDraw, ImageFont

a4, pa4, a5, pa5, out = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), sys.argv[5]
tmp = tempfile.mkdtemp()
def page(pdf, n, name):
    subprocess.run(["pdftoppm", "-r", "72", "-f", str(n), "-l", str(n), "-png", "-singlefile", pdf, f"{tmp}/{name}"], check=True)
    return Image.open(f"{tmp}/{name}.png").convert("RGB")
A = page(a4, pa4, "a"); L = page(a5, pa5, "l"); R = page(a5, pa5 + 1, "r")
pad, top = 30, 60
W = A.width + L.width + R.width + pad * 3
H = max(A.height, L.height) + top + pad
s = Image.new("RGB", (W, H), "#8a8a86"); d = ImageDraw.Draw(s)
s.paste(A, (pad, top)); x = pad * 2 + A.width
s.paste(L, (x, top)); s.paste(R, (x + L.width, top))
d.line([(x + L.width, top), (x + L.width, top + L.height)], fill="#bbbbbb", width=1)
try: f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
except OSError: f = ImageFont.load_default()
d.text((pad, 20), "Plain A4: one page", fill="white", font=f)
d.text((x, 20), "A5 booklet: two facing pages on one folded A4 sheet (same scale)", fill="white", font=f)
s.save(out); print(out, s.size)
