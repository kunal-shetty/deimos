"""
Thin wrapper around the Supabase Python client.
All memory modules use this single client instance.

Requests carry the signed-in user's access token, so Row Level Security
limits them to that user's rows. The token is refreshed shortly before it
expires; the wrapper rebuilds the underlying client when that happens, so
modules can keep a reference to it for a whole session.
"""

import threading

from supabase import Client, ClientOptions, create_client

from config import SUPABASE_KEY, SUPABASE_URL
from memory.schema import REQUIRED_TABLES, get_schema_query


class _AuthedClient:
    """Delegates to a supabase Client built for the current access token."""

    def __init__(self, auth):
        self._auth = auth
        self._token = None
        self._client: Client | None = None
        self._lock = threading.Lock()

    def _current(self) -> Client:
        token = self._auth.get_access_token() if self._auth else None
        with self._lock:
            if self._client is None or token != self._token:
                client = create_client(SUPABASE_URL, SUPABASE_KEY, options=ClientOptions(
                    auto_refresh_token=False, persist_session=False))
                if token:
                    # The constructor puts the anon key in Authorization; replace it with the
                    # user's token before the (lazily built) PostgREST client reads the headers.
                    client.options.headers["Authorization"] = f"Bearer {token}"
                    client._postgrest = None
                self._client = client
                self._token = token
            return self._client

    def __getattr__(self, name):
        return getattr(self._current(), name)


_client: _AuthedClient | None = None


def get_client():
    global _client
    if _client is None:
        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("Supabase isn't configured (SUPABASE_URL / SUPABASE_KEY).")
        from auth.manager import get_auth
        _client = _AuthedClient(get_auth())
    return _client


def validate_schema() -> list[str]:
    """
    Checks if the required Supabase tables and columns exist.
    Returns a list of missing elements. An empty list means schema is valid.
    """
    client = get_client()
    try:
        # Use a RPC or a simple query to get schema.
        # Since we can't easily run arbitrary SQL via the JS-like SDK without an RPC,
        # we'll attempt to read one row from each required table.
        missing = []
        for table in REQUIRED_TABLES:
            try:
                client.table(table).select("*").limit(1).execute()
            except Exception as e:
                missing.append(f"Table '{table}' is missing or inaccessible. Error: {e}")
        return missing
    except Exception as e:
        return [f"Schema validation failed: {e}"]
