"""Stateless text browser for public film, subtitle and artwork sources."""
import http.client
import ipaddress
import socket
import ssl
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


DOMAINS = frozenset({
    "apibay.org", "thepiratebay.org", "1337x.to", "impawards.com", "www.impawards.com",
    "www.imdb.com", "www.opensubtitles.org", "www.opensubtitles.com",
})
MAX_BYTES = 512 * 1024
PAGE = 16000


def destination(url):
    if not isinstance(url, str) or not url.isascii() or len(url) > 4096:
        raise ValueError("Expected an ASCII HTTPS source URL of at most 4096 characters")
    if "\\" in url or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ValueError("Invalid character in source URL")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in DOMAINS or parsed.username is not None
            or parsed.password is not None or parsed.port not in (443, None)):
        raise ValueError("This HTTPS source is outside the configured browser origins")
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    return parsed.hostname, target


def public_addresses(host):
    # Use IPv4 numeric destinations directly. No second DNS lookup, proxy environment,
    # IPv6 transition tunnel or automatic redirect can change the checked peer.
    records = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(row[4][0] for row in records))
    for address in addresses:
        ip = ipaddress.IPv4Address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("Source resolved to a non-public address")
    if not addresses:
        raise ValueError("Source has no public IPv4 address")
    return addresses


class PublicHTTPS(http.client.HTTPSConnection):
    def connect(self):
        for address in public_addresses(self.host):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect((address, 443))
            except OSError:
                sock.close()
                continue
            try:
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
            return
        raise OSError("Could not reach source")


class PageText(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.hidden = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template"}:
            self.hidden += 1
        if tag == "a" and not self.hidden:
            href = dict(attrs).get("href")
            if href:
                absolute = urljoin(self.base, href)
                if absolute.startswith(("https://", "magnet:?")):
                    self.parts.append("[" + absolute[:4096] + "]")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "template"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and (value := " ".join(data.split())):
            self.parts.append(value)


def read_page(url, offset=0):
    if type(offset) is not int or not 0 <= offset <= 2 * MAX_BYTES:
        raise ValueError("Invalid text offset")
    for _ in range(5):
        host, path = destination(url)
        conn = PublicHTTPS(host, timeout=8, context=ssl.create_default_context())
        try:
            conn.request("GET", path, headers={"Accept-Encoding": "identity", "User-Agent": "Quentin/1.0"})
            response = conn.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                redirect = response.getheader("Location")
                if not redirect:
                    raise ValueError("Missing redirect destination")
                url = urljoin(url, redirect)
                continue
            if response.status != 200:
                raise ValueError(f"Source returned HTTP {response.status}")
            mime = response.headers.get_content_type()
            if mime not in {"application/json", "text/html", "text/plain", "application/xhtml+xml"}:
                raise ValueError("The browser accepts only HTML, JSON and plain text")
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Unsupported source content encoding")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("Source exceeds the browser size limit")
            content = raw.decode("utf-8", errors="replace")
            if mime in {"text/html", "application/xhtml+xml"}:
                page = PageText(url)
                page.feed(content)
                page.close()
                content = "\n".join(page.parts)
            end = offset + PAGE
            return {"url": url, "text": content[offset:end], "next_offset": end if end < len(content) else None}
        finally:
            conn.close()
    raise ValueError("Too many redirects")
