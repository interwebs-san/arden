# Gmail setup for Arden (v1.4) — one-time, on the laptop

Arden can search and read your Gmail inbox, draft email, and send email —
but sending only ever happens when you approve it on the card in the UI.
Nothing here involves a password or an app password. It is OAuth2: you
sign in with Google once, Google gives Arden a token, and that token
lives in a file only Arden's server can use.

**Time:** about 10 minutes, most of it clicking through Google's console.

## What Arden gets

- **Search** the inbox (`gmail.search`) and **read** a message (`gmail.read`) — read-only, no approval.
- **Draft** an email (`gmail.draft`) — creates a draft in your mailbox, sends nothing, no approval. You can edit or delete the draft in Gmail.
- **Send** an email (`gmail.send`) — only after you approve the full message (recipient, subject, body) on the approval card in the UI. One approval per exact message, 300-second expiry, deny-by-default. Never auto-sends.

Scope requested: `gmail.modify` (read + search + draft + send). The read-only
scope cannot send; the send scope alone cannot search — one scope covers all
four tools.

## Step 1 — Google Cloud project

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and sign in with the Gmail account Arden should use.
2. Create a project (any name, e.g. `arden-gmail`).
3. Left menu → **APIs & Services → Library** → search **Gmail API** → **Enable**.

## Step 2 — OAuth consent screen

1. **APIs & Services → OAuth consent screen**.
2. User type **External** → Create.
3. App name: `Arden` (this is the name you will see when you sign in — it is only shown to you).
4. User support email + developer contact: your Gmail address.
5. Save. On the **Audience** page, under **Test users**, click **Add users** and add your own Gmail address. (While the app is in Testing mode, only listed test users can sign in — that is you.)
6. You do **not** need to publish the app or add scopes on this screen — the setup script requests the Gmail scope at sign-in.

## Step 3 — OAuth client ID (Desktop app)

1. **APIs & Services → Credentials → Create Credentials → OAuth client ID**.
2. Application type: **Desktop app**. Name it `Arden laptop` (or anything).
3. Click **Create**, then **Download JSON**. The file is usually named `client_secret_....json` and lands in `~/Downloads`.

> **Keep this file out of the workspace and out of the repo.** It holds the
> client secret. The setup script reads it from wherever you downloaded it
> and leaves it there. Never paste it into chat.

## Step 4 — Run the setup script (on the laptop)

```bash
cd ~/Z/arden-ui-v1.4
python3.11 gmail_setup.py --client-secret ~/Downloads/client_secret_XXXX.json
```

What happens:

1. The script prints a Google sign-in link (and opens it in your browser).
2. Sign in with the Gmail account from Step 2 and click **Allow**. Google shows a warning because the app is in Testing mode ("Google hasn't verified this app") — that is expected for your own app; click **Advanced → Go to Arden (unsafe)** to continue. Only you can sign in, because only you are a test user.
3. Google redirects back to a tiny server on this machine (`127.0.0.1:8766` — localhost only).
4. The script exchanges the code for tokens and writes:

```
~/.arden_runtime/gmail_token.json   (mode 0600 — owner-only)
```

That file holds the OAuth client id/secret, the refresh token, the access
token, its expiry, and the account email. It lives **outside the workspace
and outside the repo**, and Arden's workspace tools refuse to read any file
named `gmail_token.json`, `client_secret*`, or `*_token.json` — even if a
copy somehow landed inside the workspace.

## Step 5 — Restart the server and check

```bash
pkill -f "server.py"   # stop the old server if it is running
.venv/bin/python server.py
curl -s http://127.0.0.1:8765/health | python3 -m json.tool
```

The `gmail` block should read:

```json
"gmail": {
  "configured": true,
  "authenticated": true,
  "email": "redacted-gmail@example.com",
  "detail": "connected"
}
```

The startup lines also print `Gmail: connected as redacted-gmail@example.com`. If it says
"not connected", the token file is missing — re-run Step 4.

## Using it

- In chat: *"search my inbox for the bloxroute thread"*, *"read that message"*, *"draft a reply to Carlo"*, *"send an email to …"*.
- A send always raises an approval card showing the whole message — recipient, subject, body. Approve once and it sends; Deny and nothing happens.
- Slash forms also work: `/gmail:search <query>`, `/gmail:read <message-id>`, `/gmail:draft <to> | <subject> | <body>`, `/gmail:send <to> | <subject> | <body>` (the send still raises the card).

## Maintenance

- **The access token refreshes itself.** When it expires, the server swaps it for a new one using the stored refresh token and saves it back to the same file. You do nothing.
- **If refresh fails** (token revoked, or Google complains), Gmail tools answer with a clean "re-run gmail_setup.py" error. Just run Step 4 again — it overwrites the token file.
- **To disconnect:** delete `~/.arden_runtime/gmail_token.json`, or revoke access at [myaccount.google.com/permissions](https://myaccount.google.com/permissions) (look for "Arden"). Arden then reports Gmail as not connected and keeps working normally otherwise.
- **Multiple accounts:** one account per server. To switch accounts, run Step 4 signed in as the other account (it overwrites the token file) and restart.

## What never happens

- No password or app password is ever used, stored, or asked for.
- The token file is never readable through `workspace.read` / `workspace.search`, never listed by `workspace.list`, and never sent to the model.
- Arden never sends email without the approval card — not from chat, not from voice, not from a slash command.
- Nothing about your mailbox is sent anywhere except to Google's Gmail API, from this machine, over HTTPS, with your token.
