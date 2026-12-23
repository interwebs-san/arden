# Arden browser UI v2.10.0

## What Arden is

Arden is a personal assistant who lives in the browser. She has an animated character - a moogle in a ZAM hoodie (she started as a 1920s Russian silent-film librarian) - and she talks, listens, and works through a web UI served by a local server on this machine.

She runs on local models through Ollama, with cloud fallbacks (Gemini, then OpenRouter, and Groq) when the local models cannot answer. Every turn carries a briefing of the project context, so she knows the full picture of the workspace she is working in.

## What she does

Arden chats and uses tools. She can list, read, and search files in a confined workspace, and write or edit them only with approval - every write shows a unified diff first, and overwritten files keep a timestamped backup. She searches Gmail, reads mail, and drafts and sends mail with approval. She fetches web pages read-only, searches TradingView indicators, reads the Alpaca paper-trading account and the ANTE engine, and can speak her replies aloud or listen through push-to-talk voice. She also learns from experience (self-teach) and runs background colony work - heartbeats, a spawner, and pheromone trails - plus automations through n8n.

## What she is used for

In practice Arden is a daily assistant: keeping notes and files in order, triaging email, checking the paper-trading account and the trading engine, looking things up on the web and in TradingView, and talking through tasks by voice. She is built to be local-first and approval-gated - she never writes a file or sends a mail without the operator saying yes first.

## v2.10.0 - watchdog, routing, .hum guard, latency and quality fixes (2026-12-22)

- Watchdog and routing fixes.
- .hum guard hardening.
- Latency and quality fixes.

## v2.8 — Cloud fallback chain: Gemini, then OpenRouter (2026-11-27)

The Groq replacement: Groq's key returns HTTP 403 even when freshly created (Nov 27, 2026) — account-level, not a bad key — so Groq is out of the active chain and the fallback is now a chain of two working providers, Gemini first, then OpenRouter. Local 32b is still the default, always; the chain runs only on an explicit ask or the cloud model pick. All Groq code stays intact (client, config, tests) so it can be re-enabled if the account is fixed.

- **Chain (`server/cloud.py`, stdlib only).** One shared OpenAI-compatible client (`_OpenAiCompatibleClient`: injectable transport, `complete(messages, model)` returning `{content, tokens_in, tokens_out}`, one non-streaming call) with three thin subclasses: `GeminiClient` (base `https://generativelanguage.googleapis.com/v1beta/openai/`, heavy `gemini-2.0-flash`, light `gemini-1.5-flash`), `OpenRouterClient` (base `https://openrouter.ai/api/v1`, heavy `meta-llama/llama-3.1-70b-instruct:free`, light `meta-llama/llama-3.1-8b-instruct:free`, recommended `HTTP-Referer` / `X-Title` headers sent), and the kept `GroqClient`. Generic errors (`CloudNotConfiguredError`, `CloudApiError`, `CloudRateLimitedError`) with per-provider subclasses, so existing catches still work. `CloudClient` is now per-provider (provider name + client instance, per-provider caps); `CloudChain` holds the ordered clients, tries each in order, yields the same event shapes as `OllamaClient.chat_stream`, and records spend under the provider that actually served the call. The trimmed-prompt rule is unchanged and absolute: a cloud call sends only `CLOUD_SYSTEM_PROMPT` + the turn's user messages — never the briefing, never credentials.
- **Budgets (conservative safety bounds, not the providers' real limits).** Gemini 1,000 requests / 200,000 tokens per UTC day; OpenRouter 500 requests / 200,000 tokens per UTC day. The ledger (`cloud_usage`, keyed by provider + model) needed no schema change. `ARDEN_CLOUD_CHAIN_ORDER` overrides the order; per-provider caps via `ARDEN_GEMINI_DAILY_*` / `ARDEN_OPENROUTER_DAILY_*`.
- **Keys (both already stored + API-tested on the laptop, Nov 27, 2026).** Gemini: `~/.arden_runtime/gemini_key.json` (0600, 53 chars, starts `AQ.REDACTED-EXAMPLE` — the prefix is not validated; the API test is the real check), created free at Google AI Studio; OpenRouter: `~/.arden_runtime/openrouter_key.json` (0600, 73 chars, `sk-REDACTED…0862`), created free at openrouter.ai/keys. Env vars `GEMINI_API_KEY` / `OPENROUTER_API_KEY` win; `ARDEN_GEMINI_KEY_FILE` / `ARDEN_OPENROUTER_KEY_FILE` override the paths.
- **Groq excluded, re-enable path.** Groq is not in the chain and the UI picker now reads "Cloud (Gemini → OpenRouter)". To re-enable it if the account is fixed: put `groq` back in `ARDEN_CLOUD_CHAIN_ORDER` (or the default in `server/config.py`), restart, and `/health` will show it. The Groq key file is still at `~/.arden_runtime/groq_api_key.json`.
- **Briefing §30.** The chain, when to use it, the per-provider budgets, the trimmed-prompt privacy line, and Groq excluded. §22 carries a one-line pointer to §30. Context is now 12,362 words.
- **Same character, same gates, same 900 s Ollama timeout.** Character SVG byte-identical to v2.7. Catalog unchanged: 101 Python · 62 JS · 4 Gmail · 4 Colony · 6 n8n · 1 Web · 47 Alpaca · 4 ANTE · 7 TV search · 236 total · 94 offered. Registry is 78 tools.

### Install v2.8 (on the Fedora laptop)

1. **Keys are already stored — no key step for v2.8.** (Gemini + OpenRouter were stored and API-tested Nov 27, 2026; Groq stays excluded.)

2. **Unzip, venv, launch:**

```bash
cd ~/workspace
unzip arden-ui-v2.8.zip
cd arden-ui-v2.8
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

Voice (same as v2.7): `.venv/bin/pip install faster-whisper piper-tts` — needed for the read-aloud button.

3. **Update the arden alias** to point at v2.8 (keep `ARDEN_WORKSPACE=~/Z`), then open a **fresh terminal** and launch from it:

```bash
arden
```

4. **Verify:** the banner reads `Arden v2.8.0 listening`; `/health` shows catalog 236 total / 94 offered, `cloud.chain` is `["gemini", "openrouter"]` with both providers configured, `tvsearch` configured, and `alpaca` still configured; then ask her `use gemini to think about the plan` — she should answer from the chain and fall back to local if both providers fail.

## v2.7 — TradingView indicator search (2026-11-26)

The strategist-research update: Arden can search TradingView's public Pine Script library, read the best community indicators, and propose strategies for the lab. Still no live prices and no live signals anywhere — this is research, not market data. The live market-data MCP is a separate future piece and is NOT in this version.

- **TradingView indicator-search bridge (`server/tvsearch.py`, stdlib only).** Spawns `node <path>/src/server.js` as a child on the first `tvsearch.*` call (lazy — nothing runs at startup), speaks MCP stdio (JSON-RPC 2.0: initialize, tools/list, tools/call). 7 tools, registered as `tvsearch.<mcp tool>` (`search_scripts`, `list_editors_picks`, `list_author_scripts`, `get_script_source`, `harvest_scripts`, `query_corpus`, `fetch_status`). All READ_ONLY, no approval. The allowlist is enforced BY TOOL NAME in the bridge — a tool not on it is refused before it reaches the child. Calls are serialized, 60 s timeout (300 s for `harvest_scripts`), respawn-once-on-death then plain failure. No account, no API key, no login — every endpoint the server uses is public.
- **Rate limiting (the README's rule).** The MCP server paces itself (sequential requests, randomised 1.5–4.5 s delays, a 2,000/day budget, a circuit breaker that pauses a burst and a 2-hour cooldown on a hard block). The bridge adds its own floor: at least 1 second between calls, and a server-reported rate limit, breaker trip, or daily-budget exhaustion is surfaced as a plain error and never retried silently.
- **Server path.** The MCP server is a git repo, not a package: `~/tradingview-indicator-search-mcp-server/src/server.js` by default, or `ARDEN_TV_INDICATOR_SEARCH_PATH`. No server file → the tools report "not installed" with the install step and the server still boots. Node 22.5+ required (the laptop has Node 24).
- **Briefing §29.** What the `tvsearch.*` tools are, that they are read-only and need no key/account, that they are for strategy research for the lab, and that they give no live prices or signals. Context is now 11,850 words.
- **Same character, same gates, same 900 s Ollama timeout.** Character SVG byte-identical to v2.6 (md5 `2bf9c393e3799d8955e3c5ab446e416d`). Catalog is now 101 Python · 62 JS · 4 Gmail · 4 Colony · 6 n8n · 1 Web · 47 Alpaca · 4 ANTE · 7 TV search · 236 total · 94 offered. Registry is 78 tools (20 + 47 alpaca + 4 ante + 7 tvsearch).

### Install v2.7 (on the Fedora laptop)

1. **Clone the TradingView indicator-search server + install its deps** (Node 24 is already on the laptop):

```bash
node --version
```

```bash
cd ~
git clone https://github.com/daviddme/tradingview-indicator-search-mcp-server
cd tradingview-indicator-search-mcp-server
npm install
```

2. **Unzip, venv, launch** (the v2.6 paper key is already stored — no key step for v2.7):

```bash
cd ~/workspace
unzip arden-ui-v2.7.zip
cd arden-ui-v2.7
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

Voice (same as v2.6): `.venv/bin/pip install faster-whisper piper-tts` — needed for the read-aloud button.

3. **Update the arden alias** to point at v2.7 (keep `ARDEN_WORKSPACE=~/Z`), then open a **fresh terminal** and launch from it:

```bash
arden
```

4. **Verify:** the banner reads `Arden v2.7.0 listening`; `/health` shows catalog 236 total / 94 offered, `tvsearch` configured (the server file present), and `alpaca` still configured; then ask her `/tvsearch:search_scripts {"query": "trend following"}` — she should return a list of Pine Script indicators.

## v2.6 — Alpaca paper reads + ANTE engine tools + read-aloud (2026-11-26)

The trading-access update: Arden can read the paper account and the paper engine, propose changes, and read any reply aloud. Still no trading execution anywhere — phase 1 is read-only paper, and the ANTE Live bridge (Part 1, HTTP) does not exist yet, so the engine tools read what exists today (`paper.log` + the Alpaca paper tools). Design: `~/workspace/arden-colony/alpaca-mcp-skill.md` and `~/workspace/arden-colony/ante-live-design.md` Part 2.

- **Alpaca MCP bridge (`server/alpaca_mcp.py`, stdlib only).** Spawns `uvx alpaca-mcp-server` as a child on the first `alpaca.*` call (lazy — nothing runs at startup), speaks MCP stdio (JSON-RPC 2.0: initialize, tools/list, tools/call). 47 read tools, registered as `alpaca.<mcp tool>` (account, positions, orders, watchlists, assets, stock/crypto/options/fixed-income data, corporate actions, news). All READ_ONLY, no approval. The allowlist is enforced BY TOOL NAME in the bridge — never by `ALPACA_TOOLSETS` alone (the account toolset contains mutating `update_account_config`). Every mutating tool (place_*, replace_order_by_id, cancel_*, close_position, close_all_positions, exercise/do_not_exercise, update_account_config, watchlist create/update/delete/add/remove) is refused before it reaches the child, with a plain error naming the tool and the phase. Calls are serialized, 60 s timeout, 429 surfaces as an error (never retried), respawn-once-on-death then plain failure. `ALPACA_PAPER_TRADE=true` is hardcoded — the child refuses to start with paper off.
- **Keys (paper only).** The paper pair lives in `~/.arden_runtime/alpaca_paper_key.json` (0600, `{"api_key", "secret_key"}`), or `ALPACA_PAPER_API_KEY` / `ALPACA_PAPER_SECRET_KEY` env vars. The live pair is never read, never mapped, never logged, never returned in a tool result, never written into the workspace. No key → the tools report "not configured" and the server still boots.
- **ANTE engine tools (`server/ante.py`).** `ante.status` / `ante.indicators` / `ante.cycles` are read-only, from `paper.log` (the engine's `[ARDEN]` lines for price/RSI/MACD/action/conf/position and `[EXECUTED]` lines, tailed for recent cycles) plus the `alpaca.*` tools for equity/cash, positions, and open orders. `ante.propose` is approval-gated and validates the proposal against the ANTE invariants FIRST (never sell at a loss, one position per symbol, take-profits move only by his word, position-size cap ≤25% of paper equity) — a failing proposal is refused before the card is shown. On approval it WRITES THE PROPOSAL AS A FILE in `.arden/proposals/`; it does NOT hot-patch `main_pro.py` and does NOT apply changes to the engine (no config-reload path exists yet). Explicitly NOT built: `ante.order`, `ante.cancel`, `ante.transfer`, or any money-moving tool.
- **Read-aloud button.** Every finished assistant message gets a "🔊 Read aloud" button under the text, speaking that reply in her Piper/Irina voice through the existing `/api/voice/speak` path. It works for text replies too, on demand — the old rule "she speaks only when asked by voice" is now: voice-asked turns speak (as before) AND any message speaks when he presses its button. The button forces the speak even when the speaker toggle is off.
- **Russian with English (briefing §28).** She may speak Russian freely, but must ALWAYS include the English explanation alongside her Russian, in the same reply, so he can learn. Briefing §26 (Alpaca) and §27 (ante.*) describe the new tools; §28 is the language rule. Context is now 11,434 words.
- **Architecture review path.** No snapshot script: her workspace is wide (`~/Z`), so she reads `~/Z/ANTE` directly, checks the paper account/positions through the `alpaca.*` tools, and writes `ante-architecture-review.md` via normal `workspace.write` (approval card).
- **Same character, same gates, same 900 s Ollama timeout.** Character SVG byte-identical to v2.5 (md5 `2bf9c393e3799d8955e3c5ab446e416d`). Catalog is now 101 Python · 62 JS · 4 Gmail · 4 Colony · 6 n8n · 1 Web · 47 Alpaca · 4 ANTE · 229 total · 87 offered. Registry is 71 tools (20 + 47 alpaca + 4 ante).

### Install v2.6 (on the Fedora laptop)

1. **uv** (for the MCP child — `uvx alpaca-mcp-server`):

```bash
uv --version
```

If missing:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

then open a fresh terminal (or `source ~/.local/bin/env`) and re-check `uv --version`.

2. **Store the paper key** (read from `~/Z/ANTE/.env`, never pasted in chat):

```bash
python3.11 -c "import json,os;from pathlib import Path;e=dict((l.split('=',1)[0].strip(),l.split('=',1)[1].strip().strip('\"').strip(\"'\")) for l in Path('~/Z/ANTE/.env').expanduser().read_text().splitlines() if '=' in l and not l.strip().startswith('#'));p=Path.home()/'.arden_runtime';p.mkdir(exist_ok=True);f=p/'alpaca_paper_key.json';f.write_text(json.dumps({'api_key':e['ALPACA_PAPER_API_KEY'],'secret_key':e['ALPACA_PAPER_SECRET_KEY']}));os.chmod(f,0o600);print('stored',f)"
```

(If it says `KeyError`, the `.env` names differ — check `grep ALPACA ~/Z/ANTE/.env` and adjust the two names.)

3. **Unzip, venv, launch:**

```bash
cd ~/workspace
unzip arden-ui-v2.6.zip
cd arden-ui-v2.6
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
```

4. **Verify:** the banner reads `Arden v2.6.0 listening`; `/health` shows catalog 229 total / 87 offered and `alpaca` configured; Groq connected; then ask her `/alpaca:get_account_info` — the paper balance should read $1,500.

## v2.5 — read-only web fetch (2026-11-26)

One new tool, closing the first gap from the skills-parity
inventory (2026-11-20): Arden can look a page up herself.
Design: `~/workspace/arden-colony/web-fetch-skill.md`.

- **web.fetch.** One public page, GET only, returned as readable
  text. HTML is stripped (scripts, styles, comments removed);
  JSON and plain text come back as-is. No cookies, no auth, no
  credentials of any kind ever attached; a URL carrying userinfo
  is refused. Read-only, so no approval — like `gmail.read`.
- **SSRF guard (the safety core).** http/https only. `localhost`,
  private, loopback, link-local, unique-local, CGNAT, and
  multicast destinations are refused — including a DNS name that
  *resolves* to one of them. A hostname that cannot be resolved
  is refused too. Her own server and Ollama cannot be reached
  through this tool. Every redirect target is re-checked before
  it is followed; max 3 redirects.
- **Limits.** 30 s timeout; 200 KB body cap (truncated past that,
  said so in the result). Text content types only (`text/html`,
  `text/plain`, `application/json`, `text/markdown`, plus `+json`/
  `+xml` text variants — `image/svg+xml` and other image types
  refused); a missing content type is refused. HTTP 4xx/5xx is
  reported as an error, not a crash. Response headers are never
  returned.
- **Stdlib urllib only — no new dependency.** Same character,
  same gates, same 900 s Ollama timeout. Briefing §25 in
  ARDEN_CONTEXT.md — when to fetch, when not to.

## v2.4 — Groq cloud fallback + n8n automation (2026-11-24)

Two features in one build. Same character, same gates — new
capabilities (designs: `~/workspace/arden-colony/cloud-fallback-groq.md`
and `~/workspace/arden-colony/n8n-skill.md`, building on the v2.3
self-teach skill):

- **Groq cloud fallback.** A second brain to borrow: Groq's
  `openai/gpt-oss-120b` (heavy reasoning) and `openai/gpt-oss-20b`
  (light/fast), OpenAI-compatible API, stdlib urllib only — no new
  dependencies. **Local 32b is the default, always.** The cloud is
  only for turns flagged heavy: the user asks for it in so many
  words ("use the cloud", "ask Groq") or picks the cloud model in
  the UI. Never automatic for routine turns.
- **Budget ledger.** A new SQLite table `cloud_usage` (date,
  provider, model, requests, tokens_in, tokens_out) plus daily
  caps. Before every cloud call the ledger is checked: at
  200,000 tokens/day or 1,000 requests/day the call is refused
  gracefully — said plainly, local 32b answers instead. On a 429
  from Groq, back off and fall back to local for the rest of the
  turn; the 429 is recorded. The free tier refills **daily**, not
  monthly (30/min, 1,000/day, 200K tokens/day, no card).
- **Privacy.** A cloud call sends a **trimmed system prompt**
  (role + task only) and the turn's user messages — never the full
  ARDEN_CONTEXT.md briefing, never credentials, keys, codes, or
  `.env` content. The key (`GROQ_API_KEY` env var or
  `~/.arden_runtime/groq_api_key.json`) lives outside the
  workspace and the repo, never in chat, never in logs. No key →
  cloud reports "not connected" and local continues.
- **`/health` reports today's cloud usage and remaining budget.**
  Briefing §22 in ARDEN_CONTEXT.md — when to use the cloud,
  budget rules, the privacy boundary.
- **n8n connection.** n8n is the automation substrate — a workflow
  server on the same machine (default http://localhost:5678).
  `n8n.trigger` POSTs a JSON payload to a **named** webhook (names
  map to URLs in `~/.arden_runtime/n8n_hooks.json`, so a raw URL
  never appears in chat, the briefing, or a plan file;
  approval-gated, like gmail.send). `n8n.list` and `n8n.status`
  are read-only. `n8n.activate` / `n8n.deactivate` publish or
  pause a workflow (approval-gated). `n8n.create` creates a
  workflow from a JSON definition (approval-gated, definition
  shown on the card first). The API key (n8n Settings → n8n API)
  lives in `~/.arden_runtime/n8n_api_key.json` (env override);
  no key → the manage tools report "not configured", the trigger
  still works. Hook URLs must be localhost. Briefing §24 in
  ARDEN_CONTEXT.md. Localhost-only by design — no public
  exposure, no reverse proxy, no tunnel.
- **Briefing §21** (the Sora email bridge, live since 2026-11-24:
  redacted@example.com) and **§23 reserved for Zapier** (designed,
  not built — O.G. chose n8n).
- New catalog layer counts: 101 Python · 62 JS · 4 Gmail ·
  4 Colony · 6 n8n · 177 total · 35 offered; registry now 19 tools.

## v2.3 — Self-teach: quantify + recursive learn (2026-11-24)

Arden grows new skills. Same character, same gates — new
capabilities (full design:
`~/workspace/arden-colony/self-teach-skill.md`, building on the
v2.2 colony design in `~/workspace/arden-colony/DESIGN.md`):

- **`colony.quantify`.** Break any goal into a measurable task
  tree: a plan file under `.arden/plans/<slug>.json` — subtasks
  with done-criteria, each with a status and evidence. Progress
  is a number (done/total). Create, update (matches keep their
  status and evidence), mark done/blocked with evidence, or
  report progress % and the next subtask. Plans are Arden's
  internal bookkeeping (like the trail ledger), so quantify
  needs no approval.
- **`colony.learn`.** Teach herself a missing capability: start
  (name the gap), draft (the skill as steps of existing tools),
  test (read-only steps run for real, write steps validated
  only), register (only after the test passes), use (run the
  recipe; write steps are held for approval and performed
  through workspace.write, so the card appears as usual). A
  skill is a *recipe* of existing registry tools — the model
  never writes new code and nothing is ever exec'd. Bounds:
  recursion depth cap 2, attempt cap 3 per skill, one new skill
  gap per heartbeat cycle. A failed learn becomes a blocker
  (record + plan subtask + trail), never a loop. A self-taught
  skill can never be a trading, shell, MCP, or credential tool;
  it cannot touch `.env`/credential-named files or widen the
  workspace.
- **Heartbeat re-quantifies each cycle.** Before the model turn,
  the active plan's progress is recomputed from its stored
  subtask statuses and written into the cycle prompt, with the
  next subtask and whether it needs a skill. If it is blocked
  on a missing skill, the cycle runs one learn step. The cycle
  note carries the plan summary.
- **Briefing §20 in ARDEN_CONTEXT.md** — the loop
  (QUANTIFY → PICK → DO-or-LEARN → VERIFY → RECORD →
  RE-QUANTIFY) and the hard bounds, in her voice.
- New catalog layer counts: 101 Python · 62 JS · 4 Gmail ·
  4 Colony · 171 total · 29 offered; registry now 13 tools.

## v2.2 — Colony: heartbeat, spawner, pheromone trails (2026-11-24)

Arden becomes the colony lead for Rift Trivium. Same character, same
gates — new capabilities (full design: `~/workspace/arden-colony/DESIGN.md`):

- **Heartbeat (30 min, `ARDEN_HEARTBEAT_MINUTES` to change it).** A
  background thread inside the server: each cycle it reads the
  pheromone trails, inventories the project folders, picks ONE
  focused job, does it or spawns a specialist, leaves a trail
  marker, and writes a cycle note to the state DB. It never runs
  while a chat turn is active, and only while the server is up.
  On/off switch in the UI header (💓 heartbeat) and
  `GET`/`POST /api/heartbeat`. Inventory roots via
  `ARDEN_HEARTBEAT_ROOTS` (colon-separated, default the workspace
  root; roots outside the workspace are refused).
- **`colony.spawn`.** Spawn a specialist child agent from a brief
  (goal, tools, scope, done-criteria). The child runs one focused
  job through the SAME registry, policy/approval gate, and
  workspace confinement as Arden — its writes raise the same
  approval card. Max depth 1: a child cannot spawn. Specialists
  run one at a time (the 32b on CPU is slow).
- **`colony.trail`.** Pheromone ledger under `.arden/trails/`: leave,
  read (strongest first), or refresh a marker. Strength halves
  every 24h unless refreshed. Markers are Arden's internal
  bookkeeping (like task_events) and can never address any other
  path. New catalog layer "colony": 101 Python · 62 JS · 4 Gmail ·
  2 Colony · 169 total · 27 offered; registry now 11 tools.
- **Rift Trivium briefing (§19 in ARDEN_CONTEXT.md).** The canon she
  leads from, plus her colony-lead role and the five specialist
  briefs (game-lead/writer, art, web-keeper, trade-watch, research).
- **Ollama timeout baked in at 900 s** (was 180 s in the transport;
  the v2.1 laptop install needed a manual sed for the same fix).
  A cold 32b takes longer than three minutes to say its first word.
- **The v2.1 silent-film look is unchanged**, and the gates are
  unchanged: approval for every write, no live trading by any
  agent, workspace confinement, no credentials.

**Tests:** 100/100 pass (82 v2.1 + 18 new: trails, spawn, heartbeat,
timeout, catalog, slash). See "Tests" below.

## v2.1 — Original 1920s Russian silent-film Librarian (2026-11-20)

A character restyle only — no tool, auth, or behavior changes from
v1.9 (same catalog: 101 Python · 62 JS · 4 Gmail · 25 offered ·
167 total):

- **An original character, not a likeness.** Arden is now a human
  woman in 1920s Russian silent-film style: sepia/monochrome
  palette, film grain, and a vignette, like an old film still.
  Not modeled on any film, actress, or copyrighted character.
- **Period pieces.** A big stylish black hat (wide tilted brim,
  crown, band, feather, hat pin), a finger-wave bob, round
  gold-wire spectacles, and a tasteful high-necked black evening
  gown — full-length in design, the portrait frame shows the
  bodice — with a small gold ZAM monogram brooch at the neckline.
- **The long holder.** A cigarette in an extremely long holder,
  held at her side in a gloved hand, angled up and out, with a
  small ember and a thin smoke wisp. A prop, not a statement.
- **Still the Librarian.** The leather-bound book stays at her
  side; her Russian-accented voice (Piper ru_RU-irina-medium) is
  unchanged. Classy and professional only — not glamorous, not
  pin-up.
- **Gone with the moogle.** The hoodie, lavender fur, antenna and
  pom, bat wings, cat-eye sunglasses, red lipstick, and the "O.G."
  / "interwebs" script face tattoos are all gone — the tattoos do
  not fit the period styling. Makeup is now muted rose lips and a
  soft blush. All five state animations, same sizes (104px /
  88px / 72px), same crisp 128×128 grid.

**Tests:** 82/82 pass (character tests renamed to v2.1; health
reports v2.1.0 with unchanged catalog). See "Tests" below.

## v1.9 — Hood back up, no ears, no hand (2026-11-19)

A character restyle only — no tool, auth, or behavior changes from
v1.8 (same 9 tools, same catalog: 101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total):

- **Hood back up.** The black ZAM hoodie is worn with the hood
  raised over her head again, as in v1.6/v1.7: the crown frames
  her face, front panels at the sides, fold lines for depth. The
  pink **ZAM** text on the chest stays fully visible.
- **No ears.** The moogle ears are gone entirely — no pointed
  ears, no droopy ears, nothing where they were. Her head reads
  as a clean round furry head with the red pom on her antenna
  (poking out of the hood crown), chestnut hair framing the face,
  gold star hair clip still in place.
- **No hand.** The visible hand is gone, and the ANTE tattoo went
  away with it (it lived on the hand). The little blue book sits
  at her side again on its own, as it did before the hand was
  added — the hand had lost the naturalness of the original.
- **Everything else untouched.** Lavender fur, red lipstick,
  cat-eye sunglasses, the "O.G." and "interwebs" script tattoos,
  red bat wings, all five state animations, same sizes (104px /
  88px / 72px), same crisp 128×128 grid.

**Tests:** 82/82 pass (83 v1.8 − 1 deleted ANTE-hand test; hood
tests renamed to v1.9; health reports v1.9.0 with unchanged
catalog). See "Tests" below.

## v1.8 — Hood down (2026-11-18)

A character restyle only — no tool, auth, or behavior changes from
v1.7 (same 9 tools, same catalog: 101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total):

- **Hood down.** The black ZAM hoodie is worn with the hood down
  again — it rests behind her neck and on her shoulders as a
  bunched roll with a folded rim, flanking the chin and sitting
  over the back hair. Her head, droopy ears, and chestnut hair
  are fully uncovered. The pink **ZAM** text on the chest stays
  visible.
- **Ears and hair, free.** Her droopy ears flop freely from her
  head — drawn before the head in the SVG so their bases tuck
  behind it instead of floating. The chestnut hair flows past
  her shoulders, front strands framing the face down past the
  chin, gold star hair clip still in place. The red pom on her
  antenna stays, now connected to the top of her head.
- **Everything else untouched.** Lavender fur, red lipstick,
  cat-eye sunglasses, the "O.G." and "interwebs" script tattoos,
  the ANTE hand tattoo with the book, red bat wings, all five
  state animations, same sizes (104px / 88px / 72px), same crisp
  128×128 grid.

**Tests:** 83/83 pass (82 v1.7 + 1 new: v1.8 hood-down visibility;
hood tests renamed to v1.8; health reports v1.8.0 with unchanged
catalog). See "Tests" below.

## v1.7 — O.G. face tats + ANTE hand tat (2026-11-18)

A character detail only — no tool, auth, or behavior changes from
v1.6 (same 9 tools, same catalog: 101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total):

- **O.G. face tats, in classy cursive.** Dark ink (`#262633`)
  script lettering on her lavender cheeks, always on in every
  state: **"O.G."** under her left eye, **"interwebs"** under her
  right eye. "interwebs" is nine letters on one cheek, so it is
  set small in a compact script and pinned to the cheek width
  with `textLength` — it reads as flowing cursive at 104px and
  stays a legible script line at that size (at the 72px narrow
  size it is a small script mark, as expected for nine letters on
  one cheek). The sunglasses and lipstick were not moved to make
  room; the right cheek's blush was dropped instead, since the
  script is that cheek's decoration now. Her face is widened a
  touch (rx 30) so the cheeks have room.
- **ANTE on her hand.** Her hand now grips the little blue book
  from below-right — back of the hand facing out, three
  fingertips curling over the book's front, one wrapping its
  right edge, a thumb nub on the palm's left side — with
  **"ANTE"** tattooed across it in small clean bold capitals.
  The hand meets the hoodie body's left edge directly. The book
  is still there, its top and spine visible above the hand.

**Tests:** 82/82 pass (80 v1.6 + 2 new: v1.7 script tattoos,
ANTE hand tattoo; health reports v1.7.0 with unchanged catalog).
See "Tests" below.

## v1.6 — Hood up, droopy ears, lavender fur, red lipstick, cat-eye shades (2026-11-18)

A character restyle only — no tool, auth, or behavior changes from
v1.5 (same 9 tools, same catalog: 101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total):

- **Hood up.** The black ZAM hoodie is worn with the hood up over
  her head — a crown with fold lines framing her face, front
  panels at the sides. The pink **ZAM** text on the chest stays
  visible.
- **Droopy ears.** Her moogle ears now flop down softly from
  under the hood edges, relaxed and a bit sleepy-cute. The red
  pom on her antenna stays.
- **Light lavender fur.** White/cream fur replaced with light
  lavender throughout (`#cdbcf0`, deeper `#b7a3e6` shading,
  `#a98fd8` inner ears) — still readable at 104px and at the
  72px narrow size.
- **Red lipstick.** A clear fashionable red mouth (`#d21f3c`
  with a darker outline and a shine tick) — she is wearing
  lipstick, and it reads at both sizes.
- **Cat-eye sunglasses — not Sora's.** Sora wears round glasses;
  Arden gets elegant cat-eye shades: thin gold frames, dark
  tinted lenses, upswept outer corners, with a lens shine. They
  stay on in all five states. The glasses sit inside the
  `.char-eyes` group, so the blink animation squashes eyes and
  lenses together and still reads.
- **Still her.** Chestnut hair escapes from under the hood
  (strands at the face sides, a lock on the forehead, gold star
  hair clip), gold star-map motifs, the small blue book, red bat
  wings, all five state animations, same sizes (104px / 88px /
  72px), same crisp 128×128 grid.

**Tests:** 80/80 pass (78 v1.5 + 2 new: v1.6 glam details,
hood-and-ears markers; health reports v1.6.0 with unchanged
catalog). See "Tests" below.

## v1.5 — Arden is a moogle in the ZAM hoodie, twice as big (2026-11-18)

A character change only — no tool, auth, or behavior changes from
v1.4 (same 9 tools, same catalog: 101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total):

- **Bigger and clearer.** The character block is now **104px** (2x
  the v1.2 52px), redrawn on a 128×128 pixel grid rather than
  scaled up from the old 64×64 art, so she stays crisp. It steps
  down to 88px under a 900px window and 72px under 700px, so the
  chat layout still fits on a narrow window.
- **Arden is a moogle now** — like Sora's avatar: white fur, tall
  pointed ears, the red pom on her antenna, small red wings. She
  stays female and stays the Timeless Librarian in character: long
  chestnut hair (back hair flowing past the shoulders, front
  strands framing the face, gold star hair clip), star-map motifs
  on the hoodie, and a small book at her side.
- **Same hoodie as Sora.** The black hooded sweater with pink
  **ZAM** text (white outline), kangaroo pocket, and ribbed hem —
  the ZAM sweater from Sora's avatar.
- **All states still work** at the new size: idle (bob + blink),
  listening (glow + brighter hoodie), thinking (floating gold
  star + sway), speaking (mouth moves + sound waves), approval
  (gold ring). Same class names (`st-idle` / `st-listening` /
  `st-thinking` / `st-speaking` / `st-approval`), same JS driver.

**Tests:** 78/78 pass (76 v1.4 + 2 new: moogle size/states/markers,
health reports v1.5.0 with unchanged catalog). See "Tests" below.

## v1.4 — Gmail: search, read, draft, and send-with-approval (2026-11-18)

Four new tools, all Gmail API over OAuth2, stdlib only (no
google-api-python-client — the laptop install stays fastapi +
uvicorn):

- **`gmail.search`** (read-only) — search the inbox by query; returns
  id, from, subject, date, snippet per match.
- **`gmail.read`** (read-only) — full message by id: headers, body
  (text/plain preferred, HTML converted when that is all there is),
  attachment names listed, never downloaded.
- **`gmail.draft`** (no approval) — creates a draft in the mailbox
  and sends nothing. No approval by design: the draft is visible in
  Gmail and deletable there.
- **`gmail.send`** (one-time approval, exactly like `workspace.write`)
  — the approval card shows the FULL recipient / subject / body
  (rendered plain in the UI, not as a diff), the fingerprint covers
  the exact message, TTL 300 s, deny-by-default. Never auto-sends.

**Auth.** The OAuth token lives outside the workspace and outside the
repo: `~/.arden_runtime/gmail_token.json` (env
`ARDEN_GMAIL_TOKEN_PATH` overrides), minted once by
`gmail_setup.py` (loopback consent flow — see `GMAIL_SETUP.md` for
the click-by-click: Cloud project → Gmail API → consent screen →
Desktop OAuth client → run the script → sign in → restart). Scope is
`gmail.modify`. The token refreshes itself; `/health` reports a
`gmail` block (`configured` / `authenticated` / `email`) that degrades
cleanly when unconnected, like voice. The token file is never readable
through `workspace.read` / `workspace.search` / `workspace.list` —
`workspace.py` rejects any `gmail_token` / `client_secret` /
`*_token.json` name, and the file is outside the workspace root
anyway. No password, no app password, no credential in the repo.

**Catalog.** Served counts are now **101 Python · 62 JS · 4 Gmail ·
25 offered · 167 total**. The 163 reviewed entries are untouched
(`catalog_review.json` is never edited); the 4 Gmail entries are
defined in code (`server/catalog.py`, `GMAIL_ENTRIES`). Slash forms:
`/gmail:search <query>`, `/gmail:read <id>`,
`/gmail:draft <to> | <subject> | <body>`,
`/gmail:send <to> | <subject> | <body>` (still raises the card).

**Tests:** 76/76 pass (62 v1.3 + 14 new: send-gate, send-once,
draft-no-approval-no-send, read-only-no-approval, not-configured
clean error, token files rejected by the read gate, send approval
preview, preview truncation, client search/read parsing, HTML-only
conversion, 401 refresh, slash search + send-deny, API gmail status,
UI v1.4 marker). See "Tests" below.

## v1.3 — per-model Ollama routing + Arden knows the full picture (2026-11-17)

Two features, both fully local:

**Per-model routing.** The 7b router and the 32b multi-step model can
now point at different Ollama servers, via `OLLAMA_BASE_URL_7B` and
`OLLAMA_BASE_URL_32B` — each falls back to the shared
`OLLAMA_BASE_URL`, which falls back to `http://127.0.0.1:11434`.
Defaults stay local-only; no remote host is hardcoded. The intended
setup — 7b on the Mac (small enough for its 8 GB), 32b on the Fedora
laptop (the 19 GB model needs the laptop's memory):

```bash
OLLAMA_BASE_URL_7B=http://[REDACTED-IP]:11434 \
OLLAMA_BASE_URL_32B=http://127.0.0.1:11434 \
.venv/bin/python server.py
```

If a per-model backend is unreachable at call time (a sleeping Mac),
the loop falls back to the default/local backend for that call, logs
a `model_backend_fallback` event naming both hosts, and continues —
the turn only fails if both backends are down, with the error naming
the host that failed. `/health` now reports per-model reachability
(`ollama_7b` / `ollama_32b`, each with status + host) and
`/status` (`runtime.status`) shows which backend each model is on.
The 7b→32b escalation path uses the 32b backend, as before.

**Arden is educated.** `ARDEN_CONTEXT.md` in the project root is a
~5,000-word briefing — who O.G. Interwebs is, Madisen and ZAM, Lupa,
Sora-san and Rowan, what Arden herself is (Autonomous Reasoning
Developmental Emerging Network; the Timeless Librarian; the Russian
woman's voice), ANTE and its mission, the Logos and omega
civilizations, Operation Zero Friction, the trading engine's standing
rules, flash loans and the BackRunMe searcher, the tool stack, Rift
Trivium, the Liminal Atelier shop, the audit's findings, and her
standing rules — ending in an "Open threads" list of what is still
pending. The server loads it once at startup and appends it to the
system prompt for both the 7b and 32b turns. **It is human-editable:
edit the file and restart the server to update what Arden knows.**
`/health` reports `context_loaded` (bool) + `context_words`, so a
missing or empty file is visible, not silent — the server still
boots and runs on the bare system prompt. The file holds no
credentials, no `.env` content, no SSN or birth date, no codes; it
states that credential rotation is pending and never the values.

**Tests:** 62/62 pass (51 v1.2 + 11 new: per-model routing incl.
fallback, config precedence, context loading + system-prompt
capture, /health backends + context), verified from a fresh
extraction. See "Tests" below.

## v1.2 — push-to-talk voice + animated Arden (2026-11-17)

Two features, both fully local:

**Voice.** Hold SPACE (anywhere except a text field) or hold the 🎙
button to talk; release to send. The browser records with
MediaRecorder (webm/opus) and POSTs the audio to `POST /api/voice`,
where faster-whisper transcribes it on this machine — no cloud STT,
no Web Speech API. The transcript is then sent through the exact same
`/api/chat` flow as typed text, so a voice-asked write raises the same
approval card and nothing executes without approval. After a
voice-asked turn finishes, Piper synthesizes the reply locally and the
browser plays it (speaker toggle in the header, on by default; replies
are trimmed to ~500 spoken chars, full text stays in chat). Typed
questions get text-only replies.

**Arden's voice.** Arden is a Russian woman with a very thick accent.
The TTS picker prefers `ru_RU-irina-medium` — a Russian Piper voice
reading English, which is how the thick accent happens. English
pronunciation through it will be imperfect (the model was trained on
Russian phonemes); that is expected, not a bug. If no Russian female
voice is installed it falls back to a feminine English voice
(amy/lessac/libby/jenny/…), then any Russian voice, then any voice.
The choice is config, not hardcoded: `ARDEN_TTS_VOICE` names the
preferred voice (default `ru_RU-irina-medium`), `ARDEN_PIPER_MODEL`
pins an exact `.onnx` path and wins. `GET /api/voice/status` reports
which voice file was actually picked (`tts_model`).

**Getting the irina voice** (one-time, on the laptop — the server
never downloads anything itself). The voice is ~60 MB from the Piper
voices release (verified 2026-11-17: `ru_RU-irina-medium.onnx`
63,201,294 bytes + `ru_RU-irina-medium.onnx.json`):

```bash
mkdir -p ~/piper-voices
cd ~/piper-voices
curl -L -o ru_RU-irina-medium.onnx \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx
curl -L -o ru_RU-irina-medium.onnx.json \
  https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx.json
```

Both files are needed (Piper reads the `.onnx.json` config next to
the model). Restart the server after; `/api/voice/status` should show
`tts: true` and the irina path. If the Russian voice ever turns out
unusable, set `ARDEN_TTS_VOICE=en_US-amy-medium` (or any feminine
English voice you have) — the build does not fail over it.

**Installing the engines** (also one-time, on the laptop):

```bash
.venv/bin/pip install faster-whisper piper-tts
```

faster-whisper also needs its model on disk — Talkernal already has
it (default `base`, override with `ARDEN_WHISPER_MODEL`). Without
either package the server still boots and serves chat/approvals
normally; the voice endpoints answer 503 `voice_unavailable` and the
UI disables the mic with a clear message.

**Animated Arden.** The Timeless Librarian from Rift Trivium canon —
since v1.5 rendered as a moogle in the same black ZAM hoodie as
Sora's avatar (light lavender fur, no ears, hood up, red pom,
small red wings, long chestnut hair, star-map motifs, a small book
at her side, cat-eye sunglasses, red lipstick, "O.G." and
"interwebs" script face tattoos), 16-bit/pixel flavor —
as one inline SVG block in the header (`static/arden.html`, marked
`ARDEN CHARACTER`), shown at 104px. She has five states driven by CSS classes on
`#arden-char`, wired to real UI events: idle (gentle bob + blink),
listening (glow/pulse while recording), thinking (sway + star while
the model generates), speaking (mouth + waveform while TTS plays),
awaiting-approval (amber ring + lean when a card is pending). To give
her a different look, replace only that one SVG block — the state
logic never needs touching. No new runtime dependencies, no assets,
no network.

**Tests:** 51/51 pass (43 v1.1 + 8 new voice tests), verified from a
fresh extraction, including with faster-whisper/Piper NOT installed
(the degradation path). See "Tests" below.

## v1.1 — text-JSON tool-call fallback (2026-11-17)

Live laptop test found it: the abliterate 32b emits tool calls as raw
JSON text in its message content instead of Ollama-native
`tool_calls`, so the v1 loop saw zero calls, created no approval, and
no card ever appeared (`curl /api/approvals` → `{"pending":[]}`).
v1.1 recognizes such calls from the message text (bare JSON, ```json
fenced blocks, or a list of calls) and runs them through the exact
same path as native calls — 7b escalation, round-5 read-only rule,
approval gate, confinement. Only the five v1 registry tools are
accepted; unknown names and malformed JSON are ignored silently.
The system prompt now also tells the model to use native tool calls
and never to ask for confirmation in words — a chat "yes please"
became a new turn instead of resuming the write. 43/43 tests pass
(38 v1 + 5 new regression tests), verified from a fresh extraction.

A fully local, private agentic assistant in the browser: chat with Arden,
let it read/search your workspace, and let it write files only with your
explicit approval — after showing you the diff. Nothing leaves the machine.
No live funds, no trading, no shell, no network publish in v1.

Built from `SPEC.md` (planner spine `backups/arden_runtime/` + live
dispatcher loop semantics + arden-v2 scaffold patterns + the workspace
contract's approval model). Clean reimplementation — **no file from the
ANTE tree is imported**. The audit's small fixes are fixed here by
design, not patched into the old copies.

## Run it (on the Fedora laptop)

```bash
cd ~/workspace/arden-ui-v1
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Ollama must be running on port 11434 with both models pulled:

```bash
ollama pull huihui_ai/qwen2.5-coder-abliterate:32b
ollama pull qwen2.5-coder:7b
curl -s http://127.0.0.1:11434/api/tags   # should list both models
```

Then:

```bash
python3.11 server.py
```

Open http://127.0.0.1:8765 — localhost only, never `0.0.0.0`.

By default the workspace is `./workspace/` under this project directory.
Point it elsewhere with `ARDEN_WORKSPACE` (the planner's
`ARDEN_WORKSPACE_ROOT` is accepted as a fallback alias):

```bash
ARDEN_WORKSPACE=~/some-scratch-dir python3.11 server.py
```

State (SQLite) lives in `<workspace>/.arden_runtime/arden_runtime.sqlite3`.

## What v1 covers

- **Chat loop** (`POST /api/chat`, SSE): Ollama native tool calling,
  max 5 model calls per turn. Auto-routing: 7b (`qwen2.5-coder:7b`) for
  short/simple turns, 32b (`huihui_ai/qwen2.5-coder-abliterate:32b`) for
  anything naming a file, code, the workspace, or a multi-step task.
  A tool call from the 7b escalates the turn to 32b once; the 7b never
  executes a mutating tool. Round 5 executes read-only tools only — a
  mutating call from round 5 is refused, not executed. v1.3: each
  model has its own Ollama backend (`OLLAMA_BASE_URL_7B` /
  `OLLAMA_BASE_URL_32B`, falling back to `OLLAMA_BASE_URL`, then
  localhost), with fallback to the local backend when a per-model
  backend is unreachable; every turn also carries the
  `ARDEN_CONTEXT.md` briefing in its system prompt.
- **Five tools, and only five**: `workspace.list`, `workspace.read`,
  `workspace.search` (read-only grep), `runtime.status` (read-only),
  `workspace.write` (needs approval).
- **Approval gate**: deny-by-default; every mutating action needs a
  fingerprint-scoped one-time approval (SHA-256 over the exact tool +
  arguments, TTL 300 s, fixed). Approving executes the tool right
  there in the approve call and returns the result; the paused loop
  is woken with the same outcome and continues the turn. Deny ends
  the turn with no retry (no approval-shopping). TTL expiry while a
  loop waits resolves as a deny.
- **Diff before approval**: every write approval carries a unified
  diff computed from the file's current content. The server re-checks
  at approve time that the file hasn't changed since the preview, and
  refuses if it has. Overwrites keep a timestamped `.bak` backup.
- **Workspace confinement**: resolve-then-contain (symlinks followed,
  real containment, no `..` escape, no absolute paths outside the
  root). Protected by pattern: any basename starting with `.env`
  (`.env.new` included — the planner's exact-match list missed it),
  plus `credentials*`, `*secret*`, `*.pem`, `*.key`, `id_rsa*`, and
  anything under `.git` / `.ssh` / `.gnupg` / `.aws` /
  `node_modules` / `__pycache__` / `.arden_runtime`. Credential files
  are never read, even on request.
- **Catalog**: all 163 reviewed commands (101 Python + 62 JS) served
  from `catalog_review.json` at `GET /api/catalog`, plus 4 Gmail tools
  defined in code (`server/catalog.py`); 25 offered in v1.4 (21
  reviewed + 4 Gmail). No `/arden:` entries exist anywhere — they
  are registered nowhere in the audited tree, so v1 offers none.
- **Slash commands**: typing `/help`, `/file:read <path>`,
  `/edit:write <path> <content>`, `/status`, `/logs`, `/system`, etc.
  in chat routes to a real v1 handler instead of the model. Gmail:
  `/gmail:search <query>`, `/gmail:read <id>`,
  `/gmail:draft <to> | <subject> | <body>`,
  `/gmail:send <to> | <subject> | <body>` (the send still raises the
  approval card).
- **Endpoints**: `GET /health` (now also `ollama_7b` / `ollama_32b`
  per-model backends, `context_loaded` / `context_words`, and a
  `gmail` block: configured / authenticated / email),
  `GET /api/health`, `GET /api/catalog`,
  `GET /api/approvals`, `POST /api/chat` (SSE), `POST
  /api/approvals/{id}/approve`, `POST /api/approvals/{id}/deny`,
  `GET /` (the UI), `/static`. Voice (v1.2): `GET /api/voice/status`,
  `POST /api/voice` (raw audio body → transcript), `POST
  /api/voice/speak` (JSON text → WAV audio).

## The one exposed flip

`catalog_review.json` is kept as the reviewed record and is **not**
edited. One entry is flipped in a runtime overlay
(`server/catalog.py`, `EXPOSED_OVERLAY`):

- **`/services` → exposed: false.** It lists registered infrastructure
  services from `core.launcher_utils`, which does not exist in v1;
  v1 has no services to list, so it is not offered and has no handler.
  Served counts are therefore **101 Python · 62 JS · 4 Gmail ·
  25 offered · 167 total** (163 reviewed + 4 Gmail tools defined in
  code, minus the one flip).

Every other exposed entry maps to a real v1 handler (the nine registry
tools, the catalog lookup, or an inline info handler); the test suite
asserts this for all 25.

## Intentionally NOT in v1.4

- **No shell execution, no process control, no trading execution,
  no deploys, no `/env` tool, no dynamic code creation, no MCP
  servers or clients at all.** The one deliberate exception to the
  old "zero external_side_effect" rule is Gmail (v1.4): `gmail.send`
  is `external_side_effect` but approval-gated exactly like a file
  write, and `gmail.draft` is `external_side_effect` without
  approval — it only creates a draft in the user's own mailbox and
  sends nothing. Everything else in that class stays unwired
  (`host.command`, JS `shell:exec`, `python-exec` / `process-tools`
  MCP servers, `trading.order`, `alpaca:start-trader`).
- No `/arden:` commands, no `/setup`, no Tailscale/phone
  access, no auth (localhost-only is the boundary; add a token before
  ever exposing it).
- No secrets anywhere: v1 reads no `.env` file, stores no credential,
  and no credential value from the audited trees appears in code,
  docs, or test data (test values are clearly fake).

## Horizon (later, separate tasks)

- ANTE bridge live (the five `ante.command.*` tools, once the legacy
  registry is importable and reviewed).
- Tailscale phone access (with a token first — never before).
- Full `/arden:` wiring (the engine exists in backups; the wiring
  does not — needs its own review).
- `workspace.patch` (the v1 write flow covers create/overwrite).

## ⚠️ Port 8765 has three claimants

A live `local_agent/ui_server.py` in the ANTE tree also binds
**`0.0.0.0:8765`** (all interfaces, no auth). **Never run it at the
same time as v1.** v1 binds `127.0.0.1` only. Before starting v1,
confirm nothing else owns the port:

```bash
ss -ltnp | grep 8765
```

## Tests

```bash
.venv/bin/python test_server.py
```

78 tests, no real Ollama needed (the model is stubbed at the
transport layer; the API tests boot a real uvicorn on 127.0.0.1:18765
and drive it with stdlib urllib, including a full SSE chat round with
a write approved through the REST endpoint). The voice tests stub
STT/TTS the same way, so the suite also passes with
faster-whisper/Piper NOT installed. The Gmail tests stub the Gmail
REST transport the same way, so the suite also passes with Gmail
unconnected (no token file, no network). All 76 pass here.

## Live-model verification — PENDING (laptop only)

The stubbed loop passes here, but **native `tool_calls` from the
abliterate 32b tag are unverified on real Ollama**. Do not call the
live loop done until these pass on the laptop:

```bash
# 1. Server up, Ollama up, both models present
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:11434/api/tags

# 2. Read-only turn (should stream tokens + a tool_result, then done)
curl -s -N -X POST http://127.0.0.1:8765/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"list the files in this directory","model":"32b"}'

# 3. Write turn: approve in the UI (diff preview must show), confirm
#    the file is written and a .bak backup exists if it existed before.
curl -s -N -X POST http://127.0.0.1:8765/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"write a file notes/hello.md containing just the line: hello arden","model":"32b"}'
```

If the 32b tag narrates instead of calling tools, or loops the same
call, fall back to plain `qwen2.5-coder:32b` for tool turns
(`ARDEN_LLM_MODEL_32B=qwen2.5-coder:32b python3.11 server.py`) and
record which model actually ran the turn — the SSE stream's first
event names it.

## Layout

```
server.py            # entry point (python3.11 server.py)
ARDEN_CONTEXT.md     # v1.3: Arden's briefing — edit + restart to update
GMAIL_SETUP.md       # v1.4: one-time Gmail connect (Cloud Console + setup script)
gmail_setup.py       # v1.4: loopback OAuth flow — mints ~/.arden_runtime/gmail_token.json
server/
  app.py             # FastAPI factory + routes + approve/deny + SSE chat
  config.py          # RuntimeConfig (ARDEN_WORKSPACE, Ollama, TTL=300)
  context.py         # v1.3: ARDEN_CONTEXT.md loader (clean degradation)
  gmail.py           # v1.4: Gmail REST client (stdlib urllib, OAuth2) + GmailTools
  policy.py          # five risk classes, fingerprint, gate
  registry.py        # ToolRegistry — the single gateway
  store.py           # SQLite: tasks, events, approvals, catalog seed
  workspace.py       # confined file tools + diff preview + .bak
  tools.py           # the twenty v2.5 tools
  colony.py          # v2.2: pheromone ledger, spawner, heartbeat service
  learn.py           # v2.3: plan store, self-teach loop, skill recipes
  cloud.py           # v2.4 Groq client + v2.8 chain: Gemini, then OpenRouter (stdlib urllib) + budget ledger
  n8n.py             # v2.4: n8n client (webhook triggers + REST API) + N8nTools
  webfetch.py        # v2.5: read-only web fetch (GET, SSRF guard, text only) + WebFetchTools
  provider.py        # Ollama client (stdlib urllib, stream, 1 retry)
  voice.py           # v1.2: faster-whisper STT + Piper TTS, both optional
  loop.py            # 5-round loop, 7b/32b routing, approval wait, slash
  catalog.py         # loads catalog_review.json + the /services overlay + Gmail/colony/n8n/web entries
test_server.py       # self-tests (v2.5: 129 carried + new web.fetch tests)
requirements.txt     # fastapi, uvicorn (+ optional faster-whisper, piper-tts)
static/arden.html    # the UI (do not modify unless the API contract changes)
workspace/           # default workspace root (empty until first run)
```

## Hard invariants (verified in tests, stated here)

1. Deny-by-default everywhere; an unregistered tool cannot run.
2. No mutating action without a fingerprint-scoped one-time approval
   (TTL 300 s); approving consumes it exactly once. The one
   deliberate exception is `gmail.draft` (v1.4): it creates a draft
   in the user's own mailbox and sends nothing — no approval, by
   design, and the draft is visible and deletable in Gmail.
3. Diff preview before ANY write approval; the write refuses if the
   file changed since the preview. A send approval shows the FULL
   message (recipient / subject / body) instead of a diff.
4. Workspace confinement incl. symlink escape and the `.env*` pattern
   blocks; the do-not-expose list (SPEC.md §7) is never wired.
5. No secrets, no live funds, no broadcast, no trading execution.
   The Gmail OAuth token lives outside the workspace and the repo and
   is never readable through any workspace tool.

## Provider keys - not included
Provider keys are loaded from ~/.arden_runtime/ at runtime and are NOT included in this release.

© 2026 Zachary Scott Nelson (O.G. Interwebs) / ANTE — MIT. See `LICENSE` and `COPYRIGHT.md`.
