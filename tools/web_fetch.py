import ipaddress
import socket
import time
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from requests.utils import get_encoding_from_headers, select_proxy
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from tools.base import BaseTool

MAX_BYTES = 5_000_000
MAX_SECONDS = 60
NAT64 = ipaddress.ip_network("64:ff9b::/96")


class BlockedAddress(Exception):
    """The URL leads to this machine or a private network."""


def is_public(ip: str) -> bool:
    """False for loopback, private, link-local (cloud metadata), and other non-internet addresses."""
    addr = ipaddress.ip_address(ip.split("%")[0])
    if addr.version == 6:  # look at the IPv4 address inside, if there is one
        if addr.ipv4_mapped or addr.sixtofour:
            addr = addr.ipv4_mapped or addr.sixtofour
        elif addr in NAT64:
            addr = ipaddress.ip_address(int(addr) & 0xFFFFFFFF)
    return addr.is_global and not addr.is_multicast


def _require_public(host: str, ip: str):
    if not is_public(ip):
        raise BlockedAddress(f"{host} is a private or local address ({ip})")


class _PublicOnly:
    """Checks the address actually connected to, so neither redirects nor DNS tricks get around it."""

    def _new_conn(self):
        sock = super()._new_conn()
        try:
            _require_public(self.host, sock.getpeername()[0])
        except BaseException:
            sock.close()
            raise
        return sock


class _HTTP(_PublicOnly, HTTPConnection):
    pass


class _HTTPS(_PublicOnly, HTTPSConnection):
    pass


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _HTTP


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HTTPS


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}

    def send(self, request, *args, **kwargs):
        if select_proxy(request.url, kwargs.get("proxies")):
            # The connection goes to the proxy, so check what the name resolves to here
            host = urlsplit(request.url).hostname
            try:
                found = socket.getaddrinfo(host, None)
            except OSError:
                found = []  # only the proxy can resolve it
            for info in found:
                _require_public(host, info[4][0])
        return super().send(request, *args, **kwargs)


class FetchUrlTool(BaseTool):
    kind = "read"
    """
    Fetches content from a URL and converts it to clean markdown-like text.
    Useful for reading documentation, GitHub issues, and web pages.
    """

    @property
    def name(self) -> str:
        return "fetch_url"

    @property
    def description(self) -> str:
        return "Fetches the content of a public URL and returns a clean text summary of the page."

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The URL to fetch."}
            },
            "required": ["url"]
        }

    def run(self, url: str) -> str:
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            }
            with requests.Session() as session:
                session.mount("http://", _PublicAdapter())
                session.mount("https://", _PublicAdapter())
                with session.get(url, headers=headers, timeout=15, stream=True) as response:
                    response.raise_for_status()
                    body = self._read(response)
            ctype = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            charset = get_encoding_from_headers(response.headers) if "charset" in response.headers.get("Content-Type", "").lower() else None

            if ctype and "html" not in ctype:
                if b"\0" in body[:8192] or ctype.split("/")[0] in ("image", "audio", "video", "font") \
                        or ctype in ("application/pdf", "application/zip", "application/octet-stream"):
                    return f"Error: {url} is not text ({ctype})."
                return f"Content from {url}:\n\n{self._decode(body, charset)[:10000]}"

            soup = BeautifulSoup(body, "html.parser", from_encoding=charset)

            # Remove noise
            for element in soup(["script", "style", "nav", "footer", "header", "aside"]):
                element.decompose()

            # Try to find main content
            main_content = soup.find("main") or soup.find("article") or soup.find("body") or soup

            # Extract text and clean up whitespace
            text = main_content.get_text(separator="\n")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            clean_text = "\n".join(lines)

            return f"Content from {url}:\n\n{clean_text[:10000]}" # Cap output size
        except BlockedAddress as e:
            return (f"Error fetching URL: {e}. This tool only reads public pages; "
                    "for a local dev server use browser_check or run_command with curl.")
        except requests.exceptions.RequestException as e:
            return f"Error fetching URL: {e}"
        except Exception as e:
            return f"Error: Unexpected error while fetching URL: {e}"

    @staticmethod
    def _read(response) -> bytes:
        """At most MAX_BYTES of the body, and give up on servers that trickle it out."""
        body, deadline = b"", time.monotonic() + MAX_SECONDS
        for chunk in response.iter_content(65536):
            body += chunk
            if len(body) >= MAX_BYTES or time.monotonic() > deadline:
                break
        return body[:MAX_BYTES]

    @staticmethod
    def _decode(body: bytes, charset: str | None) -> str:
        try:
            return body.decode(charset or "utf-8", errors="replace")
        except LookupError:  # a charset Python doesn't know
            return body.decode("utf-8", errors="replace")
