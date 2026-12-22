"""Deterministic dashboard capture, never an autonomous computer-use agent.
Production MUST run under the dedicated non-root, network-restricted renderer container.
No --no-sandbox except an explicit synthetic fixture test flag, forbidden in production.
"""

import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright
from core.validation import walkthrough_steps

CSP = "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; base-uri 'none'; form-action 'none'"


def render(html: bytes, audio: Path, output: Path, steps: list, *, synthetic_test=False):
    steps = walkthrough_steps(steps) or [{"x": 350, "y": 200, "seconds": 5}]
    if synthetic_test and os.getenv("TECHMERION_MODE") == "production":
        raise RuntimeError("Synthetic unsandboxed renderer forbidden in production")
    if len(html) > 8 * 1024 * 1024:
        raise ValueError("Dashboard capture input exceeds 8 MiB")
    duration = sum(step["seconds"] for step in steps)
    if duration > 600:
        raise ValueError("Walkthrough exceeds ten minutes")
    with tempfile.TemporaryDirectory(prefix="techmerion-render-") as temp:
        with sync_playwright() as p:
            kwargs = {"headless": True, "chromium_sandbox": not synthetic_test}
            executable = os.getenv("CHROMIUM_PATH")
            if executable:
                kwargs["executable_path"] = executable
            browser = p.chromium.launch(**kwargs)
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                record_video_dir=temp,
                record_video_size={"width": 1280, "height": 800},
                accept_downloads=False,
                service_workers="block",
            )
            endpoint = "https://render.invalid/dashboard"

            def route(request):
                if (
                    request.request.url == endpoint
                    and request.request.is_navigation_request()
                    and request.request.frame == page.main_frame
                ):
                    request.fulfill(
                        body=html, content_type="text/html", headers={"Content-Security-Policy": CSP}
                    )
                else:
                    request.abort()

            page = context.new_page()
            context.route("**/*", route)
            page.on("popup", lambda popup: popup.close())
            page.goto(endpoint, wait_until="load", timeout=15000)
            page.evaluate("""() => { const c=document.createElement('div'); c.id='techmerion-cursor';
                c.textContent='➤'; Object.assign(c.style,{position:'fixed',left:'30px',top:'30px',fontSize:'38px',
                color:'#a34b19',zIndex:'2147483647',pointerEvents:'none',textShadow:'0 1px 2px white',transform:'rotate(-35deg)'});
                document.body.append(c); }""")
            for step in steps:
                if step.get("selector"):
                    target = page.locator(step["selector"]).first
                    target.scroll_into_view_if_needed(timeout=5000)
                    box = target.bounding_box()
                    if not box:
                        raise ValueError("Walkthrough target is not visible")
                    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    target.evaluate("e => {e.style.outline='3px solid #a34b19';e.style.outlineOffset='5px'}")
                else:
                    x, y = step.get("x", 350), step.get("y", 200)
                if step.get("scroll_y"):
                    page.mouse.wheel(0, step["scroll_y"])
                page.mouse.move(x, y, steps=18)
                page.evaluate(
                    "([x,y])=>{const c=document.getElementById('techmerion-cursor');if(c){c.style.left=x+'px';c.style.top=y+'px'}}",
                    [x, y],
                )
                page.wait_for_timeout(step["seconds"] * 1000)
            video = page.video
            context.close()
            source = Path(video.path())
            browser.close()
        output.parent.mkdir(parents=True, exist_ok=True)
        # All input paths are generated locally; no shell, no remote media arguments.
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-i",
                str(source),
                "-i",
                str(audio),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                "-shortest",
                str(output),
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", required=True)
    parser.add_argument("--audio", required=True)
    parser.add_argument("--steps", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    render(
        Path(args.html).read_bytes(),
        Path(args.audio),
        Path(args.output),
        json.loads(Path(args.steps).read_text()),
    )
