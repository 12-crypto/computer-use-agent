"""
scripts/debug_parabank.py
Checks what text is actually on the ParaBank login page.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from playwright.sync_api import sync_playwright
import time

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto("https://parabank.parasoft.com/parabank/index.htm", timeout=30000)
    time.sleep(2)
    title = page.title()
    body_text = page.inner_text("body")[:500]
    url = page.url
    print(f"URL: {url}")
    print(f"Title: {title}")
    print(f"Body (first 500 chars):\n{body_text}")
    page.screenshot(path="evidence/debug_login_page.png")
    browser.close()
