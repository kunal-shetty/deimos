"""
Deimos accounts: email/password sign-up and sign-in with Supabase Auth.

The signed-in session (access + refresh token) is kept in
~/.deimos/session.json, readable only by the current user (on Windows through
the permissions of the user's home folder), and refreshed automatically
shortly before the access token expires. Several Deimos processes share the
file; refresh tokens work only once, so a token another process has already
refreshed is picked up from it instead of being refreshed again. The
account's id (auth.uid()) is the user id every memory row belongs to; Row
Level Security in the database limits each account to its own rows.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time

import requests

from config import SESSION_FILE, SUPABASE_KEY, SUPABASE_URL

REFRESH_MARGIN = 120  # seconds before expiry to refresh
TIMEOUT = 20
RETRY_AFTER = 30  # seconds before trying again when a refresh couldn't reach the service

# Replies to a refresh that mean the session is over, rather than a passing problem
_SESSION_OVER = {"invalid_grant", "refresh_token_not_found", "refresh_token_already_used",
                 "session_not_found", "session_expired", "user_not_found", "user_banned"}


class AuthError(Exception):
    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def write_private(path, text: str):
    """Replace a file in one step; only the current user can read it (POSIX mode 0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(text)
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:  # Windows: another process has the file open right now
                if attempt == 9:
                    raise
                time.sleep(0.02)
    finally:
        tmp.unlink(missing_ok=True)


class AuthManager:
    """The signed-in account, persisted across runs."""

    def __init__(self, session_file=SESSION_FILE, url: str | None = None, anon_key: str | None = None):
        self.session_file = session_file
        self.url = (url or SUPABASE_URL or "").rstrip("/")
        self.anon_key = anon_key or SUPABASE_KEY
        self._lock = threading.RLock()
        self._retry_at = 0.0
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
            tried = None
            while self.current_session:
                if not self._fresh():
                    self._adopt_newer()
                session = self.current_session
                if self._fresh() or time.time() < self._retry_at:
                    return session["access_token"]
                if session["refresh_token"] == tried:
                    self._end_session()
                    break
                tried = session["refresh_token"]
                try:
                    self._refresh(tried)
                except AuthError as e:
                    if e.code in _SESSION_OVER:
                        continue  # unless another process has just saved a newer token, sign out
                    self._retry_at = time.time() + RETRY_AFTER
                    return session["access_token"]  # let the request fail visibly; don't sign out
            return None

    def _fresh(self) -> bool:
        return self.current_session["expires_at"] - time.time() >= REFRESH_MARGIN

    def reload(self):
        """Pick up a login or logout made by another Deimos process."""
        with self._lock:
            saved, current = self._load(), self.current_session
            if not saved or not current or saved["user_id"] != current["user_id"]:
                self.current_session = saved
            else:
                self._adopt_newer()

    def _adopt_newer(self):
        """Use the saved session if another process has refreshed it since."""
        saved, current = self._load(), self.current_session
        if (saved and saved["user_id"] == current["user_id"] and saved["expires_at"] > current["expires_at"]
                and saved["refresh_token"] != current["refresh_token"]):
            self.current_session = saved

    def _refresh(self, refresh_token: str):
        self.current_session = self._session(self._token("refresh_token", {"refresh_token": refresh_token}),
                                             self.current_session)
        saved = self._load()
        if saved and saved["user_id"] == self.current_session["user_id"]:  # not after a logout elsewhere
            try:
                self._save()
            except OSError:
                pass  # still signed in for this run

    def _end_session(self):
        saved = self._load()
        if saved and saved["user_id"] == self.current_session["user_id"]:
            try:
                self.session_file.unlink(missing_ok=True)
            except OSError:
                pass
        self.current_session = None

    # ── Account actions ──────────────────────────────────────────────────────

    def sign_up(self, email: str, password: str) -> str:
        """Create an account. Returns "signed_in", or "confirm_email" when the email must be confirmed first."""
        data = self._post("/auth/v1/signup", {"email": email, "password": password})
        if data.get("access_token"):
            self._sign_in_with(data)
            return "signed_in"
        user = data.get("user") or data
        if user.get("identities") == []:
            raise AuthError("An account with this email already exists. Sign in instead.")
        return "confirm_email"

    def sign_in(self, email: str, password: str):
        self._sign_in_with(self._token("password", {"email": email, "password": password}))

    def sign_out(self):
        with self._lock:
            token = self.get_access_token()
            if token and self.configured:
                try:  # revoke the refresh token server-side; sign out locally regardless
                    requests.post(f"{self.url}/auth/v1/logout", timeout=TIMEOUT, headers={
                        "apikey": self.anon_key, "Authorization": f"Bearer {token}"})
                except requests.RequestException:
                    pass
            self.current_session = None
            self.session_file.unlink(missing_ok=True)

    def _sign_in_with(self, data: dict):
        with self._lock:
            previous = self.current_session
            self.current_session = self._session(data)
            self._retry_at = 0.0
            try:
                self._save()
            except OSError as e:
                self.current_session = previous
                raise AuthError(f"Couldn't save your session: {e}") from e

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
        if not isinstance(data, dict):
            data = {}
        if r.status_code >= 400:
            raise AuthError(_error_message(data, r.status_code),
                            code=str(data.get("error_code") or data.get("error") or ""))
        return data

    @staticmethod
    def _session(data: dict, previous: dict | None = None) -> dict:
        user, previous = data.get("user") or {}, previous or {}
        # Prefer the lifetime to the server's timestamp: the clock here may be wrong
        expires_at = (time.time() + int(data["expires_in"]) if data.get("expires_in")
                      else data.get("expires_at") or time.time() + 3600)
        session = {
            "access_token": data.get("access_token"),
            "refresh_token": data.get("refresh_token"),
            "expires_at": int(expires_at),
            "user_id": user.get("id") or previous.get("user_id"),
            "email": user.get("email") or previous.get("email"),
        }
        if not _valid(session):
            raise AuthError("The account service sent an unexpected reply. Try again later.")
        return session

    def _save(self):
        write_private(self.session_file, json.dumps(self.current_session, indent=2))

    def _load(self) -> dict | None:
        try:
            data = json.loads(self.session_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if _valid(data) else None


def _valid(session) -> bool:
    return (isinstance(session, dict) and isinstance(session.get("expires_at"), (int, float))
            and all(isinstance(session.get(k), str) and session[k]
                    for k in ("access_token", "refresh_token", "user_id")))


def _error_message(data: dict, status: int) -> str:
    code = str(data.get("error_code") or data.get("error") or "")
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
_shared_lock = threading.Lock()


def get_auth() -> AuthManager:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = AuthManager()
        return _shared
