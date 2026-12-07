#!/usr/bin/env python3
"""One-time Gmail connect for the Arden browser UI (v1.4).

Mints the OAuth2 token Arden uses to search, read, draft, and
(only with your approval, in the UI) send email. Stdlib only — no
google-auth, no extra pip installs.

What you need first (see GMAIL_SETUP.md for the click-by-click):
  1. A Google Cloud project with the Gmail API enabled.
  2. An OAuth consent screen (External is fine; add your Gmail
     address as a test user while it is in Testing mode).
  3. An OAuth client ID of type "Desktop app", downloaded as a JSON
     file (it is usually named client_secret_....json).

Then, on the laptop:

  python3.11 gmail_setup.py --client-secret ~/Downloads/client_secret_XXXX.json

The script prints a Google sign-in link. Open it in your browser,
sign in with the Gmail account Arden should use, and allow access.
Google redirects back to a tiny local server on this machine
(127.0.0.1 only — nothing leaves the laptop except the Google
requests), the script exchanges the code for tokens, and writes:

  ~/.arden_runtime/gmail_token.json   (mode 0600, owner-only)

That file holds the OAuth client id/secret, the refresh token, the
access token, its expiry, and the account email. It lives OUTSIDE
the workspace and outside the repo, and Arden's workspace tools
refuse to read it. Restart the server afterwards; /health then
shows gmail configured.

To disconnect: delete the token file, or revoke access at
myaccount.google.com/permissions (search "Arden Gmail" — the app
name is whatever you named the OAuth client). To re-connect, just
run this script again.

Never paste the client secret JSON or the token file contents into
chat, and never copy the client secret JSON into the workspace or
the repo — the setup reads it from wherever you downloaded it and
leaves it there.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from server.gmail import (  # noqa: E402
    AUTH_URI,
    GMAIL_API_BASE,
    GMAIL_SCOPES,
    TOKEN_URI,
    default_token_path,
    save_token,
)

DEFAULT_PORT = 8766


def load_client_secret(path: Path) -> tuple[str, str]:
    """Read client_id / client_secret from the downloaded JSON.
    Google ships it under either the "installed" or the "web" key."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"cannot read client secret file {path}: {exc}")
    for key in ("installed", "web"):
        section = data.get(key) if isinstance(data, dict) else None
        if isinstance(section, dict) and section.get("client_id"):
            return section["client_id"], section.get("client_secret", "")
    raise SystemExit(
        f"{path} does not look like a Google OAuth client JSON "
        "(expected an 'installed' or 'web' section with client_id). "
        "Download it again from Google Cloud Console: "
        "APIs & Services → Credentials → your Desktop client → "
        "Download JSON."
    )


def post_form(url: str, fields: dict) -> dict:
    payload = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Google returned HTTP {exc.code}: {raw}")


def wait_for_code(port: int) -> str:
    """Loopback listener: Google redirects to
    http://127.0.0.1:<port>/?code=... after consent. Serves one
    request, then stops."""
    received: dict[str, str] = {}
    ready = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            query = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(query)
            if params.get("error"):
                received["error"] = params["error"][0]
            elif params.get("code"):
                received["code"] = params["code"][0]
            else:
                received["error"] = "no code in the redirect"
            body = (
                b"<html><body><h1>Arden is connected to Gmail.</h1>"
                b"<p>You can close this tab and go back to the terminal.</p>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            ready.set()

        def log_message(self, *args):  # keep the terminal quiet
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    ready.wait(timeout=300)
    server.server_close()
    if "error" in received:
        raise SystemExit(f"Google sign-in failed: {received['error']}")
    if "code" not in received:
        raise SystemExit(
            "Timed out waiting for the Google redirect (5 minutes). "
            "Run the script again and complete the sign-in."
        )
    return received["code"]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Connect Arden to Gmail (one-time OAuth setup, v1.4)."
    )
    parser.add_argument(
        "--client-secret",
        required=True,
        help="path to the OAuth client JSON downloaded from Google Cloud Console",
    )
    parser.add_argument(
        "--token",
        default=str(default_token_path()),
        help="where to write the token (default: ~/.arden_runtime/gmail_token.json)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="loopback port for the Google redirect (default: 8766)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="print the sign-in link instead of opening a browser",
    )
    args = parser.parse_args()

    client_id, client_secret = load_client_secret(
        Path(args.client_secret).expanduser()
    )
    redirect_uri = f"http://127.0.0.1:{args.port}/"
    auth_url = (
        AUTH_URI
        + "?"
        + urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(GMAIL_SCOPES),
                "access_type": "offline",
                "prompt": "consent",
            }
        )
    )
    print("Arden Gmail setup (v1.4)")
    print()
    print("1. Open this link in your browser and sign in with the Gmail")
    print("   account Arden should use, then allow access:")
    print()
    print(f"   {auth_url}")
    print()
    if not args.no_browser:
        try:
            webbrowser.open(auth_url)
            print("   (opened in your browser automatically)")
        except Exception:
            pass
    print()
    print("2. Waiting for the Google redirect on 127.0.0.1 "
          f"(port {args.port}) …")
    code = wait_for_code(args.port)
    print("   Got the code. Exchanging it for tokens …")

    tokens = post_form(
        TOKEN_URI,
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
    )
    if not tokens.get("access_token"):
        raise SystemExit(f"token exchange failed: {tokens}")

    import datetime

    expiry = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=int(tokens.get("expires_in") or 3600) - 60)
    ).isoformat()
    token_data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": tokens.get("refresh_token"),
        "access_token": tokens.get("access_token"),
        "expiry": expiry,
        "token_uri": TOKEN_URI,
        "scopes": GMAIL_SCOPES,
    }
    # Who is this token for? One profile call, so /health can show it.
    access = tokens["access_token"]
    req = urllib.request.Request(
        f"{GMAIL_API_BASE}/users/me/profile",
        method="GET",
        headers={"Authorization": f"Bearer {access}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            profile = json.loads(resp.read().decode("utf-8"))
        token_data["email"] = profile.get("emailAddress")
    except Exception:
        token_data["email"] = None

    token_path = Path(args.token).expanduser()
    save_token(token_path, token_data)
    print()
    print(f"Connected as: {token_data.get('email') or '(email unknown)'}")
    print(f"Token saved to: {token_path} (mode 0600)")
    print()
    print("Next: restart the Arden server and check")
    print("  curl -s http://127.0.0.1:8765/health | python3 -m json.tool")
    print("— the \"gmail\" block should say configured: true.")
    print("Arden can now search and read that mailbox, draft email, and")
    print("send email only when you approve it on the card in the UI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
