"""Record a captioned walkthrough of the LogScope dashboard while the pipeline
runs: live charts, full-text search, level filtering, and an error-spike that
trips the alert. Not part of the app.

Prereqs: pipeline running (scripts/devrun.py) + `pip install playwright &&
playwright install chromium`.
Usage: python scripts/record_demo.py [out_dir]
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/logpipe-demo"
URL = "http://localhost:8080"
os.makedirs(OUT, exist_ok=True)


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            device_scale_factor=2,
            record_video_dir=OUT,
            record_video_size={"width": 1280, "height": 800},
        )
        page = ctx.new_page()

        def caption(text: str, hold: float = 0.0) -> None:
            page.evaluate(
                """(t) => {
                  let el = document.getElementById('__cap');
                  if (!el) { el = document.createElement('div'); el.id='__cap';
                    el.style.cssText='position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:99999;background:rgba(10,12,18,.94);color:#fff;padding:12px 24px;border-radius:999px;font:600 17px/1.25 -apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;box-shadow:0 10px 34px rgba(0,0,0,.5);border:1px solid #2a3446;max-width:82vw;text-align:center;';
                    document.body.appendChild(el); }
                  el.textContent = t;
                }""",
                text,
            )
            if hold:
                time.sleep(hold)

        page.goto(URL)
        time.sleep(1.5)
        caption("LogScope — a self-hosted observability pipeline", 3.0)
        caption("Live log volume & error rate across services", 3.5)

        # Full-text search
        caption("Full-text search across every service's logs", 1.2)
        page.fill("#q", "payment")
        time.sleep(3.0)
        page.fill("#q", "")
        time.sleep(1.0)

        # Level filter
        caption("Filter by level — show only errors", 1.0)
        page.select_option("#level", "error")
        time.sleep(3.0)
        page.select_option("#level", "")
        time.sleep(1.0)

        # Error spike
        caption("Deliberately spiking error logs →", 1.5)
        subprocess.Popen([sys.executable, "scripts/spike.py", "90"], cwd=ROOT)
        time.sleep(8.0)  # let it flow through buffer → indexer → dashboard poll
        caption("Error rate jumps — detected in seconds, alert fires", 4.0)

        ctx.close()  # finalizes the video
        browser.close()

    video = next((f for f in os.listdir(OUT) if f.endswith(".webm")), None)
    print(os.path.join(OUT, video) if video else "no video produced")


if __name__ == "__main__":
    main()
