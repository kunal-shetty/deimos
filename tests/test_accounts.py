import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from auth.manager import AuthError, AuthManager


def _response(status, payload):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    return r


SESSION = {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600,
           "user": {"id": "user-123", "email": "dev@example.com"}}


@pytest.fixture
def auth(tmp_path):
    return AuthManager(session_file=tmp_path / "session.json", url="https://proj.supabase.co", anon_key="anon")


# ── Account actions ──────────────────────────────────────────────────────────

def test_sign_in_saves_the_session(auth, monkeypatch):
    calls = []
    monkeypatch.setattr(requests, "post", lambda url, **kw: calls.append((url, kw)) or _response(200, SESSION))
    auth.sign_in("dev@example.com", "hunter22")

    assert auth.get_user_id() == "user-123" and auth.get_email() == "dev@example.com"
    url, kw = calls[0]
    assert url.endswith("/auth/v1/token?grant_type=password") and kw["headers"]["apikey"] == "anon"
    saved = json.loads(auth.session_file.read_text())
    assert saved["refresh_token"] == "rt-1"
    assert AuthManager(session_file=auth.session_file, url="u", anon_key="k").is_authenticated()


def test_sign_up_with_email_confirmation(auth, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, {"id": "u1", "email": "a@b.co", "identities": [{}]}))
    assert auth.sign_up("a@b.co", "longpassword") == "confirm_email"
    assert not auth.is_authenticated()


def test_sign_up_existing_email(auth, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, {"id": "u1", "identities": []}))
    with pytest.raises(AuthError, match="already exists"):
        auth.sign_up("a@b.co", "longpassword")


@pytest.mark.parametrize("payload, message", [
    ({"error_code": "invalid_credentials", "msg": "Invalid login credentials"}, "Wrong email or password."),
    ({"error": "invalid_grant", "error_description": "Invalid login credentials"}, "Wrong email or password."),
    ({"error_code": "email_not_confirmed"}, "Confirm your email first"),
    ({"msg": "Password should be at least 6 characters"}, "Password should be at least 6 characters"),
])
def test_error_messages(auth, monkeypatch, payload, message):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(400, payload))
    with pytest.raises(AuthError, match=message):
        auth.sign_in("a@b.co", "x")


def test_expiring_token_is_refreshed(auth, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, SESSION))
    auth.sign_in("dev@example.com", "pw")
    auth.current_session["expires_at"] = int(time.time()) + 30  # inside the refresh margin

    refreshed = {**SESSION, "access_token": "at-2", "refresh_token": "rt-2"}
    seen = []
    monkeypatch.setattr(requests, "post", lambda url, **kw: seen.append(kw["json"]) or _response(200, refreshed))
    assert auth.get_access_token() == "at-2"
    assert seen == [{"refresh_token": "rt-1"}]
    assert auth.get_access_token() == "at-2" and len(seen) == 1  # fresh now; no second refresh


def test_sign_out_forgets_the_session(auth, monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: _response(200, SESSION))
    auth.sign_in("dev@example.com", "pw")
    auth.sign_out()
    assert not auth.is_authenticated() and not auth.session_file.exists()


# ── Browser sign-in page ─────────────────────────────────────────────────────

class FakeAuth:
    def __init__(self):
        self.email = None

    def is_authenticated(self):
        return self.email is not None

    def get_email(self):
        return self.email

    def sign_in(self, email, password):
        if password != "right-password":
            raise AuthError("Wrong email or password.")
        self.email = email

    def sign_up(self, email, password):
        return "confirm_email"


def _start_login(fake):
    from auth.login_server import run_login
    urls, result = [], {}
    thread = threading.Thread(target=lambda: result.update(ok=run_login(
        fake, open_browser=False, timeout=10, announce=lambda m: urls.append(m))), daemon=True)
    thread.start()
    for _ in range(100):
        if urls:
            break
        time.sleep(0.05)
    url = urls[0].split()[1]
    base, token = url.split("/?t=")
    return base, token, thread, result


def test_login_page_signs_in_and_returns_to_the_terminal():
    fake = FakeAuth()
    base, token, thread, result = _start_login(fake)

    page = requests.get(f"{base}/?t={token}", timeout=5)
    assert page.status_code == 200 and "Sign in to Deimos" in page.text and token in page.text

    wrong = requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "nope"},
                          headers={"X-Deimos-Token": token}, timeout=5)
    assert wrong.status_code == 400 and wrong.json()["message"] == "Wrong email or password."

    signup = requests.post(f"{base}/api/signup", json={"email": "a@b.co", "password": "whatever1"},
                           headers={"X-Deimos-Token": token}, timeout=5)
    assert signup.json()["state"] == "confirm_email"

    ok = requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                       headers={"X-Deimos-Token": token}, timeout=5)
    assert ok.json() == {"ok": True, "state": "signed_in", "email": "a@b.co"}
    thread.join(5)
    assert result["ok"] is True


def test_login_page_rejects_requests_without_the_token_or_from_other_hosts():
    fake = FakeAuth()
    base, token, thread, result = _start_login(fake)
    try:
        assert requests.get(f"{base}/", timeout=5).status_code == 404
        assert requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                             timeout=5).status_code == 403
        rebound = requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                                headers={"X-Deimos-Token": token, "Host": "evil.example:80"}, timeout=5)
        assert rebound.status_code == 403 and fake.email is None
    finally:
        requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                      headers={"X-Deimos-Token": token}, timeout=5)
        thread.join(5)


# ── Database requests carry the user's token ─────────────────────────────────

def test_supabase_client_sends_the_user_token_not_the_anon_key(monkeypatch):
    import memory.supabase_client as sc
    monkeypatch.setattr(sc, "SUPABASE_URL", "https://proj.supabase.co")
    monkeypatch.setattr(sc, "SUPABASE_KEY", "anon-key")
    auth = SimpleNamespace(get_access_token=lambda: "user-jwt")
    client = sc._AuthedClient(auth)

    rest = client.postgrest
    assert rest.session.headers["Authorization"] == "Bearer user-jwt"
    assert rest.session.headers["apikey"] == "anon-key"

    auth.get_access_token = lambda: "user-jwt-2"  # after a refresh, a new client is built
    assert client.postgrest.session.headers["Authorization"] == "Bearer user-jwt-2"
