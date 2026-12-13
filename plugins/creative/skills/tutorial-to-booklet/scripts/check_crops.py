"""Find every picture in a built book that is not shown whole.

usage: check_crops.py book.html --text-width MM [--text-height MM] [--tolerance 1]

Loads the book's HTML in Chromium, laid out at the width of the page's text area, and for every <img>,
CSS background image and SVG <image> works out how much of the picture actually reaches the page:
  - object-fit: cover (or background-size: cover, or SVG preserveAspectRatio "slice") trims the picture
    to fill its box;
  - object-fit: fill (the default) on a box of the wrong shape squashes it;
  - any ancestor with overflow other than visible clips whatever sticks out of it;
  - a picture taller than the text area is cut by the page break.
Prints one line per picture that loses more than --tolerance per cent, with the side it loses, and exits 1
if there are any. Run it on the HTML that build.py renders, for each format, before every hand-over.
"""
import sys, argparse, pathlib, json
from playwright.sync_api import sync_playwright

ap = argparse.ArgumentParser()
ap.add_argument("html"); ap.add_argument("--text-width", type=float, required=True)
ap.add_argument("--text-height", type=float, default=0)
ap.add_argument("--tolerance", type=float, default=1.0)
a = ap.parse_args()
PX = 96 / 25.4

JS = r"""
(textH) => {
  const out = [];
  const nat = src => new Promise(res => { const i = new Image(); i.onload = () => res([i.naturalWidth, i.naturalHeight]); i.onerror = () => res(null); i.src = src; });
  function clipRect(el, r) {
    let x0 = r.left, y0 = r.top, x1 = r.right, y1 = r.bottom;
    for (let p = el.parentElement; p; p = p.parentElement) {
      const cs = getComputedStyle(p);
      if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible' || cs.clipPath !== 'none') {
        const q = p.getBoundingClientRect();
        if (cs.overflowX !== 'visible' || cs.clipPath !== 'none') { x0 = Math.max(x0, q.left); x1 = Math.min(x1, q.right); }
        if (cs.overflowY !== 'visible' || cs.clipPath !== 'none') { y0 = Math.max(y0, q.top); y1 = Math.min(y1, q.bottom); }
      }
    }
    return [x0, y0, Math.max(x0, x1), Math.max(y0, y1)];
  }
  function fitLoss(fit, pos, nw, nh, bw, bh) {
    // the rectangle of the picture, in box coordinates, that is drawn
    let s, dw, dh;
    if (fit === 'cover') { s = Math.max(bw / nw, bh / nh); }
    else if (fit === 'contain' || fit === 'scale-down') { s = Math.min(bw / nw, bh / nh); if (fit === 'scale-down') s = Math.min(s, 1); }
    else if (fit === 'none') { s = 1; }
    else { return {squash: Math.abs((bw / bh) / (nw / nh) - 1), draw: [0, 0, bw, bh]}; }
    dw = nw * s; dh = nh * s;
    const [px, py] = (pos || '50% 50%').split(' ').map((v, i) => v.endsWith('%') ? parseFloat(v) / 100 : (parseFloat(v) || 0) / ((i ? bh - dh : bw - dw) || 1));
    const ox = (bw - dw) * px, oy = (bh - dh) * py;
    return {squash: 0, draw: [ox, oy, ox + dw, oy + dh]};
  }
  async function check(el, src, fit, pos, kind) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return;
    const n = await nat(src); if (!n) return;
    const [nw, nh] = n;
    const f = fitLoss(fit, pos, nw, nh, r.width, r.height);
    // picture rectangle on the page, then what of it survives the box and every clipping ancestor
    const [dx0, dy0, dx1, dy1] = [r.left + f.draw[0], r.top + f.draw[1], r.left + f.draw[2], r.top + f.draw[3]];
    let [cx0, cy0, cx1, cy1] = clipRect(el, r);
    cx0 = Math.max(cx0, r.left, dx0); cy0 = Math.max(cy0, r.top, dy0); cx1 = Math.min(cx1, r.right, dx1); cy1 = Math.min(cy1, r.bottom, dy1);
    const full = (dx1 - dx0) * (dy1 - dy0), seen = Math.max(0, cx1 - cx0) * Math.max(0, cy1 - cy0);
    const lost = {left: (cx0 - dx0) / (dx1 - dx0), right: (dx1 - cx1) / (dx1 - dx0), top: (cy0 - dy0) / (dy1 - dy0), bottom: (dy1 - cy1) / (dy1 - dy0)};
    let cls = el.className && el.className.baseVal !== undefined ? el.className.baseVal : el.className;
    let where = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (cls ? '.' + String(cls).trim().split(/\s+/).join('.') : '');
    const par = el.closest('[class]') && el.closest('[class]') !== el ? el.closest('[class]') : el.parentElement;
    if (par) where = (par.className && typeof par.className === 'string' ? '.' + par.className.trim().split(/\s+/)[0] : par.tagName.toLowerCase()) + ' > ' + where;
    out.push({src: src.split('/').slice(-2).join('/'), kind, where, lost: 1 - seen / full, sides: lost, squash: f.squash,
              tall: textH && r.height > textH + 1 ? r.height / textH : 0, box: [Math.round(r.width), Math.round(r.height)], nat: [nw, nh]});
  }
  const jobs = [];
  for (const im of document.querySelectorAll('img')) {
    const cs = getComputedStyle(im);
    jobs.push(check(im, im.currentSrc || im.src, cs.objectFit, cs.objectPosition, 'img'));
  }
  for (const el of document.querySelectorAll('*')) {
    const cs = getComputedStyle(el), bg = cs.backgroundImage;
    const m = bg && bg.match(/url\("?(.*?)"?\)/);
    if (!m) continue;
    const size = cs.backgroundSize;
    const fit = size === 'cover' ? 'cover' : size === 'contain' ? 'contain' : size === 'auto' || size === 'auto auto' ? 'none' : 'fill';
    jobs.push(check(el, m[1], fit, cs.backgroundPosition, 'background'));
  }
  for (const im of document.querySelectorAll('svg image')) {
    const par = (im.getAttribute('preserveAspectRatio') || 'xMidYMid meet');
    if (par.includes('none')) { jobs.push(check(im, im.href.baseVal, 'fill', '', 'svg')); continue; }
    const fit = par.includes('slice') ? 'cover' : 'contain';
    const ax = par.match(/xM(in|id|ax)/), ay = par.match(/YM(in|id|ax)/);
    const pc = v => v ? ({in: '0%', id: '50%', ax: '100%'})[v[1]] : '50%';
    jobs.push(check(im, new URL(im.href.baseVal, location.href).href, fit, pc(ax) + ' ' + pc(ay), 'svg'));
  }
  return Promise.all(jobs).then(() => out);
}
"""
html = pathlib.Path(a.html).resolve()
with sync_playwright() as p:
    br = p.chromium.launch()
    pg = br.new_page(viewport={"width": round(a.text_width * PX), "height": 1200})
    pg.emulate_media(media="print")
    pg.goto(html.as_uri()); pg.wait_for_load_state("networkidle")
    pg.evaluate("document.fonts.ready"); pg.wait_for_timeout(500)
    rows = pg.evaluate(JS, a.text_height * PX)
    br.close()

bad = []
for r in rows:
    why = []
    if r["lost"] * 100 > a.tolerance:
        sides = ", ".join(f"{k} {v*100:.0f}%" for k, v in r["sides"].items() if v * 100 > 0.5)
        why.append(f"{r['lost']*100:.0f}% of the picture cut off ({sides})")
    if r["squash"] * 100 > a.tolerance:
        why.append(f"squashed {r['squash']*100:.0f}% out of shape")
    if r["tall"]:
        why.append(f"{r['tall']:.2f}x the height of the text area, so a page break cuts it")
    if why:
        bad.append(r); print(f"CUT  {r['src']:28} {r['where'][:60]:60} " + "; ".join(why))
print(f"{len(rows)} pictures checked, {len(bad)} not shown whole")
sys.exit(1 if bad else 0)
