"""Gmail tools — search, read, draft, and (approval-gated) send (v1.4).

Stdlib only: no google-api-python-client, no google-auth. The Gmail
REST API is called with ``urllib`` and an OAuth2 access token that
refreshes itself from the stored refresh token. That keeps the laptop
install at fastapi + uvicorn only — the same two packages as v1.

Auth lives OUTSIDE the workspace and outside the repo: the token
file defaults to ``~/.arden_runtime/gmail_token.json`` (env
``ARDEN_GMAIL_TOKEN_PATH`` overrides). It is minted once by
``gmail_setup.py`` (loopback OAuth consent flow, see GMAIL_SETUP.md)
and never read through ``workspace.read`` / ``workspace.search`` —
``server/workspace.py`` rejects any ``gmail_token`` / ``client_secret``
/ ``*_token.json`` name, and the file is outside the workspace root
anyway, so the confinement gate rejects it as an escape too.

Scope: ``gmail.modify`` — read, search, create drafts, send. (The
read-only scope cannot send; the send scope alone cannot search.)
The token file holds only OAuth tokens (access + refresh + client id
+ secret + expiry + the account email, as recorded by the setup
script). No password, no app password, no credential value is ever
in the repo, in a doc, or in a test.

Send is the only mutating Gmail tool and it goes through the same
approval card as ``workspace.write`` (§3): the loop builds the full
recipient / subject / body preview (``email_preview``), the user
approves once per fingerprint (TTL 300 s, deny-by-default), and the
approve endpoint executes the stored call. Drafts create a draft in
the user's own mailbox and send nothing — no approval, by design
(the draft is visible in Gmail and deletable there). Search and read
are read-only and need no approval.
"""

from __future__ import annotations

import base64
import html as html_mod
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
DEFAULT_TOKEN_PATH = Path.home() / ".arden_runtime" / "gmail_token.json"
TOKEN_FILE_NAME = "gmail_token.json"

# Approval-card preview: the body is truncated here, and the card
# says so — the fingerprint still covers the FULL arguments, so what
# the user approves is exactly what is sent.
PREVIEW_BODY_CHARS = 2000
MAX_SEARCH_RESULTS = 25
MAX_READ_BODY_CHARS = 20000


class GmailNotConfiguredError(Exception):
    """No token file (or no usable token in it). The tool result
    tells the user to run gmail_setup.py — never a stack trace."""


class GmailApiError(Exception):
    """A Gmail API call failed (status + the API's message)."""


def default_token_path() -> Path:
    return DEFAULT_TOKEN_PATH


def token_path_from_env() -> Path:
    import os

    raw = os.environ.get("ARDEN_GMAIL_TOKEN_PATH", "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_TOKEN_PATH


def load_token(path: str | Path) -> dict | None:
    """Read the token JSON, or None when there is no usable file."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not data.get("refresh_token") and not data.get("access_token"):
        return None
    return data


def save_token(path: str | Path, data: dict) -> None:
    """Write the token JSON with owner-only permissions (0600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def email_preview(
    to: str, subject: str, body: str, cc: str = "", bcc: str = ""
) -> str:
    """The approval-card preview for gmail.send: the full recipient /
    subject / body the user is being asked to approve. The body is
    truncated for display only — the fingerprint covers the full call."""
    lines = [f"To: {to}"]
    if cc:
        lines.append(f"Cc: {cc}")
    if bcc:
        lines.append(f"Bcc: {bcc}")
    lines.append(f"Subject: {subject or '(no subject)'}")
    lines.append("")
    text = body or ""
    if len(text) > PREVIEW_BODY_CHARS:
        text = (
            text[:PREVIEW_BODY_CHARS]
            + f"\n…(body truncated in this preview — "
            f"{len(body) - PREVIEW_BODY_CHARS} more characters)"
        )
    lines.append(text)
    return "\n".join(lines)


def email_summary(to: str, subject: str) -> str:
    return f"Send email to {to} — Subject: {subject or '(no subject)'}"


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _strip_html(text: str) -> str:
    """Crude but honest HTML→text for the fallback when a message has
    no text/plain part. Tags are removed, entities unescaped, and
    runs of whitespace collapsed; the result is marked as converted."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


class GmailClient:
    """Minimal Gmail REST client over stdlib urllib.

    ``transport`` is injectable for tests: a callable
    ``(method, url, headers, body_bytes) -> (status, parsed_json)``.
    The default transport does the real HTTPS call.
    """

    def __init__(self, token_path: str | Path | None = None, transport=None):
        self.token_path = Path(token_path) if token_path else default_token_path()
        self._transport = transport or self._urllib_transport
        self._token = load_token(self.token_path)

    # ---- token state -------------------------------------------------

    @property
    def configured(self) -> bool:
        return self._token is not None

    @property
    def email(self) -> str | None:
        if not self._token:
            return None
        value = self._token.get("email")
        return value if isinstance(value, str) and value else None

    def status(self) -> dict:
        """File-based status for /health: no API call, never blocks.
        ``authenticated`` is true when an unexpired access token is on
        disk; an expired one refreshes transparently on next use."""
        if not self._token:
            return {
                "configured": False,
                "authenticated": False,
                "email": None,
                "detail": "Gmail is not connected — run gmail_setup.py on the laptop",
            }
        expiry = self._token.get("expiry")
        authenticated = False
        if expiry:
            try:
                authenticated = datetime.fromisoformat(expiry) > datetime.now(
                    timezone.utc
                )
            except ValueError:
                authenticated = bool(self._token.get("access_token"))
        else:
            authenticated = bool(self._token.get("access_token"))
        return {
            "configured": True,
            "authenticated": authenticated,
            "email": self.email,
            "detail": (
                "connected"
                if authenticated
                else "access token expired — it refreshes on the next Gmail call"
            ),
        }

    def _require_token(self) -> dict:
        if self._token is None:
            raise GmailNotConfiguredError(
                "Gmail is not connected. Run gmail_setup.py on the laptop "
                "to connect Arden to Gmail (see GMAIL_SETUP.md) — no "
                "email is sent until that one-time setup is done."
            )
        return self._token

    # ---- HTTP ----------------------------------------------------------

    @staticmethod
    def _urllib_transport(method, url, headers, body_bytes):
        req = urllib.request.Request(url, data=body_bytes, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                parsed = {}
            return exc.code, parsed

    def _refresh(self) -> None:
        token = self._require_token()
        refresh = token.get("refresh_token")
        if not refresh:
            raise GmailNotConfiguredError(
                "The stored Gmail token has no refresh token — re-run "
                "gmail_setup.py to reconnect."
            )
        payload = urllib.parse.urlencode(
            {
                "client_id": token.get("client_id", ""),
                "client_secret": token.get("client_secret", ""),
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        status, parsed = self._transport(
            "POST",
            token.get("token_uri") or TOKEN_URI,
            {"Content-Type": "application/x-www-form-urlencoded"},
            payload,
        )
        if status != 200 or not parsed.get("access_token"):
            raise GmailApiError(
                "Gmail token refresh failed "
                f"(HTTP {status}): {self._api_error_message(parsed)}. "
                "Re-run gmail_setup.py to reconnect."
            )
        token["access_token"] = parsed["access_token"]
        expires_in = parsed.get("expires_in") or 3600
        token["expiry"] = (
            datetime.now(timezone.utc) + timedelta(seconds=int(expires_in) - 60)
        ).isoformat()
        save_token(self.token_path, token)

    @staticmethod
    def _api_error_message(parsed: dict) -> str:
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or error)
        if error:
            return str(error)
        return "unknown error"

    def _api(
        self, method: str, path: str, body: dict | None = None, params: dict | None = None
    ) -> dict:
        token = self._require_token()
        url = GMAIL_API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f"Bearer {token.get('access_token', '')}",
            "Accept": "application/json",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, parsed = self._transport(method, url, headers, payload)
        if status == 401:
            # Access token expired: refresh once and retry.
            self._refresh()
            token = self._token or {}
            headers["Authorization"] = f"Bearer {token.get('access_token', '')}"
            status, parsed = self._transport(method, url, headers, payload)
        if status >= 400:
            raise GmailApiError(
                f"Gmail API {method} {path} failed (HTTP {status}): "
                f"{self._api_error_message(parsed)}"
            )
        return parsed if isinstance(parsed, dict) else {}

    # ---- messages ------------------------------------------------------

    @staticmethod
    def _headers_map(payload: dict) -> dict:
        out = {}
        for header in (payload or {}).get("headers", []):
            name = header.get("name", "")
            if name:
                out[name.lower()] = header.get("value", "")
        return out

    def get_profile(self) -> dict:
        return self._api("GET", "/users/me/profile")

    def search(self, query: str, max_results: int = 10) -> dict:
        """List matching messages (newest first). Each entry carries
        id, thread, from, subject, date and snippet — enough to pick
        one to read in full."""
        max_results = max(1, min(MAX_SEARCH_RESULTS, int(max_results or 10)))
        listed = self._api(
            "GET",
            "/users/me/messages",
            params={"q": query or "", "maxResults": max_results},
        )
        results = []
        for item in listed.get("messages", [])[:max_results]:
            message_id = item.get("id")
            if not message_id:
                continue
            full = self._api(
                "GET",
                f"/users/me/messages/{urllib.parse.quote(message_id)}",
                params={
                    "format": "metadata",
                    "metadataHeaders": ["From", "Subject", "Date"],
                },
            )
            headers = self._headers_map(full.get("payload", {}))
            results.append(
                {
                    "id": message_id,
                    "thread_id": full.get("threadId") or item.get("threadId"),
                    "from": headers.get("from", ""),
                    "subject": headers.get("subject", ""),
                    "date": headers.get("date", ""),
                    "snippet": full.get("snippet", ""),
                }
            )
        return {"query": query or "", "count": len(results), "messages": results}

    @staticmethod
    def _collect_parts(payload: dict) -> tuple[str, str, list[dict]]:
        """Walk a MIME payload: first text/plain body, first text/html
        body (converted), and attachment metadata. Returns
        (plain, html_as_text, attachments)."""
        plain = ""
        html_text = ""
        attachments: list[dict] = []

        def walk(part: dict) -> None:
            nonlocal plain, html_text
            mime = (part.get("mimeType") or "").lower()
            filename = part.get("filename") or ""
            body = part.get("body") or {}
            if filename:
                attachments.append(
                    {
                        "filename": filename,
                        "mime_type": mime,
                        "size": body.get("size", 0),
                    }
                )
                return
            data = body.get("data")
            if mime == "text/plain" and data and not plain:
                plain = _b64url_decode(data).decode("utf-8", errors="replace")
            elif mime == "text/html" and data and not html_text:
                html_text = _strip_html(
                    _b64url_decode(data).decode("utf-8", errors="replace")
                )
            for sub in part.get("parts", []):
                walk(sub)

        walk(payload or {})
        return plain, html_text, attachments

    def read(self, message_id: str) -> dict:
        """Full message: headers, body (text/plain preferred, HTML
        converted when that is all there is), and attachment names.
        Attachments are listed, never downloaded."""
        full = self._api(
            "GET",
            f"/users/me/messages/{urllib.parse.quote(message_id)}",
            params={"format": "full"},
        )
        headers = self._headers_map(full.get("payload", {}))
        plain, html_text, attachments = self._collect_parts(full.get("payload", {}))
        body = plain or html_text
        body_format = "text" if plain else ("html-converted" if html_text else "empty")
        if len(body) > MAX_READ_BODY_CHARS:
            body = body[:MAX_READ_BODY_CHARS] + (
                f"\n…(body truncated — {len(body) - MAX_READ_BODY_CHARS} more characters)"
            )
        return {
            "id": full.get("id") or message_id,
            "thread_id": full.get("threadId"),
            "from": headers.get("from", ""),
            "to": headers.get("to", ""),
            "cc": headers.get("cc", ""),
            "subject": headers.get("subject", ""),
            "date": headers.get("date", ""),
            "snippet": full.get("snippet", ""),
            "body": body,
            "body_format": body_format,
            "attachments": attachments,
        }

    # ---- compose / send --------------------------------------------------

    @staticmethod
    def _build_raw(
        to: str, subject: str, body: str, cc: str = "", bcc: str = ""
    ) -> str:
        """RFC 822 message as base64url, the shape Gmail's send and
        drafts.create take. Recipients are comma-separated; empty
        fields are omitted."""
        message = EmailMessage()
        message["To"] = to
        if cc:
            message["Cc"] = cc
        if bcc:
            message["Bcc"] = bcc
        message["Subject"] = subject or ""
        message.set_content(body or "")
        return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")

    def draft(
        self, to: str, subject: str, body: str, cc: str = "", bcc: str = ""
    ) -> dict:
        """Create a draft in the user's mailbox. Sends nothing."""
        created = self._api(
            "POST",
            "/users/me/drafts",
            body={"message": {"raw": self._build_raw(to, subject, body, cc, bcc)}},
        )
        draft = created.get("draft") or created
        message = created.get("message") or {}
        return {
            "draft_id": draft.get("id"),
            "message_id": message.get("id"),
            "to": to,
            "subject": subject or "",
            "sent": False,
        }

    def send(
        self, to: str, subject: str, body: str, cc: str = "", bcc: str = ""
    ) -> dict:
        """Send the message. Called ONLY after a one-time approval —
        the registry gate enforces that; this method never approves
        anything itself."""
        sent = self._api(
            "POST",
            "/users/me/messages/send",
            body={"raw": self._build_raw(to, subject, body, cc, bcc)},
        )
        return {
            "message_id": sent.get("id"),
            "thread_id": sent.get("threadId"),
            "to": to,
            "subject": subject or "",
            "sent": True,
        }


class GmailTools:
    """The tool-facing wrapper: the registry handlers call these.
    ``client`` is injectable so tests can stub Gmail without a token
    or the network. Every method raises GmailNotConfiguredError when
    Gmail is not connected, which the registry reports as a clean
    tool_error with the setup instructions."""

    def __init__(
        self,
        token_path: str | Path | None = None,
        client: GmailClient | None = None,
    ):
        self.client = client or GmailClient(token_path)

    def status(self) -> dict:
        return self.client.status()

    @staticmethod
    def _require_recipient(to: str) -> str:
        to = (to or "").strip()
        if not to:
            raise ValueError("gmail.send/draft needs a recipient (to)")
        return to

    def search(self, query: str, max_results: int = 10) -> dict:
        return self.client.search(query or "", max_results=max_results)

    def read(self, message_id: str) -> dict:
        message_id = (message_id or "").strip()
        if not message_id:
            raise ValueError("gmail.read needs a message id")
        return self.client.read(message_id)

    def draft(
        self, to: str, subject: str, body: str, cc: str = "", bcc: str = ""
    ) -> dict:
        to = self._require_recipient(to)
        return self.client.draft(to, subject or "", body or "", cc or "", bcc or "")

    def send(
        self, to: str, subject: str, body: str, cc: str = "", bcc: str = ""
    ) -> dict:
        to = self._require_recipient(to)
        if not (body or "").strip():
            raise ValueError("gmail.send needs a body")
        return self.client.send(to, subject or "", body, cc or "", bcc or "")
