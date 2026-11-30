"""Wake the website before the A-share session, so its own clock computes the day's screens on time.

    python scripts/wake_site.py [URL]

Streamlit Community Cloud puts a free app to sleep after 12 hours without a visitor, and a sleeping app computes
nothing (the live screens, the after-close lists). A plain HTTP request doesn't wake it - it gets the "gone to
sleep" page, whose button has to be pressed - so this opens the site in a real (headless) browser, presses the
button if it is there, then loads the app itself and stays a minute, which starts the app's scheduler. One
visit covers the trading day: the next sleep is 12 hours later.

Run by .github/workflows/wake.yml each weekday morning (Beijing). Exit code 0 once the app answers.
"""

from __future__ import annotations

import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

SITE = (sys.argv[1] if len(sys.argv) > 1 else "https://china-hk-markets.streamlit.app").rstrip("/")
APP = SITE + "/~/+/?lang=zh"          # the app itself, without Streamlit Cloud's frame
HEALTH = SITE + "/~/+/_stcore/health"


def healthy() -> bool:
    try:
        with urllib.request.urlopen(HEALTH, timeout=10) as r:
            return r.read().strip() == b"ok"
    except OSError:
        return False


def main() -> int:
    t0 = time.time()
    print(f"health before: {'ok' if healthy() else 'not answering (asleep or starting)'}", flush=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(SITE, wait_until="domcontentloaded", timeout=90_000)
        button = page.get_by_role("button", name="get this app back up", exact=False)
        try:
            button.wait_for(timeout=15_000)
            print("the app was asleep: pressing the wake button", flush=True)
            button.click()
        except Exception:  # noqa: BLE001 - no button: the app is awake (or starting)
            print("no wake button: the app is awake or already starting", flush=True)
        deadline = time.time() + 300                       # a cold start takes 1-3 minutes
        while not healthy():
            if time.time() > deadline:
                print("the app did not answer within 5 minutes", flush=True)
                browser.close()
                return 1
            time.sleep(10)
        print(f"healthy after {time.time() - t0:.0f} s; opening the app so its scheduler starts", flush=True)
        page.goto(APP, wait_until="domcontentloaded", timeout=90_000)
        try:
            page.get_by_text("尾盘选股").first.wait_for(timeout=120_000)
            print("the app's front page loaded", flush=True)
        except Exception:  # noqa: BLE001
            print("the front page didn't show its title in 2 minutes (the app answers its health check)", flush=True)
        page.wait_for_timeout(60_000)                     # stay a minute: the first page run starts the clock
        browser.close()
    print(f"done in {time.time() - t0:.0f} s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
