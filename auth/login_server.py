"""
`deimos login`: a sign-in / sign-up page served on 127.0.0.1 and opened in the
browser. The page posts the email and password back to this local server,
which talks to Supabase Auth and saves the session; the terminal continues
as soon as the account is signed in.

Only requests carrying the one-time token from the opened URL, sent to the
exact local host:port, are accepted, so other pages can't drive the form.
"""

from __future__ import annotations

import json
import secrets
import socketserver
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from auth.manager import AuthError, AuthManager

TIMEOUT_SECONDS = 600


class _Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind also looks up the host's full name (socket.getfqdn), a
        # reverse-DNS query that can stall for many seconds on macOS. Nothing here needs it.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # A dropped browser connection shouldn't print a traceback in the terminal
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


def run_login(auth: AuthManager, open_browser: bool = True, timeout: float = TIMEOUT_SECONDS,
              announce=print) -> bool:
    """Serve the page until the user signs in (True), or the timeout/Ctrl+C (False)."""
    token = secrets.token_urlsafe(24)
    done = threading.Event()
    server = _Server(("127.0.0.1", 0), _handler(auth, token, done))
    host = f"127.0.0.1:{server.server_address[1]}"
    url = f"http://{host}/?t={token}"
    threading.Thread(target=server.serve_forever, daemon=True).start()

    announce(f"Opening {url} to sign in.")
    announce("If the browser doesn't open, paste that link into it. Press ctrl+c to skip.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        deadline = time.monotonic() + timeout
        # Short waits: on Windows, ctrl+c isn't delivered until a wait returns
        while not (signed_in := done.wait(0.2)) and time.monotonic() < deadline:
            pass
    except KeyboardInterrupt:
        signed_in = False
    finally:
        threading.Timer(1.0, server.shutdown).start()  # let the success response reach the browser
    return signed_in and auth.is_authenticated()


def _handler(auth: AuthManager, token: str, done: threading.Event):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # keep the terminal quiet

        def _host_ok(self) -> bool:
            return self.headers.get("Host") == f"127.0.0.1:{self.server.server_address[1]}"

        def _send(self, status: int, body: bytes, content_type: str):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict):
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def do_GET(self):
            if not self._host_ok() or self.path != f"/?t={token}":
                self._send(404, b"Not found", "text/plain")
                return
            email = (auth.is_authenticated() and auth.get_email()) or ""
            # A JavaScript string literal that can't close the <script> element
            literal = json.dumps(email).replace("<", "\\u003c")
            page = PAGE.replace("__TOKEN__", token).replace('"__CURRENT__"', literal)
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-Deimos-Token") != token:
                self._json(403, {"ok": False, "message": "This sign-in link has expired. Run `deimos login` again."})
                return
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("not an object")
                email = str(body.get("email", "")).strip()
                password = str(body.get("password", ""))
            except (ValueError, TypeError):
                self._json(400, {"ok": False, "message": "Bad request."})
                return
            if not email or "@" not in email or not password:
                self._json(400, {"ok": False, "message": "Enter your email and password."})
                return
            try:
                if self.path == "/api/signup":
                    state = auth.sign_up(email, password)
                elif self.path == "/api/login":
                    auth.sign_in(email, password)
                    state = "signed_in"
                else:
                    self._json(404, {"ok": False, "message": "Not found."})
                    return
            except AuthError as e:
                self._json(400, {"ok": False, "message": str(e)})
                return
            if state == "signed_in":
                self._json(200, {"ok": True, "state": state, "email": auth.get_email()})
                done.set()
            else:
                self._json(200, {"ok": True, "state": state,
                                 "message": f"We sent a confirmation link to {email}. Open it, then sign in here."})

    return Handler


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in to Deimos</title>
<style>
  :root {
    --bg: #0e1116; --panel: #161b22; --border: #2a313c; --text: #e6edf3; --muted: #8b949e;
    --accent: #5fd7ff; --accent-ink: #04202b; --error: #ff7b72; --ok: #7ee787; --field: #0d1117;
  }
  @media (prefers-color-scheme: light) {
    :root { --bg: #f6f8fa; --panel: #ffffff; --border: #d0d7de; --text: #1f2328; --muted: #656d76;
            --accent: #0969da; --accent-ink: #ffffff; --error: #cf222e; --ok: #1a7f37; --field: #ffffff; }
  }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg);
         color: var(--text); font: 15px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
         padding: 16px; }
  .card { width: 100%; max-width: 380px; background: var(--panel); border: 1px solid var(--border);
          border-radius: 12px; padding: 28px; }
  .brand { font: 600 13px/1 ui-monospace, "Cascadia Code", Menlo, monospace; letter-spacing: .18em;
           color: var(--accent); margin-bottom: 18px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  p.sub { color: var(--muted); margin: 0 0 20px; font-size: 14px; }
  .tabs { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; padding: 4px; border: 1px solid var(--border);
          border-radius: 8px; margin-bottom: 20px; }
  .tabs button { border: 0; background: transparent; color: var(--muted); padding: 7px; border-radius: 6px;
                 font: inherit; cursor: pointer; }
  .tabs button[aria-selected="true"] { background: var(--field); color: var(--text); box-shadow: 0 0 0 1px var(--border); }
  label { display: block; font-size: 13px; color: var(--muted); margin: 14px 0 6px; }
  input { width: 100%; padding: 10px 12px; border: 1px solid var(--border); border-radius: 8px;
          background: var(--field); color: var(--text); font: inherit; }
  input:focus { outline: 2px solid var(--accent); outline-offset: -1px; border-color: transparent; }
  .submit { width: 100%; margin-top: 22px; padding: 11px; border: 0; border-radius: 8px; background: var(--accent);
            color: var(--accent-ink); font: 600 15px/1 inherit; cursor: pointer; }
  .submit:disabled { opacity: .6; cursor: progress; }
  .msg { min-height: 20px; margin-top: 14px; font-size: 14px; }
  .msg.error { color: var(--error); } .msg.ok { color: var(--ok); }
  .done { text-align: center; padding: 8px 0; }
  .done .mark { font-size: 28px; color: var(--ok); }
  .hint { color: var(--muted); font-size: 13px; margin-top: 18px; }
  [hidden] { display: none !important; }
</style>
</head>
<body>
<main class="card">
  <div class="brand">DEIMOS</div>
  <section id="form-view">
    <h1 id="title">Sign in</h1>
    <p class="sub" id="subtitle">Your account keeps Deimos' memory of you and your projects across sessions.</p>
    <div class="tabs" role="tablist">
      <button type="button" role="tab" id="tab-login" aria-selected="true">Sign in</button>
      <button type="button" role="tab" id="tab-signup" aria-selected="false">Create account</button>
    </div>
    <form id="form" novalidate>
      <label for="email">Email</label>
      <input id="email" type="email" autocomplete="email" required autofocus>
      <label for="password">Password</label>
      <input id="password" type="password" autocomplete="current-password" required minlength="8">
      <div id="confirm-row" hidden>
        <label for="confirm">Confirm password</label>
        <input id="confirm" type="password" autocomplete="new-password">
      </div>
      <button class="submit" id="submit" type="submit">Sign in</button>
      <div class="msg" id="msg" role="status" aria-live="polite"></div>
    </form>
    <p class="hint" id="current" hidden></p>
  </section>
  <section id="done-view" class="done" hidden>
    <div class="mark">&#10003;</div>
    <h1>You're signed in</h1>
    <p class="sub" id="done-email"></p>
    <p class="hint">You can close this tab and go back to your terminal.</p>
  </section>
</main>
<script>
  const TOKEN = "__TOKEN__", CURRENT = "__CURRENT__";
  let mode = "login";
  const $ = (id) => document.getElementById(id);
  if (CURRENT) { $("current").hidden = false; $("current").textContent = "Currently signed in as " + CURRENT + "."; }

  function setMode(next) {
    mode = next;
    const signup = mode === "signup";
    $("tab-login").setAttribute("aria-selected", String(!signup));
    $("tab-signup").setAttribute("aria-selected", String(signup));
    $("title").textContent = signup ? "Create your account" : "Sign in";
    $("submit").textContent = signup ? "Create account" : "Sign in";
    $("confirm-row").hidden = !signup;
    $("password").autocomplete = signup ? "new-password" : "current-password";
    show("", "");
  }
  function show(text, kind) { $("msg").textContent = text; $("msg").className = "msg " + kind; }

  $("tab-login").onclick = () => setMode("login");
  $("tab-signup").onclick = () => setMode("signup");

  $("form").onsubmit = async (e) => {
    e.preventDefault();
    const email = $("email").value.trim(), password = $("password").value;
    if (!email || !email.includes("@")) return show("Enter a valid email address.", "error");
    if (password.length < 8) return show("Use a password of at least 8 characters.", "error");
    if (mode === "signup" && password !== $("confirm").value) return show("The passwords don't match.", "error");
    $("submit").disabled = true; show(mode === "signup" ? "Creating your account..." : "Signing in...", "");
    try {
      const res = await fetch(mode === "signup" ? "/api/signup" : "/api/login", {
        method: "POST", headers: {"Content-Type": "application/json", "X-Deimos-Token": TOKEN},
        body: JSON.stringify({email, password}),
      });
      const data = await res.json();
      if (!data.ok) return show(data.message || "Something went wrong.", "error");
      if (data.state === "signed_in") {
        $("form-view").hidden = true; $("done-view").hidden = false;
        $("done-email").textContent = data.email || email;
      } else {
        setMode("login"); $("email").value = email; show(data.message, "ok");
      }
    } catch (err) {
      show("Lost contact with Deimos. Is it still running in your terminal?", "error");
    } finally {
      $("submit").disabled = false;
    }
  };
</script>
</body>
</html>
"""
