"""
Deimos accounts: email/password sign-up and sign-in with Supabase Auth.

The signed-in session (access + refresh token) is kept in
~/.deimos/session.json, readable only by the current user on macOS/Linux,
and refreshed automatically shortly before the access token expires. The
account's id (auth.uid()) is the user id every memory row belongs to; Row
Level Security in the database limits each account to its own rows.
"""

from __future__ import annotations

import json
import os
import threading
import time

import requests

from config import SESSION_FILE, SUPABASE_KEY, SUPABASE_URL

REFRESH_MARGIN = 120  # seconds before expiry to refresh
TIMEOUT = 20


class AuthError(Exception):
    pass


class AuthManager:
    """The signed-in account, persisted across runs."""

    def __init__(self, session_file=SESSION_FILE, url: str | None = None, anon_key: str | None = None):
        self.session_file = session_file
        self.url = (url or SUPABASE_URL or "").rstrip("/")
        self.anon_key = anon_key or SUPABASE_KEY
        self._lock = threading.Lock()
        self.current_session: dict | None = self._load()

    # ── State ────────────────────────────────────────────────────────────────

    @property
    def configured(self) -> bool:
        return bool(self.url and self.anon_key)

    def is_authenticated(self) -> bool:
        return bool(self.current_session and self.current_session.get("refresh_token"))

    def get_user_id(self) -> str | None:
        return (self.current_session or {}).get("user_id")

    def get_email(self) -> str | None:
        return (self.current_session or {}).get("email")

    def get_access_token(self) -> str | None:
        """A valid access token, refreshed if it's about to expire. None when signed out."""
        with self._lock:
            session = self.current_session
            if not session:
                return None
            if session.get("expires_at", 0) - time.time() < REFRESH_MARGIN:
                try:
                    self._store(self._token("refresh_token", {"refresh_token": session["refresh_token"]}))
                except AuthError:
                    return session.get("access_token")  # let the request fail visibly; don't sign out
            return self.current_session.get("access_token")

    # ── Account actions ──────────────────────────────────────────────────────

    def sign_up(self, email: str, password: str) -> str:
        """Create an account. Returns "signed_in", or "confirm_email" when the email must be confirmed first."""
        data = self._post("/auth/v1/signup", {"email": email, "password": password})
        if data.get("access_token"):
            self._store(data)
            return "signed_in"
        user = data.get("user") or data
        if user.get("identities") == []:
            raise AuthError("An account with this email already exists. Sign in instead.")
        return "confirm_email"

    def sign_in(self, email: str, password: str):
        self._store(self._token("password", {"email": email, "password": password}))

    def sign_out(self):
        session = self.current_session
        if session and session.get("access_token") and self.configured:
            try:  # revoke the refresh token server-side; sign out locally regardless
                requests.post(f"{self.url}/auth/v1/logout", timeout=TIMEOUT, headers={
                    "apikey": self.anon_key, "Authorization": f"Bearer {session['access_token']}"})
            except requests.RequestException:
                pass
        self.current_session = None
        try:
            self.session_file.unlink()
        except FileNotFoundError:
            pass

    # ── Supabase Auth REST ───────────────────────────────────────────────────

    def _token(self, grant: str, body: dict) -> dict:
        return self._post(f"/auth/v1/token?grant_type={grant}", body)

    def _post(self, path: str, body: dict) -> dict:
        if not self.configured:
            raise AuthError("Deimos accounts aren't available: no Supabase project is configured.")
        try:
            r = requests.post(f"{self.url}{path}", json=body, timeout=TIMEOUT,
                              headers={"apikey": self.anon_key, "Content-Type": "application/json"})
        except requests.RequestException as e:
            raise AuthError(f"Couldn't reach the account service: {e}") from e
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            raise AuthError(_error_message(data, r.status_code))
        return data

    def _store(self, data: dict):
        user = data.get("user") or {}
        expires_at = data.get("expires_at") or (time.time() + int(data.get("expires_in") or 3600))
        self.current_session = {
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "expires_at": int(expires_at),
            "user_id": user.get("id") or (self.current_session or {}).get("user_id"),
            "email": user.get("email") or (self.current_session or {}).get("email"),
        }
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        self.session_file.write_text(json.dumps(self.current_session, indent=2), encoding="utf-8")
        if os.name != "nt":
            os.chmod(self.session_file, 0o600)

    def _load(self) -> dict | None:
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("refresh_token") else None


def _error_message(data: dict, status: int) -> str:
    code = data.get("error_code") or data.get("error") or ""
    message = data.get("msg") or data.get("error_description") or data.get("message") or ""
    friendly = {
        "invalid_credentials": "Wrong email or password.",
        "invalid_grant": "Wrong email or password.",
        "email_not_confirmed": "Confirm your email first: open the link we sent you, then sign in.",
        "user_already_exists": "An account with this email already exists. Sign in instead.",
        "weak_password": message or "That password is too weak.",
        "over_email_send_rate_limit": "Too many emails sent recently. Wait a minute and try again.",
        "signup_disabled": "Sign-ups are currently closed.",
    }
    if code in friendly:
        return friendly[code]
    if "Email not confirmed" in message:
        return friendly["email_not_confirmed"]
    return message or f"Request failed ({status})."


_shared: AuthManager | None = None


def get_auth() -> AuthManager:
    global _shared
    if _shared is None:
        _shared = AuthManager()
    return _shared
