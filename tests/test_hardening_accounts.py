"""Regression tests for accounts, memory and the local web servers."""

import socket
import threading
import time

import requests

from test_accounts import FakeAuth, _start_login


# ── Browser sign-in server ───────────────────────────────────────────────────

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
    ok = requests.post(f"{base}/api/login", json={"email": "a@b.co", "password": "right-password"},
                       headers={"X-Deimos-Token": token}, timeout=5)
    thread.join(5)
    assert ok.status_code == 200 and result["ok"] is True
