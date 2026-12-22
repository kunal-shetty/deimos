"""Regression tests for accounts, memory and the local web servers."""

import _thread
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import requests
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from auth.manager import AuthError, AuthManager
from test_accounts import SESSION, FakeAuth, _response, _start_login


@pytest.fixture
def auth(tmp_path, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, SESSION))
    auth = AuthManager(session_file=tmp_path / "session.json", url="https://proj.supabase.co", anon_key="anon")
    auth.sign_in("dev@example.com", "pw")
    return auth


def _twin(auth):
    """A second Deimos process sharing the same session file."""
    return AuthManager(session_file=auth.session_file, url="https://proj.supabase.co", anon_key="anon")


# ── Browser sign-in server ───────────────────────────────────────────────────

def _finish(base, token, thread):
    requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                  headers={"X-Deimos-Token": token}, timeout=5)
    thread.join(5)


def test_login_server_starts_without_a_reverse_dns_lookup(monkeypatch):
    # HTTPServer.server_bind calls socket.getfqdn, which can stall for many seconds on macOS
    lookups = []

    def slow_lookup(*args):
        lookups.append(args)
        time.sleep(8)
        return "localhost"

    monkeypatch.setattr(socket, "getfqdn", slow_lookup)
    started = time.monotonic()
    base, token, thread, result = _start_login(FakeAuth())
    assert time.monotonic() - started < 3 and not lookups
    _finish(base, token, thread)
    assert result["ok"] is True


def test_login_page_shows_the_current_email_exactly():
    fake = FakeAuth()
    fake.email = "o'brien\\</script><b>@x.co"
    base, token, thread, _ = _start_login(fake)
    shown = fake.email
    page = requests.get(f"{base}/?t={token}", timeout=5).text
    _finish(base, token, thread)
    literal = re.search(r"CURRENT = (.*);", page).group(1)
    assert json.loads(literal) == shown
    assert page.count("</script>") == 1


def test_login_server_answers_a_body_that_is_not_an_object():
    base, token, thread, _ = _start_login(FakeAuth())
    try:
        reply = requests.post(f"{base}/api/login", json=["a@b.co"], headers={"X-Deimos-Token": token}, timeout=5)
        assert reply.status_code == 400
    finally:
        _finish(base, token, thread)


def test_login_server_stays_quiet_when_the_browser_drops_the_connection(capfd):
    import struct
    base, token, thread, _ = _start_login(FakeAuth())
    s = socket.create_connection(("127.0.0.1", int(base.rsplit(":", 1)[1])))
    s.sendall(b"GET / HTTP/1.1\r\n")
    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))
    s.close()  # sends a reset
    time.sleep(0.5)
    _finish(base, token, thread)
    assert "Traceback" not in capfd.readouterr().err


def test_ctrl_c_skips_the_sign_in_wait():
    from auth.login_server import run_login
    threading.Timer(0.5, _thread.interrupt_main).start()
    started = time.monotonic()
    try:
        assert run_login(FakeAuth(), open_browser=False, timeout=6, announce=lambda m: None) is False
    except KeyboardInterrupt:
        pytest.fail("the interrupt was only delivered after the wait ended")
    assert time.monotonic() - started < 3


# ── Session file and token refresh ───────────────────────────────────────────

def test_a_failed_write_keeps_the_saved_session(auth, monkeypatch):
    before = auth.session_file.read_text(encoding="utf-8")
    monkeypatch.setattr(os, "replace", MagicMock(side_effect=OSError("disk full")))

    def truncate_then_fail(self, *args, **kwargs):
        open(self, "w").close()
        raise OSError("disk full")

    monkeypatch.setattr("pathlib.Path.write_text", truncate_then_fail)
    with pytest.raises(AuthError, match="save"):
        auth.sign_in("dev@example.com", "pw")
    assert auth.session_file.read_text(encoding="utf-8") == before
    assert os.listdir(auth.session_file.parent) == ["session.json"]  # no temporary file left behind


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_session_file_is_never_readable_by_others(auth, monkeypatch):
    modes = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: modes.append(os.stat(a).st_mode & 0o777) or real(a, b))
    auth.sign_in("dev@example.com", "pw")
    assert modes == [0o600] and os.stat(auth.session_file).st_mode & 0o777 == 0o600


def test_a_token_refreshed_by_another_process_is_reused(auth, monkeypatch):
    # Refresh tokens work once: presenting a used one makes Supabase revoke the whole session
    other = _twin(auth)
    for a in (auth, other):
        a.current_session["expires_at"] = int(time.time()) + 30
    sent = []

    def rotate(url, **kw):
        sent.append(kw["json"]["refresh_token"])
        return _response(200, {**SESSION, "access_token": "at-2", "refresh_token": "rt-2"})

    monkeypatch.setattr(requests, "post", rotate)
    assert other.get_access_token() == "at-2"
    assert auth.get_access_token() == "at-2"
    assert sent == ["rt-1"]


@pytest.mark.parametrize("payload", [
    {"error_code": "refresh_token_not_found", "msg": "Invalid Refresh Token: Refresh Token Not Found"},
    {"error": "invalid_grant", "error_description": "Invalid Refresh Token"},
])
def test_an_ended_session_signs_out_instead_of_retrying_forever(auth, monkeypatch, payload):
    auth.current_session["expires_at"] = 0
    calls = []
    monkeypatch.setattr(requests, "post", lambda url, **kw: calls.append(url) or _response(400, payload))
    assert auth.get_access_token() is None and auth.get_access_token() is None
    assert len(calls) == 1 and not auth.is_authenticated() and not auth.session_file.exists()


def test_offline_refresh_keeps_the_session_and_backs_off(auth, monkeypatch):
    auth.current_session["expires_at"] = int(time.time()) + 30
    calls = []

    def offline(url, **kw):
        calls.append(url)
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(requests, "post", offline)
    assert [auth.get_access_token() for _ in range(3)] == ["at-1"] * 3
    assert len(calls) == 1 and auth.is_authenticated()  # each attempt can take TIMEOUT seconds


@pytest.mark.parametrize("payload", [{}, [], {"access_token": "at-2"}])
def test_a_reply_without_tokens_is_an_error_not_a_crash(auth, monkeypatch, payload):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, payload))
    with pytest.raises(AuthError):
        auth.sign_in("dev@example.com", "pw")
    auth.current_session["expires_at"] = 0
    assert auth.get_access_token() == "at-1"


def test_a_wrong_local_clock_does_not_refresh_on_every_request(auth, monkeypatch):
    calls = []
    reply = {**SESSION, "expires_at": int(time.time()) - 7200, "expires_in": 3600}
    monkeypatch.setattr(requests, "post", lambda url, **kw: calls.append(url) or _response(200, reply))
    auth.current_session["expires_at"] = 0
    auth.get_access_token()
    auth.get_access_token()
    assert len(calls) == 1


def test_signing_out_during_a_refresh_stays_signed_out(auth, monkeypatch):
    auth.current_session["expires_at"] = 0
    refreshing, release = threading.Event(), threading.Event()

    def slow(url, **kw):
        if "grant_type=refresh_token" in url:
            refreshing.set()
            release.wait(5)
        return _response(200, SESSION)

    monkeypatch.setattr(requests, "post", slow)
    refresh = threading.Thread(target=auth.get_access_token)
    refresh.start()
    refreshing.wait(5)
    logout = threading.Thread(target=auth.sign_out)
    logout.start()
    time.sleep(0.2)
    release.set()
    refresh.join(5)
    logout.join(5)
    assert not auth.is_authenticated() and not auth.session_file.exists()


def test_a_refresh_does_not_undo_a_logout_in_another_terminal(auth):
    _twin(auth).sign_out()
    auth.current_session["expires_at"] = 0
    auth.get_access_token()
    assert not auth.session_file.exists()


@pytest.mark.parametrize("saved", [
    {"refresh_token": "rt", "access_token": "at", "user_id": "u", "expires_at": "soon"},
    {"refresh_token": "rt"},
])
def test_a_damaged_session_file_reads_as_signed_out(tmp_path, saved):
    path = tmp_path / "session.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    auth = AuthManager(session_file=path, url="https://proj.supabase.co", anon_key="anon")
    assert not auth.is_authenticated() and auth.get_access_token() is None


# ── Dashboard ────────────────────────────────────────────────────────────────

LOCAL = "http://127.0.0.1:8420"


@pytest.fixture
def dashboard():
    from web.dashboard import app
    return TestClient(app, base_url=LOCAL, client=("127.0.0.1", 50000), raise_server_exceptions=False)


def _signed_in(monkeypatch, auth, client):
    monkeypatch.setattr("auth.manager._shared", auth)
    monkeypatch.setattr("memory.supabase_client.get_client", lambda: client)


@pytest.mark.parametrize("headers", [{"origin": "https://evil.example"}, {"host": "evil.example:8420"}])
def test_other_websites_cannot_read_the_live_feed(dashboard, headers):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with dashboard.websocket_connect("ws://127.0.0.1:8420/ws", headers=headers):
            pass


def test_other_websites_cannot_push_to_the_live_feed(dashboard):
    update = {"type": "thought", "message": "hi"}
    assert dashboard.post("/api/push", json=update, headers={"Origin": "https://evil.example"}).status_code == 403
    assert dashboard.post("/api/push", json=update).status_code == 200  # the agent itself
    with dashboard.websocket_connect("ws://127.0.0.1:8420/ws", headers={"Origin": LOCAL}) as ws:
        assert dashboard.post("/api/push", json=update, headers={"Origin": LOCAL}).status_code == 200
        assert ws.receive_json() == update


def test_other_websites_cannot_trigger_api_reads(dashboard, tmp_path):
    # e.g. project_dir=\\\\attacker\\share would make Windows send its credentials there
    params = {"project_dir": str(tmp_path)}
    assert dashboard.get("/api/plans", params=params, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert dashboard.get("/api/plans", params=params, headers={"Sec-Fetch-Site": "same-origin"}).json() == []


def test_dashboard_refuses_other_machines_that_fake_the_host():
    from web.dashboard import app
    remote = TestClient(app, base_url=LOCAL, client=("192.168.1.50", 50000))
    assert remote.get("/api/status").status_code == 403


def test_dashboard_notices_a_login_and_logout_in_the_terminal(dashboard, auth, monkeypatch):
    client = MagicMock()
    client.table.return_value.select.return_value.eq.return_value.order.return_value.execute.return_value.data = []
    dash_auth = _twin(auth)
    _signed_in(monkeypatch, dash_auth, client)
    saved = auth.session_file.read_text(encoding="utf-8")
    assert dashboard.get("/api/memory/facts").status_code == 200
    auth.session_file.unlink()
    assert dashboard.get("/api/memory/facts").status_code == 503
    auth.session_file.write_text(saved, encoding="utf-8")
    assert dashboard.get("/api/memory/facts").status_code == 200


def test_dashboard_reports_a_memory_failure_as_json(dashboard, auth, monkeypatch):
    client = MagicMock()
    client.table.side_effect = httpx.ConnectError("offline")
    _signed_in(monkeypatch, auth, client)
    reply = dashboard.get("/api/conversations")
    assert reply.status_code == 503 and "offline" in reply.json()["detail"]


def test_a_broken_live_feed_connection_does_not_affect_others():
    import asyncio
    from web.dashboard import ConnectionManager
    manager = ConnectionManager()
    got = []

    class Socket:
        def __init__(self, broken):
            self.broken = broken

        async def accept(self):
            pass

        async def send_json(self, message):
            if self.broken:
                manager.disconnect(self)  # its own handler noticed the disconnect first
                raise RuntimeError("closed")
            got.append(message)

    async def scenario():
        for broken in (True, False):
            await manager.connect(Socket(broken))
        await manager.broadcast({"n": 1})
        await manager.broadcast({"n": 2})

    asyncio.run(scenario())
    assert got == [{"n": 1}, {"n": 2}] and len(manager.active_connections) == 1


NODE = shutil.which("node")
DOM_STUB = """
const els = {};
const el = () => ({innerHTML: '', textContent: '', dataset: {}, appendChild(c) { this.innerHTML += c.innerHTML; },
                   classList: {add() {}, remove() {}, replace() {}}});
globalThis.document = {getElementById: id => els[id] ??= el(), createElement: el, querySelectorAll: () => []};
globalThis.window = {location: {host: 'x'}};
globalThis.WebSocket = class {};
globalThis.fetch = async () => ({ok: false, status: 503, json: async () => ({detail: 'Not signed in <b>'})});
"""


def _run_page(calls: str) -> dict:
    from web.dashboard import DASHBOARD_HTML
    script = re.findall(r"<script>(.*?)</script>", DASHBOARD_HTML, re.S)[-1]
    code = DOM_STUB + script + "\nsetTimeout(() => {" + calls + """
        console.log(JSON.stringify(Object.fromEntries(Object.entries(els).map(([k, v]) => [k, v.innerHTML]))));
    }, 50);"""
    out = subprocess.run([NODE, "-"], input=code, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.skipif(not NODE, reason="needs node")
def test_dashboard_escapes_stored_content():
    evil = '<img src=x onerror="alert(1)">'
    step = {"description": evil, "status": evil}
    data = {
        "conversations": [{"title": evil, "started_at": evil, "id": evil}],
        "memory": [{"key": evil, "value": evil, "confidence": evil}],
        "projects": {evil: [{"key": evil, "value": evil}]},
        "plans": [{"title": evil, "id": evil, "status": evil, "task": evil, "steps": [step, evil]}],
    }
    calls = "".join(f"renderTab({json.dumps(k)}, {json.dumps(v)});" for k, v in data.items())
    page = _run_page(calls + f"handleLiveUpdate({json.dumps({'type': evil, 'message': evil})});")
    for name in (*data, "feed-content"):
        assert "&#60;img" in page[name] and "<img" not in page[name], name


@pytest.mark.skipif(not NODE, reason="needs node")
def test_dashboard_shows_why_loading_failed():
    page = _run_page("")
    assert "Not signed in &#60;b&#62;" in page["conversations"]


# ── A2A server ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    [], "x", {"method": "message/send", "params": []},
    {"method": "message/send", "params": {"message": "hi"}},
    {"method": "message/send", "params": {"message": {"parts": ["hi"]}}},
    {"method": "message/send", "params": {"message": {"parts": [{"kind": "text", "text": None}]}}},
])
def test_a2a_rejects_malformed_requests(body):
    from web.a2a import create_app
    client = TestClient(create_app(token="secret", store=MagicMock(), submit=MagicMock()),
                        raise_server_exceptions=False)
    reply = client.post("/", json=body, headers={"Authorization": "Bearer secret"})
    assert reply.status_code == 200 and reply.json()["error"]["code"] in (-32600, -32602)


def test_a2a_cancel_does_not_kill_a_reused_process_id(tmp_path, monkeypatch):
    from agent.jobs import JobStore
    from web import a2a
    store = JobStore(tmp_path / "jobs.db")
    job = store.create("x", str(tmp_path), None)
    store.update(job.id, status="interrupted", pid=os.getpid())  # its process is long gone
    killed = []
    monkeypatch.setattr(a2a, "_terminate", killed.append)
    client = TestClient(a2a.create_app(token="secret", store=store, submit=MagicMock()))
    reply = client.post("/", json={"id": 1, "method": "tasks/cancel", "params": {"id": job.id}},
                        headers={"Authorization": "Bearer secret"}).json()
    assert reply["result"]["status"]["state"] == "canceled" and killed == []


# ── Memory: signed out or offline ────────────────────────────────────────────

DENIED = APIError({"code": "42501", "message": "permission denied for table conversations"})


class BrokenClient:
    """Every database call fails with `error`."""

    def __init__(self, error):
        self.error, self.calls = error, 0

    def table(self, name):
        self.calls += 1
        raise self.error

    rpc = table


def _manager(client):
    from memory.manager import MemoryManager
    with patch("memory.manager.validate_schema", return_value=[]), \
         patch("memory.conversation.get_client", return_value=MagicMock()), \
         patch("memory.episodic.get_client", return_value=client), \
         patch("memory.semantic.get_client", return_value=client), \
         patch("memory.project.get_client", return_value=client), \
         patch("memory.manager.get_client", return_value=client):
        manager = MemoryManager(user_id="u1")
    manager.conversations.client = client
    return manager


@pytest.mark.parametrize("error", [DENIED, httpx.ConnectError("offline")])
def test_a_session_survives_losing_the_database(error, monkeypatch):
    llm = MagicMock()
    llm.chat.return_value = '[{"key": "os", "value": "linux", "project_name": "p"}]'
    for module in ("episodic", "semantic", "project"):
        monkeypatch.setattr(f"memory.{module}.fast_llm", lambda: llm)
    manager, ctx = _manager(BrokenClient(error)), MagicMock()
    assert manager.build_memory_context() is None
    manager.detect_and_inject_project("hello", ctx)
    manager.save_message("user", "hello")
    assert manager.recall("hello") is None and manager.current_title() is None
    manager.set_title("x")
    manager.end_session([{"role": "user", "content": "hello"}])


def test_a_timed_out_database_is_not_retried_on_every_message():
    client = BrokenClient(httpx.ConnectTimeout("slow"))
    manager = _manager(client)
    client.calls = 0
    for _ in range(5):
        manager.save_message("user", "hello")
    assert client.calls == 1


def test_one_failed_step_does_not_lose_the_rest_of_the_session_memory():
    manager = _manager(MagicMock())
    for store in ("conversations", "episodic", "semantic", "project"):
        setattr(manager, store, MagicMock())
    manager.episodic.summarize_conversation.side_effect = httpx.ConnectError("blip")
    manager.end_session([{"role": "user", "content": "hello"}])
    manager.semantic.extract_and_store.assert_called_once()
    manager.project.extract_and_store.assert_called_once()
    manager.conversations.end_conversation.assert_called_once()


def test_signed_out_requests_are_not_sent_to_the_database():
    import memory.supabase_client as sc
    client = sc._AuthedClient(SimpleNamespace(get_access_token=lambda: None))
    with patch.object(sc, "create_client") as create, pytest.raises(RuntimeError, match="signed in"):
        client.table("messages")
    create.assert_not_called()


def test_schema_check_reports_the_real_problem(monkeypatch):
    import memory.supabase_client as sc
    missing = APIError({"code": "PGRST205", "message": "Could not find the table"})
    monkeypatch.setattr(sc, "get_client", lambda: BrokenClient(missing))
    assert len(sc.validate_schema()) == len(sc.REQUIRED_TABLES)
    offline = BrokenClient(httpx.ConnectError("offline"))
    monkeypatch.setattr(sc, "get_client", lambda: offline)
    with pytest.raises(httpx.ConnectError):  # not "run the setup SQL"
        sc.validate_schema()
    assert offline.calls == 1


# ── Memory: resuming ─────────────────────────────────────────────────────────

def _conversations(client):
    from memory.conversation import ConversationStore
    with patch("memory.conversation.get_client", return_value=client):
        return ConversationStore("u1")


def test_resuming_an_unknown_conversation_fails():
    client = MagicMock()
    client.table.return_value.update.return_value.eq.return_value.execute.return_value.data = []
    store = _conversations(client)
    with pytest.raises(ValueError, match="No conversation"):
        store.resume_conversation("someone-elses")
    assert store.conversation_id is None


def test_resume_loads_more_messages_than_one_page():
    rows = [{"id": i} for i in range(2300)]

    class Query:
        span = (0, 999)

        def __getattr__(self, name):
            return lambda *a, **k: self

        def range(self, start, end):
            self.span = (start, end)
            return self

        def execute(self):  # the hosted API returns at most 1000 rows
            start, end = self.span
            return SimpleNamespace(data=rows[start:min(end + 1, start + 1000)])

    client = SimpleNamespace(table=lambda name: Query())
    assert _conversations(client).get_messages("c1") == rows


def test_resume_repairs_tool_calls_without_a_saved_result():
    def call(*ids):
        return {"role": "assistant", "content": {"role": "assistant", "content": None, "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "run", "arguments": "{}"}} for i in ids]}}

    def result(i):
        return {"role": "tool", "content": {"tool_call_id": i, "name": "run", "content": "ok"}}

    manager = _manager(MagicMock())
    manager.resumed = True
    manager.conversations = MagicMock()
    manager.conversations.get_messages.return_value = [
        {"role": "user", "content": "go"}, call("a", "b"), result("a"),
        {"role": "user", "content": "again"}, result("lost"), call("c")]
    messages = manager.load_resumed_messages()
    ids = [b["tool_use_id"] for m in messages if isinstance(m["content"], list) for b in m["content"]]
    assert ids == ["a", "b", "c"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "user", "user", "assistant", "user"]


# ── Memory: secrets ──────────────────────────────────────────────────────────

SECRETS = [
    "sk-ant-api03-abcdefghijklmnop1234", "gsk_abcdefghijklmnop12345678", "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "AKIAIOSFODNN7EXAMPLE", "tvly-abcdefghijklmnop1234", "xoxb-1234567890-abcdefghij",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_known_token_formats_are_redacted(secret):
    from memory.redact import redact
    assert redact(f"use {secret} please") == "use [redacted] please"


@pytest.mark.parametrize("text, kept", [
    ("DB_PASSWORD=correcthorse\nPORT=5432", "DB_PASSWORD=[redacted]\nPORT=5432"),
    ('{"api_key": "abc123def456"}', '{"api_key": "[redacted]"}'),
    ("my password is hunter2222", "my password is [redacted]"),
    ("postgres://bob:s3cretpw@db/x", "postgres://bob:[redacted]@db/x"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----\nok", "[redacted]\nok"),
])
def test_assigned_secrets_are_redacted(text, kept):
    from memory.redact import redact
    assert redact(text) == kept


@pytest.mark.parametrize("text", [
    "token = get_token()", 'API_KEY = os.getenv("API_KEY")', "password: str", "the token is expired",
    "max_tokens=128000000", "git commit 898c3e6d0003b01b7ee55c744b83d0bc9e6aaaaa", "http://localhost:8420/a@b",
])
def test_ordinary_code_is_not_redacted(text):
    from memory.redact import redact
    assert redact(text) == text


def test_configured_keys_are_redacted(monkeypatch):
    from memory.redact import redact
    monkeypatch.setenv("ODD_SERVICE_KEY", "plainlookingvalue")
    assert redact("got plainlookingvalue back") == "got [redacted] back"


def test_saved_messages_do_not_contain_secrets_and_stay_valid():
    client = MagicMock()
    store = _conversations(client)
    store.conversation_id = "c1"
    arguments = json.dumps({"path": ".env", "content": f'A_TOKEN="{SECRETS[0]}"\nB_SECRET=abcdefghij\n'
                                                       "-----BEGIN PRIVATE KEY-----\nMIIabc"})
    store.save_message("assistant", {
        "content": None, "tool_calls": [{"id": "1", "function": {"name": "write_file", "arguments": arguments}}],
        "_anthropic": [{"type": "thinking", "thinking": f"key {SECRETS[1]}", "signature": "sig"},
                       {"type": "thinking", "thinking": "fine", "signature": SECRETS[1]},
                       {"type": "tool_use", "id": "1", "input": {"content": SECRETS[0]}}]})
    saved = client.table.return_value.insert.call_args.args[0]["content"]
    text = json.dumps(saved["tool_calls"])
    assert not any(s in text for s in (SECRETS[0], "abcdefghij", "MIIabc"))
    assert json.loads(saved["tool_calls"][0]["function"]["arguments"])["path"] == ".env"
    # Claude rejects a signed thinking block whose text changed, so it's dropped, not edited
    assert [b["type"] for b in saved["_anthropic"]] == ["thinking", "tool_use"]
    assert saved["_anthropic"][0] == {"type": "thinking", "thinking": "fine", "signature": SECRETS[1]}
    assert saved["_anthropic"][1]["input"]["content"] == "[redacted]"


def _store(cls, module):
    client = MagicMock()
    client.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
    client.table.return_value.select.return_value.eq.return_value.eq.return_value.eq.return_value \
        .execute.return_value.data = []
    with patch(f"memory.{module}.get_client", return_value=client):
        return cls("u1"), client.table.return_value.insert


def test_secrets_are_not_stored_as_facts(monkeypatch):
    from memory.project import ProjectMemory
    from memory.semantic import SemanticMemory
    facts = [{"key": "db_password", "value": "hunter2222", "project_name": "p"},
             {"key": "os", "value": "linux", "project_name": "p"}]
    llm = SimpleNamespace(chat=lambda *a, **k: json.dumps(facts))
    for cls, module in ((SemanticMemory, "semantic"), (ProjectMemory, "project")):
        monkeypatch.setattr(f"memory.{module}.fast_llm", lambda: llm)
        store, insert = _store(cls, module)
        store.extract_and_store([{"role": "user", "content": "hi"}])
        assert [c.args[0]["value"] for c in insert.call_args_list] == ["linux"]


def test_summaries_titles_and_procedures_are_redacted(tmp_path):
    from memory.episodic import EpisodicMemory
    from memory.procedural import ProceduralMemory
    store, insert = _store(EpisodicMemory, "episodic")
    store._maybe_compress = lambda: None
    store.save_summary("c1", f"used {SECRETS[0]}")
    assert insert.call_args.args[0]["summary"] == "used [redacted]"
    conversations = _conversations(MagicMock())
    conversations.conversation_id = "c1"
    conversations.set_title(f"key {SECRETS[0]}")
    assert conversations.client.table.return_value.update.call_args.args[0]["title"] == "key [redacted]"
    ProceduralMemory(tmp_path / "p.json").add(f"auth fails with {SECRETS[0]}", [f"export {SECRETS[1]}"], "global",
                                             source=f"use {SECRETS[2]}")
    assert not any(s in (tmp_path / "p.json").read_text(encoding="utf-8") for s in SECRETS)


# ── Memory: what gets learned ────────────────────────────────────────────────

def test_odd_facts_from_the_model_do_not_stop_the_rest(monkeypatch):
    from memory.project import ProjectMemory
    from memory.semantic import SemanticMemory
    facts = [{"key": "a", "value": None, "project_name": "p"},
             {"key": "langs", "value": ["python", "go"], "confidence": "high", "project_name": "p"},
             {"key": "os", "value": "linux", "confidence": 90, "project_name": "p"}]
    llm = SimpleNamespace(chat=lambda *a, **k: json.dumps(facts))
    for cls, module in ((SemanticMemory, "semantic"), (ProjectMemory, "project")):
        monkeypatch.setattr(f"memory.{module}.fast_llm", lambda: llm)
        store, insert = _store(cls, module)
        store.extract_and_store([{"role": "user", "content": "hi"}])
        assert [(c.args[0]["value"], c.args[0]["confidence"]) for c in insert.call_args_list] == \
            [("python, go", 0.75), ("linux", 1.0)]


def test_transcripts_hold_what_the_user_said_not_recalled_context():
    # Re-reading recalled facts would reinforce them every session, and the context
    # used to push the user's own words past the per-message limit
    from agent.core import Agent
    from memory.episodic import _messages_to_transcript
    agent = Agent.__new__(Agent)
    agent.memory = SimpleNamespace(recall=lambda text: "## Relevant memory\n- (fact) editor: vim\n" + "x" * 900)
    agent._git_context = lambda: "### Git\n- Branch: main"
    turn = agent._turn_message("please add a parser")
    assert "editor: vim" in turn
    assert _messages_to_transcript([{"role": "user", "content": turn}]) == "USER: please add a parser"

    from memory.manager import MemoryManager
    from agent.context import Context
    manager = MemoryManager.__new__(MemoryManager)
    manager._active_project = None
    manager.project = SimpleNamespace(detect_project=lambda t: "Deimos", as_prompt_block=lambda n: "- db: sqlite")
    ctx = Context("s")
    manager.detect_and_inject_project("hi", ctx)
    assert len(ctx.messages) == 2 and "sqlite" not in _messages_to_transcript(ctx.messages)


def test_core_facts_with_extra_spaces_are_not_recalled_twice():
    from memory.recall import format_recall
    assert format_recall([{"kind": "fact", "body": "bio: a\nb"}], skip_bodies={"bio: a\nb"}) is None


# ── Procedural memory ────────────────────────────────────────────────────────

def test_two_processes_do_not_overwrite_each_others_procedures(tmp_path):
    from memory.procedural import ProceduralMemory
    first, second = ProceduralMemory(tmp_path / "p.json"), ProceduralMemory(tmp_path / "p.json")
    assert first.all() == second.all() == []
    first.add("one happens", ["a"], "global")
    second.add("two happens", ["b"], "global")
    assert {p.trigger for p in first.all()} == {"one happens", "two happens"}


def test_a_procedure_learned_during_consolidation_is_kept(tmp_path, monkeypatch):
    from memory import consolidate as mod
    from memory.procedural import ProceduralMemory
    monkeypatch.setattr(mod, "STAMP_FILE", tmp_path / "stamp")
    store = ProceduralMemory(tmp_path / "p.json")
    store.add("long one", [f"step {i}" for i in range(8)], "global")

    class SlowLLM:
        def complete_json(self, **kwargs):
            store.add("learned meanwhile", ["x"], "global")
            return {"trigger": "long one", "steps": ["short"]}

    mod.consolidate(store, llm=SlowLLM())
    assert {p.trigger: p.steps for p in store.all()} == {"long one": ["short"], "learned meanwhile": ["x"]}


def test_one_bad_procedure_does_not_erase_the_others(tmp_path):
    from memory.procedural import ProceduralMemory
    path = tmp_path / "p.json"
    ProceduralMemory(path).add("good one", ["a"], "global")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["procedures"] += [{**data["procedures"][0], "id": "new", "added_later": 1}, {"id": "x"}, "junk"]
    path.write_text(json.dumps(data), encoding="utf-8")
    store = ProceduralMemory(path)
    store.add("another", ["b"], "global")
    assert [p.trigger for p in store.all()] == ["good one", "good one", "another"]
    path.write_text("[]", encoding="utf-8")
    assert ProceduralMemory(path).all() == []


def test_a_locked_procedures_file_is_not_treated_as_empty(tmp_path, monkeypatch):
    import builtins
    from memory.procedural import ProceduralMemory
    path = tmp_path / "p.json"
    ProceduralMemory(path).add("keep me", ["a"], "global")
    real, store = open, ProceduralMemory(path)

    def locked(file, mode="r", *a, **k):
        if str(file) == str(path) and "r" in mode:
            raise PermissionError("in use")
        return real(file, mode, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", locked)
        with pytest.raises(OSError):
            store.add("new", ["b"], "global")
    assert [p.trigger for p in store.all()] == ["keep me"]


# ── Setup ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("provider", ["groq", "anthropic"])
def test_a_key_with_characters_no_key_has_is_rejected(provider, monkeypatch):
    # e.g. smart quotes from a web page; HTTP headers can't carry them
    from commands import setup

    def get(url, headers, **kw):
        headers["Authorization"].encode("latin-1")
        return _response(200, {"data": []})

    monkeypatch.setattr(requests, "get", get)
    fake = MagicMock(side_effect=UnicodeEncodeError("ascii", "x", 0, 1, "bad"))
    monkeypatch.setattr("anthropic.Anthropic", fake)
    assert setup.check_key(provider, "\u201cgsk_abc\u201d") == (False, None)
