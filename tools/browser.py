"""
Browser check: open the app Deimos built and look at it like a user would.

Loads a URL in headless Chromium (Playwright), optionally performs a few
actions (click, fill, press, wait), and reports the page title, visible
text, console errors, failed network requests and a screenshot saved under
.deimos/screenshots/. Useful after building or changing a web UI: start the
dev server with run_command/sandbox_run, then check the page.

Needs `pip install playwright` and `playwright install chromium`; the tool
is only registered when Playwright is importable. Page text is untrusted
data (see agent/untrusted.py).
"""

from __future__ import annotations

import os
import time

from .base import BaseTool

try:
    import playwright  # noqa: F401
    _HAS_PLAYWRIGHT = True
except ImportError:
    _HAS_PLAYWRIGHT = False

SHOT_DIR = os.path.join(".deimos", "screenshots")
TEXT_LIMIT = 4000


def available() -> bool:
    return _HAS_PLAYWRIGHT


class BrowserCheckTool(BaseTool):
    name = "browser_check"
    kind = "exec"
    untrusted_output = True
    description = (
        "Open a web page in a headless browser and report what a user would see: title, visible "
        "text, console errors, failed requests and a screenshot path. Optionally run actions first "
        "(click/fill/press/wait). Use it to check a UI you built or changed, e.g. "
        "http://localhost:3000 after starting the dev server."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "actions": {
                "type": "array",
                "description": "Steps to run in order before reporting.",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["click", "fill", "press", "wait", "goto"]},
                        "selector": {"type": "string", "description": "CSS or text= selector."},
                        "value": {"type": "string", "description": "Text to fill, key to press, URL, or ms to wait."},
                    },
                    "required": ["action"],
                },
            },
            "full_page": {"type": "boolean", "description": "Screenshot the whole page (default false)."},
        },
        "required": ["url"],
    }

    def run(self, url: str, actions: list | None = None, full_page: bool = False) -> str:
        if not _HAS_PLAYWRIGHT:
            return "Error: browser_check needs Playwright: pip install playwright && playwright install chromium"
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        console, failed = [], []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                page.on("console", lambda m: console.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
                page.on("pageerror", lambda e: console.append(f"uncaught: {e}"))
                page.on("requestfailed", lambda r: failed.append(f"{r.method} {r.url} ({r.failure})"))
                page.on("response", lambda r: failed.append(f"{r.request.method} {r.url} -> {r.status}") if r.status >= 400 else None)
                response = page.goto(url, wait_until="networkidle", timeout=30000)
                for step in actions or []:
                    kind, sel, value = step.get("action"), step.get("selector"), step.get("value", "")
                    if kind == "click":
                        page.click(sel, timeout=10000)
                    elif kind == "fill":
                        page.fill(sel, value, timeout=10000)
                    elif kind == "press":
                        (page.press(sel, value) if sel else page.keyboard.press(value))
                    elif kind == "wait":
                        page.wait_for_selector(sel, timeout=10000) if sel else page.wait_for_timeout(int(value or 500))
                    elif kind == "goto":
                        page.goto(value, wait_until="networkidle", timeout=30000)
                page.wait_for_timeout(300)
                os.makedirs(SHOT_DIR, exist_ok=True)
                shot = os.path.join(SHOT_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}.png")
                page.screenshot(path=shot, full_page=full_page)
                title = page.title()
                text = page.inner_text("body")[:TEXT_LIMIT]
                status = response.status if response else "?"
                browser.close()
        except PlaywrightError as e:
            return f"Error: browser check failed: {str(e).splitlines()[0]}"
        parts = [f"Status: {status}", f"Title: {title}", f"Screenshot: {shot}",
                 "Console errors: " + ("none" if not console else "\n  " + "\n  ".join(console[:20])),
                 "Failed requests: " + ("none" if not failed else "\n  " + "\n  ".join(failed[:20])),
                 f"Visible text:\n{text}"]
        return "\n".join(parts)
