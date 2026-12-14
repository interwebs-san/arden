"""Read-only web fetch (v2.5) — Arden looks something up herself.

The first gap skill (gap inventory 2026-11-20): Arden had no web
fetch, so every outside question had to be relayed by O.G. This
tool fetches one public page and returns readable text. It is
read-only by construction:

- GET only. No cookies, no auth headers, no credentials of any
  kind attached — never the Groq key, Gmail token, n8n key, or
  anything from ``.env`` or ``~/.arden_runtime/``. A URL carrying
  userinfo (``user:pass@host``) is refused outright.
- SSRF guard (the safety core): http/https only; localhost,
  private, loopback, link-local, unique-local, CGNAT, and
  multicast destinations are refused — including a DNS name that
  *resolves* to one of those. Arden's own server (127.0.0.1:8765)
  and Ollama (127.0.0.1:11434) cannot be reached through this
  tool. A hostname that cannot be resolved is refused too: an
  unverifiable destination is not fetched.
- Max 3 redirects; every redirect target is re-checked by the
  guard before it is followed. A redirect to a blocked
  destination is refused, not followed.
- 30 s timeout; max 200 KB body (truncated past that, said so in
  the result). Only text content types are returned
  (``text/html``, ``text/plain``, ``application/json``,
  ``text/markdown``, plus ``+json``/``+xml`` text variants —
  except image/audio/video ``+xml`` types, e.g. ``image/svg+xml``,
  which are refused like any other image). Anything else (images,
  PDFs, binaries, archives) is refused with a clear message — she
  is not downloading files with this tool.
- HTML is stripped to readable text (script/style/noscript and
  comments removed, tags stripped, whitespace collapsed); no JS
  runs, no form is ever submitted. Response headers are never
  returned (they could carry ``set-cookie`` values).

Stdlib urllib only — no new dependency. The transport is
injectable for tests, the same pattern as the n8n client:
``(url, headers) -> (status, headers_dict, body_bytes)``.
"""

from __future__ import annotations

import html as html_lib
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_SECONDS = 30
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 200 * 1024

ALLOWED_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "text/plain",
        "application/json",
        "text/markdown",
    }
)

# Destinations a public fetch must never reach. The spec's list
# (localhost, 127/8, 10/8, 172.16/12, 192.168/16, ::1,
# 169.254/16, .local/.internal) plus the non-routable ranges a
# public web server never legitimately lives on: 0.0.0.0/8
# (unspecified), ::/128, fe80::/10 (link-local v6), fc00::/7
# (unique-local v6), 100.64/10 (CGNAT), and both multicast ranges.
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)

_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost")
_USER_AGENT = "Arden/2.5 (read-only web fetch)"
_ACCEPT = "text/html, text/plain, application/json, text/markdown"

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class WebFetchRefused(Exception):
    """The fetch was refused by the guard (or the fetch failed)."""


def _ip_is_blocked(addr: ipaddress._BaseAddress) -> bool:
    """True when an IP is in any blocked network. IPv4-mapped
    IPv6 addresses (``::ffff:127.0.0.1``) are unwrapped first, so a
    mapped loopback cannot slip past the check."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _BLOCKED_NETWORKS)


def _host_is_blocked(host: str) -> str | None:
    """Refusal reason for a hostname, or None when the name itself
    is fine (the resolved IPs are checked separately)."""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return "no hostname in the URL"
    if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
        return (
            f"host {host!r} is local-only — web.fetch never reaches "
            "the local network"
        )
    return None


def _resolve_blocked(host: str) -> str | None:
    """Resolve ``host`` and refuse when every/any resolved IP is
    blocked, or when the name does not resolve at all. A DNS name
    pointing at a private IP is still refused."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, ValueError):
        return (
            f"could not resolve hostname {host!r} — an unverifiable "
            "destination is not fetched"
        )
    if not infos:
        return (
            f"could not resolve hostname {host!r} — an unverifiable "
            "destination is not fetched"
        )
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            addr = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if _ip_is_blocked(addr):
            return (
                f"host {host!r} resolves to {addr}, a private or "
                "local address — refused"
            )
    return None


def validate_url(url: str) -> tuple[bool, str | None]:
    """The SSRF guard. Returns (True, None) when the URL may be
    fetched, else (False, plain-language reason)."""
    if not isinstance(url, str) or not url.strip():
        return False, "no URL given"
    url = url.strip()
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False, f"could not parse URL {url!r}"
    if parsed.scheme.lower() not in ("http", "https"):
        return (
            False,
            f"scheme {parsed.scheme!r} is not allowed — web.fetch "
            "only fetches http:// and https:// pages",
        )
    if parsed.username is not None or parsed.password is not None:
        return False, "URLs carrying credentials are refused"
    host = (parsed.hostname or "").strip()
    reason = _host_is_blocked(host)
    if reason:
        return False, reason
    host = host.lower().rstrip(".")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None:
        if _ip_is_blocked(addr):
            return (
                False,
                f"host {host!r} is a private or local address — refused",
            )
        return True, None
    reason = _resolve_blocked(host)
    if reason:
        return False, reason
    return True, None


def _mime_of(raw_content_type: str | None) -> str:
    """The media type without parameters, lowercased."""
    if not raw_content_type:
        return ""
    return raw_content_type.split(";", 1)[0].strip().lower()


def _content_type_allowed(mime: str) -> bool:
    """Text-ish content types only. A missing content type is
    refused (safer choice): a response that will not say what it
    is does not get read."""
    if not mime:
        return False
    if mime in ALLOWED_CONTENT_TYPES:
        return True
    if mime.endswith("+json"):
        return True
    if mime.endswith("+xml") and not mime.startswith(
        ("image/", "audio/", "video/")
    ):
        return True
    return False


def html_to_text(html: str) -> str:
    """Strip HTML to readable text: script/style/noscript blocks
    and comments are removed with their content, block elements
    break lines (so the <title> and headings survive as their own
    lines), remaining tags are stripped, entities are unescaped,
    and whitespace is collapsed. No JS runs."""
    text = re.sub(r"<!--.*?-->", " ", html, flags=re.S)
    for tag in ("script", "style", "noscript"):
        text = re.sub(
            rf"<{tag}\b[^>]*>.*?</{tag}\s*>",
            " ",
            text,
            flags=re.S | re.I,
        )
    text = re.sub(
        r"</?(?:p|div|h[1-6]|li|tr|section|article|header|footer"
        r"|nav|table|ul|ol|blockquote|pre|br|hr)\b[^>]*>",
        "\n",
        text,
        flags=re.I,
    )
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect in the transport: returning None
    makes urlopen hand the 3xx response back, and the client
    decides — re-validating the target — whether to follow it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WebFetchClient:
    """Minimal read-only fetch client over stdlib urllib.

    ``transport`` is injectable for tests: a callable
    ``(url, headers) -> (status, headers_dict, body_bytes)``.
    The default transport does the real HTTP call (no redirects
    followed — the client loop handles those, re-checking the
    guard on every hop).
    """

    def __init__(self, transport=None):
        self._transport = transport or self._urllib_transport

    @staticmethod
    def _urllib_transport(url, headers):
        req = urllib.request.Request(url, method="GET")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        opener = urllib.request.build_opener(
            _NoRedirect,
            urllib.request.HTTPHandler,
            urllib.request.HTTPSHandler,
        )
        try:
            with opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
                raw = resp.read(MAX_BODY_BYTES + 1)
                return resp.status, dict(resp.headers), raw
        except urllib.error.HTTPError as exc:
            # A 4xx/5xx is a response, not a crash: hand it back so
            # the caller can report the status.
            raw = exc.read(MAX_BODY_BYTES + 1)
            return exc.code, dict(exc.headers), raw

    def fetch(self, url: str) -> dict:
        """Fetch one public page. Success:
        ``{url, final_url, status, content_type, text, truncated}``.
        Refusal or failure: ``{url, error}`` with a plain-language
        reason. Response headers are never returned."""
        original = url if isinstance(url, str) else ""
        current = (url or "").strip()
        headers = {"User-Agent": _USER_AGENT, "Accept": _ACCEPT}
        redirects = 0
        while True:
            ok, reason = validate_url(current)
            if not ok:
                return {"url": original, "error": reason}
            try:
                status, resp_headers, raw = self._transport(current, headers)
            except urllib.error.URLError as exc:
                why = getattr(exc, "reason", exc)
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    why = "timed out after 30s"
                return {
                    "url": original,
                    "error": f"could not fetch {current!r}: {why}",
                }
            except (TimeoutError, socket.timeout):
                return {
                    "url": original,
                    "error": f"fetch of {current!r} timed out after 30s",
                }
            except OSError as exc:
                return {
                    "url": original,
                    "error": f"could not fetch {current!r}: {exc}",
                }
            lower_headers = {
                str(k).lower(): v for k, v in (resp_headers or {}).items()
            }
            if status in _REDIRECT_STATUSES and lower_headers.get("location"):
                if redirects >= MAX_REDIRECTS:
                    return {
                        "url": original,
                        "error": (
                            "too many redirects (max 3) — refused "
                            "rather than followed further"
                        ),
                    }
                current = urllib.parse.urljoin(
                    current, str(lower_headers["location"])
                )
                redirects += 1
                continue
            if status >= 400:
                return {
                    "url": original,
                    "error": f"HTTP {status} fetching {current!r}",
                }
            mime = _mime_of(lower_headers.get("content-type"))
            if not _content_type_allowed(mime):
                return {
                    "url": original,
                    "error": (
                        f"content type {(mime or '(none given)')!r} is not "
                        "text — web.fetch returns readable text pages "
                        "only, it does not download files"
                    ),
                }
            truncated = len(raw or b"") > MAX_BODY_BYTES
            body = (raw or b"")[:MAX_BODY_BYTES]
            charset = "utf-8"
            content_type = lower_headers.get("content-type", "")
            match = re.search(
                r"charset=([A-Za-z0-9._-]+)", content_type, re.I
            )
            if match:
                try:
                    body.decode(match.group(1))
                    charset = match.group(1)
                except (LookupError, UnicodeDecodeError):
                    charset = "utf-8"
            text = body.decode(charset, errors="replace")
            if mime == "text/html" or mime.endswith("+xml"):
                text = html_to_text(text)
            return {
                "url": original,
                "final_url": current,
                "status": status,
                "content_type": mime,
                "text": text,
                "truncated": truncated,
            }


class WebFetchTools:
    """The tool-facing wrapper: the registry handler calls this.
    ``client`` is injectable so tests can stub the network."""

    def __init__(self, client: WebFetchClient | None = None):
        self.client = client or WebFetchClient()

    def fetch(self, url: str) -> dict:
        return self.client.fetch(url)
