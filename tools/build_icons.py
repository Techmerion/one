"""Build the app's icons and brand marks from Techmerion's own logo.

Sources, both from the company's brand files and kept here as the source of truth:
    static/brand/symbol.png     the symbol (circle and green arc), transparent, 631x449
    static/brand/wordmark.svg   the TECHMERION wordmark (charcoal TECH, green MERION), vector

Writes static/brand/wordmark-tight.svg (cut to its letters), symbol-dark.png and wordmark-dark.svg (light, for dark
themes) and the web app's icons in static/icons/. Icons put the symbol on white, so it reads on light and dark tab strips and taskbars alike.

    python tools/build_icons.py
"""

import base64
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
BRAND = ROOT / "static" / "brand"
ICONS = ROOT / "static" / "icons"
CHARCOAL, GREEN = "#2a302d", "#075a49"
LIGHT, LIGHT_GREEN = "#e6e8eb", "#5cc2a6"

# name -> (size, fraction of the width the symbol takes, corner radius as a fraction, transparent corners)
PNGS = {
    "favicon-32.png": (32, 0.86, 0.18, True),
    "apple-touch-icon.png": (180, 0.74, 0, False),  # iOS rounds the corners itself and wants no transparency
    "icon-192.png": (192, 0.74, 0.18, True),
    "icon-512.png": (512, 0.74, 0.18, True),
    "maskable-512.png": (512, 0.58, 0, False),  # the symbol inside the maskable safe zone (the central 80%)
}


def tile(page, size, share, radius, transparent):
    data = base64.b64encode((BRAND / "symbol.png").read_bytes()).decode()
    page.set_viewport_size({"width": size, "height": size})
    page.set_content(
        f"<body style='margin:0;background:transparent'><div style='width:{size}px;height:{size}px;display:grid;"
        f"place-items:center;background:#fff;border-radius:{radius * 100}%'><img style='width:{share * 100}%' "
        f"src='data:image/png;base64,{data}'></div></body>"
    )
    page.wait_for_function("document.images[0].complete")
    return page.screenshot(omit_background=transparent)


def dark_symbol(page):
    """The symbol with its charcoal circle made light and its green made lighter, for dark themes."""
    data = base64.b64encode((BRAND / "symbol.png").read_bytes()).decode()
    page.set_content("<body><canvas></canvas></body>")
    out = page.evaluate(
        """async ([src, light, lightGreen]) => {
        const img = new Image(); img.src = src; await img.decode();
        const c = document.querySelector('canvas'); c.width = img.width; c.height = img.height;
        const g = c.getContext('2d'); g.drawImage(img, 0, 0);
        const d = g.getImageData(0, 0, c.width, c.height), p = d.data;
        const hex = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
        const [lr, lg, lb] = hex(light), [gr, gg, gb] = hex(lightGreen);
        for (let i = 0; i < p.length; i += 4) {
            if (!p[i + 3]) continue;
            const green = p[i + 1] > p[i] + 25;  // the arc and the dot; the circle is a neutral charcoal
            [p[i], p[i + 1], p[i + 2]] = green ? [gr, gg, gb] : [lr, lg, lb];
        }
        g.putImageData(d, 0, 0);
        return c.toDataURL('image/png');
    }""",
        [f"data:image/png;base64,{data}", LIGHT, LIGHT_GREEN],
    )
    return base64.b64decode(out.split(",", 1)[1])


def launch(p):
    """Playwright's own Chromium, else an older download of it, else the Edge every Windows has."""
    try:
        return p.chromium.launch()
    except Exception:
        found = sorted(Path.home().glob("AppData/Local/ms-playwright/chromium-*/chrome-win*/chrome.exe"))
        found += [
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ]
        return p.chromium.launch(executable_path=str(next(path for path in found if path.exists())))


def tight(page, svg):
    """The wordmark cut to its letters: the brand file keeps a wide margin around them, too much beside a menu."""
    page.set_content(f"<body>{svg}</body>")
    box = page.evaluate(
        "(() => { const b = document.querySelector('svg g').getBBox(); "
        "const m = document.querySelector('svg g').getCTM(); "
        "return [b.x * m.a + m.e, b.y * m.d + m.f, b.width * m.a, b.height * m.d]; })()"
    )
    x, y, w, h = (round(v, 1) for v in box)
    head, rest = svg.split(">", 1)
    head = re.sub(r'viewBox="[^"]*"', f'viewBox="{x} {y} {w} {h}"', head)
    head = re.sub(r'width="[^"]*"', f'width="{w}"', head)
    head = re.sub(r'height="[^"]*"', f'height="{h}"', head)
    return head + ">" + rest


def main():
    source = (BRAND / "wordmark.svg").read_text(encoding="utf-8")
    with sync_playwright() as p:
        browser = launch(p)
        page = browser.new_page()
        svg = tight(page, source)
        (BRAND / "wordmark-tight.svg").write_bytes(svg.encode())
        (BRAND / "wordmark-dark.svg").write_bytes(
            svg.replace(CHARCOAL, LIGHT).replace(GREEN, LIGHT_GREEN).encode()
        )
        (BRAND / "symbol-dark.png").write_bytes(dark_symbol(page))
        for name, (size, share, radius, transparent) in PNGS.items():
            (ICONS / name).write_bytes(tile(page, size, share, radius, transparent))
        browser.close()
    print("icons written")


if __name__ == "__main__":
    main()
