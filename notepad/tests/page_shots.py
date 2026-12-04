"""Screenshots of the page. Blocks /seen so taking a picture does not mark items read.
Usage: python3 tests/page_shots.py BASE_URL OUTDIR PREFIX"""
import sys
from playwright.sync_api import sync_playwright

base, out, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
full = len(sys.argv) > 4
with sync_playwright() as p:
    b = p.chromium.launch()
    for scheme in ("light", "dark"):
        for name, vp, mobile in (("phone", {"width": 390, "height": 844}, True), ("desktop", {"width": 1280, "height": 900}, False)):
            ctx = b.new_context(viewport=vp, color_scheme=scheme, device_scale_factor=2 if mobile else 1,
                                is_mobile=mobile, has_touch=mobile, reduced_motion="reduce")
            pg = ctx.new_page()
            pg.route("**/seen", lambda r: r.abort())
            pg.goto(base)
            pg.wait_for_load_state("networkidle")
            pg.evaluate("document.fonts.ready")
            sw = pg.evaluate("document.documentElement.scrollWidth")
            path = f"{out}/{prefix}-{name}-{scheme}.png"
            pg.screenshot(path=path, full_page=True)
            print(path, "scrollWidth", sw, "viewport", vp["width"])
            ctx.close()
    b.close()
