#!/usr/bin/env python3
"""Re-take the README screenshots from a running app (default http://localhost:8000).

Needs:  pip install playwright && playwright install chromium
Before running: open the app, click "Generate options" (with ANTHROPIC_API_KEY set), so the inbox has options.
Usage:  python scripts/take_screenshots.py [base_url] [chrome_path]
"""
import pathlib
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
CHROME = sys.argv[2] if len(sys.argv) > 2 else None
OUT = pathlib.Path(__file__).resolve().parent.parent / "docs" / "img"

with sync_playwright() as p:
    browser = p.chromium.launch(**({"executable_path": CHROME, "args": ["--no-sandbox"]} if CHROME else {}))
    page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=1.5)
    page.goto(BASE)
    page.wait_for_selector("#nav button")
    page.wait_for_selector(".opt", timeout=5000)  # fails if no options were generated yet
    page.screenshot(path=str(OUT / "01-review-inbox.png"), full_page=True)
    if page.locator(".card.none").count():
        page.locator(".card.none").first.screenshot(path=str(OUT / "02-no-eligible.png"))
    page.locator(".card:has(.opt)").first.screenshot(path=str(OUT / "03-options-with-proof.png"))
    page.click("nav button:has-text('Schedule')")
    page.wait_for_timeout(500)
    page.screenshot(path=str(OUT / "05-schedule.png"), full_page=True)
    browser.close()
print("saved to", OUT)
