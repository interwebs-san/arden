# Install Arden v2.8 — cloud fallback chain (Gemini, then OpenRouter)

## What changed
Groq is out of the active chain (its key 403s at the account level).
The fallback is now a chain: **Gemini first, then OpenRouter**, local
32b still the default. All Groq code stays in place for a future
re-enable. Briefing §30 describes the chain; context is 12,362 words.

## Keys — already stored, no key step for v2.8
- Gemini: `~/.arden_runtime/gemini_key.json` (0600, stored + API-tested
  Nov 27, 2026). Created free at Google AI Studio.
- OpenRouter: `~/.arden_runtime/openrouter_key.json` (0600, stored +
  API-tested Nov 27, 2026). Created free at openrouter.ai/keys.
- Groq stays excluded; its key file is untouched.

## Install (local install)
```bash
cd <workspace>
unzip arden-ui-v2.8.zip
cd arden-ui-v2.8
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```
Voice (same as v2.7): `.venv/bin/pip install faster-whisper piper-tts`.

Update the `arden` alias to point at v2.8 (keep
`ARDEN_WORKSPACE=<workspace>`), then open a **fresh terminal** and launch
from it (`arden`). A stale shell is the usual trap — check the alias
in the fresh terminal before launching.

## Verify
- Banner reads `Arden v2.8.0 listening`.
- `/health` shows catalog 236 total / 94 offered, `cloud.chain` is
  `["gemini", "openrouter"]` with both providers configured,
  `tvsearch` configured, `alpaca` still configured.
- Ask her `use gemini to think about the plan` — she should answer
  from the chain and fall back to local if both providers fail.

## Re-enable Groq (only if the account is fixed)
Put `groq` back in `ARDEN_CLOUD_CHAIN_ORDER` (env) or the default in
`server/config.py`, restart, and `/health` will show it.
