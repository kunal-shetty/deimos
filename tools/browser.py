"""
Browser check: open the app Deimos built and look at it like a user would.

Loads a URL in headless Chromium (Playwright), optionally performs a few
actions (click, fill, press, wait), and reports the page title, visible
text, console errors, failed network requests and a screenshot saved under
.deimos/screenshots/. Useful after building or changing a web UI: start the
dev server in the background with run_command, then check the page.

Pages on this machine and the public internet are fine, and so are HTML files
in the project. Other private addresses (the local network, cloud metadata)
and files elsewhere are refused.

Needs `pip install playwright` and `playwright install chromium`; the tool
is only registered when Playwright is importable. Page text is untrusted
data (see agent/untrusted.py).
"""

from __future__ import annotations

import ipaddress
import os
import socket
import time
from urllib.parse import urlsplit
from urllib.request import url2pathname

from .base import BaseTool
from .web_fetch import is_public

try:
    import playwright  # noqa: F401
    _HAS_PLAYWRIGHT = True
except ImportError:
    _HAS_PLAYWRIGHT = False

SHOT_DIR = os.path.join(".deimos", "screenshots")
TEXT_LIMIT = 4000
LINE_LIMIT = 500          # per console message or failed request
LOAD_TIMEOUT_MS = 30000
IDLE_TIMEOUT_MS = 5000    # pages that poll or stream never go idle; report them anyway
ACTION_TIMEOUT_MS = 10000


def available() -> bool:
    return _HAS_PLAYWRIGHT


def refuse(url: str) -> str | None:
    """Why the browser may not open this URL, or None if it may."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return f"invalid URL: {url}"
    if parts.scheme in ("about", "data", "blob"):
        return None
    if parts.scheme == "file":
        root = os.path.realpath(os.getcwd())
        path = os.path.realpath(url2pathname(parts.path))
        try:
            rel = os.path.relpath(path, root)
        except ValueError:  # another drive
            rel = ".."
        if host not in (None, "localhost") or rel.split(os.sep)[0] == "..":
            return f"{url} is outside the project"
        if rel != "." and any(p.startswith(".") for p in rel.split(os.sep)):
            return f"{url} is a hidden file"
        return None
    if parts.scheme not in ("http", "https"):
        return f"only http, https and project file URLs can be opened, not {url}"
    try:
        found = [info[4][0] for info in socket.getaddrinfo(host, None)] if host else []
    except (OSError, UnicodeError):
        return None  # doesn't resolve: the browser reports that better
    for ip in found:
        addr = ipaddress.ip_address(ip.split("%")[0])
        if not (addr.is_loopback or addr.is_unspecified or is_public(ip)):
            return f"{url} is a private network address ({ip})"
    return None


class BrowserCheckTool(BaseTool):
    name = "browser_check"
    kind = "exec"
    untrusted_output = True
    description = (
        "Open a web page in a headless browser and report what a user would see: title, visible "
        "text, console errors, failed requests and a screenshot path. Optionally run actions first "
        "(click/fill/press/wait). Use it to check a UI you built or changed, e.g. "
        "http://localhost:3000 after starting the dev server in the background, or a file:// URL "
        "of an HTML file in the project."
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

        reason = refuse(url)
        if reason:
            return f"Error: browser check refused: {reason}"
        console, failed, refused, reached = [], [], [], []
        where = ""

        def route(r):
            why = refuse(r.request.url)
            if why:
                refused.append(why)
                r.abort("blockedbyclient")
            else:
                r.continue_()

        def on_request(r):
            # Redirects aren't routed, so they can only be noticed here
            why = refuse(r.url) if r.redirected_from else None
            if why:
                reached.append(why)

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                context = browser.new_context(service_workers="block")  # they'd bypass route()
                context.route("**/*", route)
                context.on("request", on_request)
                page = context.new_page()
                page.set_default_timeout(ACTION_TIMEOUT_MS)
                page.on("console", lambda m: console.append(f"{m.type}: {m.text}") if m.type in ("error", "warning") else None)
                page.on("pageerror", lambda e: console.append(f"uncaught: {e}"))
                page.on("requestfailed", lambda r: failed.append(f"{r.method} {r.url} ({r.failure})"))
                page.on("response", lambda r: failed.append(f"{r.request.method} {r.url} -> {r.status}") if r.status >= 400 else None)
                response = self._open(page, url)
                for i, step in enumerate(actions or [], 1):
                    where = f" at step {i}"
                    response = self._act(page, step) or response
                where = ""
                page.wait_for_timeout(300)
                os.makedirs(SHOT_DIR, exist_ok=True)
                shot = os.path.join(SHOT_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}.png")
                # First, because it has a timeout: a page stuck in a script would hang the calls below
                page.screenshot(path=shot, full_page=bool(full_page))
                title = page.title()
                text = page.evaluate("() => document.body ? document.body.innerText "
                                     ": (document.documentElement || {}).textContent") or ""
                status = response.status if response else "?"
                browser.close()
        except (PlaywrightError, ValueError) as e:
            if reached or refused:
                return f"Error: browser check refused{where}: {(reached or refused)[0]}"
            message = str(e)
            if "Executable doesn't exist" in message:
                return "Error: Chromium for Playwright is not installed: run `playwright install chromium`"
            return f"Error: browser check failed{where}: {(message.splitlines() or [type(e).__name__])[0]}"
        if reached:  # don't report what came back from there
            return f"Error: browser check refused: {reached[0]}"
        if len(text) > TEXT_LIMIT:
            text = text[:TEXT_LIMIT] + f"\n[... text clipped at {TEXT_LIMIT} characters ...]"
        parts = [f"Status: {status}", f"Title: {title}", f"Screenshot: {shot}",
                 "Console errors: " + self._listed(console),
                 "Failed requests: " + self._listed(failed),
                 f"Visible text:\n{text}"]
        return "\n".join(parts)

    @staticmethod
    def _listed(lines: list[str]) -> str:
        if not lines:
            return "none"
        more = f"\n  ... {len(lines) - 20} more" if len(lines) > 20 else ""
        return "\n  " + "\n  ".join(line[:LINE_LIMIT] for line in lines[:20]) + more

    @staticmethod
    def _open(page, url: str):
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        response = page.goto(url, wait_until="load", timeout=LOAD_TIMEOUT_MS)
        try:
            page.wait_for_load_state("networkidle", timeout=IDLE_TIMEOUT_MS)
        except PlaywrightTimeout:
            pass
        return response

    def _act(self, page, step: dict):
        """Run one action. Returns the response of a goto."""
        if not isinstance(step, dict):
            raise ValueError(f"an action must be an object, got {step!r}")
        kind, sel = step.get("action"), step.get("selector")
        value = "" if step.get("value") is None else str(step["value"])
        if kind in ("click", "fill") and not sel:
            raise ValueError(f"{kind} needs a selector")
        if kind in ("press", "goto") and not value:
            raise ValueError(f"{kind} needs a value")
        if kind == "click":
            page.click(sel)
        elif kind == "fill":
            page.fill(sel, value)
        elif kind == "press":
            page.press(sel, value) if sel else page.keyboard.press(value)
        elif kind == "wait":
            if sel:
                page.wait_for_selector(sel)
            elif value and not value.isdigit():
                raise ValueError(f"wait needs a selector or a number of ms, got {value!r}")
            else:
                page.wait_for_timeout(min(int(value or 500), LOAD_TIMEOUT_MS))
        elif kind == "goto":
            return self._open(page, value)
        else:
            raise ValueError(f"unknown action {kind!r}")
        return None
