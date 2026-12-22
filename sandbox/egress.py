"""
Egress proxy: deny-by-default network access for sandboxed commands.

A small HTTP proxy that forwards only to hosts on the policy's allowlist.
HTTPS goes through CONNECT (the proxy sees the host name, never the
traffic); plain HTTP requests in absolute form are forwarded too. Anything
else gets 403 and is logged, so a blocked install or an exfiltration
attempt shows up in /sandbox.

On its own, a proxy only works for programs that honour HTTP(S)_PROXY. The
Docker backend makes it the *only* route out: the sandbox container sits on
an internal network with no gateway, and the proxy runs as a sidecar joined
to both networks. This file runs standalone for that sidecar:

    python egress.py --port 3128 --allow pypi.org --allow '*.github.com'
"""

from __future__ import annotations

import argparse
import fnmatch
import select
import socket
import socketserver
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

BUFFER = 65536
CONNECT_TIMEOUT = 10
IDLE_TIMEOUT = 120


@dataclass
class EgressEvent:
    time: float
    host: str
    port: int
    allowed: bool
    method: str


def host_allowed(host: str, allow: tuple[str, ...]) -> bool:
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return False
    for pattern in allow:
        pattern = pattern.strip().lower()
        if pattern == "*" or fnmatch.fnmatchcase(host, pattern):
            return True
        if pattern.startswith("*.") and host == pattern[2:]:
            return True
    return False


class _Handler(socketserver.StreamRequestHandler):
    server: "_Server"
    rbufsize = 0  # bytes after the headers must stay in the socket for _pipe to forward

    def handle(self):
        try:
            line = self.rfile.readline(BUFFER).decode("latin-1").strip()
        except OSError:
            return
        if not line:
            return
        parts = line.split()
        if len(parts) != 3:
            return self._reply(400, "Bad Request")
        method, target, version = parts
        headers = []
        while True:
            h = self.rfile.readline(BUFFER)
            if not h or h in (b"\r\n", b"\n"):
                break
            headers.append(h)

        if method.upper() == "CONNECT":
            host, _, port = target.rpartition(":")
            if not port.isdigit():
                return self._reply(400, "Bad Request")
            host, port = host.strip("[]"), int(port)
            if not self.server.check(host, port, "CONNECT"):
                return self._reply(403, f"Blocked by Deimos egress policy: {host}")
            upstream = self._open(host, port)
            if upstream is None:
                return self._reply(502, "Bad Gateway")
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            self._pipe(upstream)
            return

        try:
            url = urlsplit(target)
            port = url.port or (443 if url.scheme == "https" else 80)
        except ValueError:
            return self._reply(400, "Bad Request")
        if not url.hostname:
            return self._reply(400, "Proxy requests must use an absolute URL")
        if not self.server.check(url.hostname, port, method.upper()):
            return self._reply(403, f"Blocked by Deimos egress policy: {url.hostname}")
        upstream = self._open(url.hostname, port)
        if upstream is None:
            return self._reply(502, "Bad Gateway")
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        # Host is rewritten to the checked name: otherwise a request to an allowed host on a
        # shared CDN could name a blocked site in its Host header.
        kept = [h for h in headers if not h.lower().startswith((b"proxy-", b"connection:", b"host:", b"host "))]
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        host += f":{url.port}" if url.port else ""
        upstream.sendall(f"{method} {path} {version}\r\nHost: {host}\r\n".encode("latin-1") + b"".join(kept)
                         + b"Connection: close\r\n\r\n")
        self._pipe(upstream)

    def _open(self, host: str, port: int):
        try:
            return socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
        except (OSError, ValueError):  # ValueError: a name that can't be encoded for DNS
            return None

    def _pipe(self, upstream: socket.socket):
        client = self.connection
        sockets = [client, upstream]
        try:
            while True:
                ready, _, errored = select.select(sockets, [], sockets, IDLE_TIMEOUT)
                if errored or not ready:
                    break
                for s in ready:
                    data = s.recv(BUFFER)
                    if not data:
                        return
                    (upstream if s is client else client).sendall(data)
        except OSError:
            pass
        finally:
            upstream.close()

    def _reply(self, code: int, text: str):
        body = (text + "\n").encode()
        try:
            # The reason line keeps the host: for CONNECT it is all that clients show
            self.wfile.write(f"HTTP/1.1 {code} {text}\r\nContent-Type: text/plain\r\n"
                             f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        except OSError:
            pass


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, allow: tuple[str, ...], log_blocked: bool = False):
        super().__init__(addr, _Handler)
        self.allow = allow
        self.log_blocked = log_blocked
        self.events: list[EgressEvent] = []
        self._lock = threading.Lock()

    def check(self, host: str, port: int, method: str) -> bool:
        ok = host_allowed(host, self.allow)
        with self._lock:
            self.events.append(EgressEvent(time.time(), host, port, ok, method))
            del self.events[:-500]
        if self.log_blocked and not ok:
            print(f"blocked {method} {host}:{port}", flush=True)  # the Docker backend reads this
        return ok


class EgressProxy:
    """Runs the proxy on a background thread. Use as a context manager or start()/stop()."""

    def __init__(self, allow: tuple[str, ...] | list[str], host: str = "127.0.0.1", port: int = 0):
        self._server = _Server((host, port), tuple(allow))
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        return self._server.server_address[:2]

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    @property
    def events(self) -> list[EgressEvent]:
        with self._server._lock:
            return list(self._server.events)

    def blocked(self) -> list[EgressEvent]:
        return [e for e in self.events if not e.allowed]

    def start(self) -> "EgressProxy":
        if self._thread is None:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True,
                                            name="deimos-egress")
            self._thread.start()
        return self

    def stop(self):
        if self._thread is not None:
            self._server.shutdown()
            self._thread = None
        self._server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


def proxy_env(url: str) -> dict[str, str]:
    """Environment variables that point common tools (pip, npm, curl, git) at the proxy."""
    env = {}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        env[name] = url
    env["NO_PROXY"] = env["no_proxy"] = ""
    env["npm_config_proxy"] = env["npm_config_https_proxy"] = url
    return env


def main(argv=None):
    parser = argparse.ArgumentParser(description="Deimos egress allowlist proxy")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=3128)
    parser.add_argument("--allow", action="append", default=[])
    args = parser.parse_args(argv)
    server = _Server((args.host, args.port), tuple(args.allow), log_blocked=True)
    print(f"egress proxy on {args.host}:{args.port}, allowing {len(args.allow)} host pattern(s)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
