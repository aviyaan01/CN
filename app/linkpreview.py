"""SSRF-safe OpenGraph / meta-tag link preview fetcher for NetChat (Step 5)."""

from __future__ import annotations

import html
from html.parser import HTMLParser
import ipaddress
import re
import socket
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

MAX_PREVIEW_BYTES = 512 * 1024  # 512 KB cap
PREVIEW_TIMEOUT_SEC = 4.0
MAX_REDIRECTS = 3
MEMORY_CACHE_TTL_SEC = 3600
_MEMORY_CACHE_MAX = 256

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain", "metadata.google.internal"})
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

_cache_lock = threading.Lock()
_mem_cache: dict[str, tuple[float, dict[str, Any]]] = {}


class UnsafeUrlError(ValueError):
    """Raised when a URL fails scheme, hostname, or SSRF IP safety checks."""


def _clean_text(value: str | None, max_len: int) -> str:
    if not value:
        return ""
    unescaped = html.unescape(str(value))
    cleaned = _CTRL_RE.sub(" ", unescaped)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def validate_public_url(raw_url: str) -> str:
    """Validate URL scheme, credentials, hostname, and resolved IPs against SSRF."""
    url = str(raw_url or "").strip()
    if not url or len(url) > 2048:
        raise UnsafeUrlError("Invalid URL.")
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise UnsafeUrlError("Only http and https URLs are allowed.")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URLs with embedded credentials are not allowed.")
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise UnsafeUrlError("URL hostname is required.")
    if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost") or host.endswith(".local"):
        raise UnsafeUrlError("Access to local or internal hosts is blocked.")

    # Direct IP literal check (blocks 127.0.0.1, 169.254.169.254, 10.x, ::1, etc. even offline)
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip):
            raise UnsafeUrlError("Private, loopback, or reserved IP addresses are blocked.")
        return url

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeUrlError("Could not resolve URL hostname.") from exc
    if not infos:
        raise UnsafeUrlError("Could not resolve URL hostname.")

    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise UnsafeUrlError("Invalid resolved IP address.") from exc
        if _is_forbidden_ip(ip_obj):
            raise UnsafeUrlError("Hostname resolves to a private or reserved IP address.")

    return url


class _OpenGraphParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_title = ""
        self.og_description = ""
        self.og_image = ""
        self.meta_description = ""
        self.title_parts: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = True
            return
        if t != "meta":
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs if k}
        prop = (attr_map.get("property") or "").strip().lower()
        name = (attr_map.get("name") or "").strip().lower()
        content = attr_map.get("content") or ""
        if not content:
            return
        if prop == "og:title" and not self.og_title:
            self.og_title = content
        elif prop == "og:description" and not self.og_description:
            self.og_description = content
        elif prop == "og:image" and not self.og_image:
            self.og_image = content
        elif name == "description" and not self.meta_description:
            self.meta_description = content
        elif name == "twitter:title" and not self.og_title:
            self.og_title = content
        elif name == "twitter:description" and not self.og_description:
            self.og_description = content
        elif name == "twitter:image" and not self.og_image:
            self.og_image = content

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title and len(self.title_parts) < 8:
            self.title_parts.append(data)


def parse_opengraph_html(html_text: str, page_url: str) -> dict[str, Any]:
    """Extract sanitized OpenGraph/meta preview metadata from an HTML document."""
    parser = _OpenGraphParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    parsed_url = urlsplit(page_url)
    domain = (parsed_url.hostname or "").lower()
    raw_title = parser.og_title or "".join(parser.title_parts) or domain
    raw_desc = parser.og_description or parser.meta_description or ""
    image_url: str | None = None
    if parser.og_image:
        candidate = urljoin(page_url, parser.og_image.strip())
        c_parsed = urlsplit(candidate)
        if c_parsed.scheme.lower() in {"http", "https"} and c_parsed.hostname:
            image_url = candidate[:2048]
    return {
        "url": page_url,
        "title": _clean_text(raw_title, 160),
        "description": _clean_text(raw_desc, 300),
        "image_url": image_url,
        "domain": domain,
    }


def fetch_link_preview(raw_url: str, *, use_cache: bool = True) -> dict[str, Any]:
    """Validate URL against SSRF, fetch capped HTML safely, and return OpenGraph preview."""
    current_url = validate_public_url(raw_url)
    now = time.time()
    if use_cache:
        with _cache_lock:
            cached = _mem_cache.get(current_url)
            if cached and now - cached[0] < MEMORY_CACHE_TTL_SEC:
                return dict(cached[1])

    headers = {
        "User-Agent": "NetChatLinkPreview/1.0 (+https://netchat.local)",
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
    }
    raw_bytes = bytearray()
    final_url = current_url
    with httpx.Client(timeout=PREVIEW_TIMEOUT_SEC, follow_redirects=False, headers=headers) as client:
        for _ in range(MAX_REDIRECTS + 1):
            validate_public_url(final_url)
            with client.stream("GET", final_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("location")
                    if not loc:
                        raise UnsafeUrlError("Redirect missing Location header.")
                    final_url = validate_public_url(urljoin(final_url, loc))
                    continue
                if resp.status_code >= 400:
                    raise RuntimeError(f"Preview fetch returned HTTP {resp.status_code}.")
                ctype = (resp.headers.get("content-type") or "").lower()
                if ctype and ("text/html" not in ctype and "application/xhtml+xml" not in ctype):
                    parsed = urlsplit(final_url)
                    domain = (parsed.hostname or "").lower()
                    preview = {
                        "url": final_url,
                        "title": domain or final_url,
                        "description": "",
                        "image_url": None,
                        "domain": domain,
                    }
                    return preview
                for chunk in resp.iter_bytes():
                    remaining = MAX_PREVIEW_BYTES - len(raw_bytes)
                    if remaining <= 0:
                        break
                    raw_bytes.extend(chunk[:remaining])
                    if len(raw_bytes) >= MAX_PREVIEW_BYTES:
                        break
                break
        else:
            raise UnsafeUrlError("Too many redirects.")

    html_text = bytes(raw_bytes).decode("utf-8", errors="replace")
    preview = parse_opengraph_html(html_text, final_url)
    if use_cache:
        with _cache_lock:
            if len(_mem_cache) >= _MEMORY_CACHE_MAX:
                oldest_key = min(_mem_cache, key=lambda k: _mem_cache[k][0])
                _mem_cache.pop(oldest_key, None)
            _mem_cache[raw_url.strip()] = (now, dict(preview))
            _mem_cache[final_url] = (now, dict(preview))
    return preview
