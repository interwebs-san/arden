# Arden Browser UI v1 — Build Spec

**Status:** spec for the server builder. Read-only research; no code written.
**Date:** 2026-11-17.
**Decision (already made, not re-litigated here):** the spine is the
`backups/arden_runtime/` planner (FastAPI + SQLite + typed registry +
policy/approval gate) from the audited ANTE tree, composed with the live
dispatcher's loop semantics, the arden-v2 scaffold's UI patterns, the
workspace contract's approval model, and JS `file-ops.js` confinement.
LM Studio is OUT of scope for v1. No live funds/trading in v1.

**Sources (all read for this spec):**
- `<workspace>/arden-audit/AUDIT.md` (§§P2b.2, P2c, P3.1–P3.10) and the
  part2/part3 sub-reports.
- Planner: `<workspace>/arden-audit/ante-src/ANTE/backups/arden_runtime/`
  (`policy.py`, `registry.py`, `commands.py`, `api.py`, `app.py`, `tools.py`,
  `runtime.py`, `workspace.py`, `models.py`, `config.py`, `provider.py`,
  `store.py`, `ante_bridge.py`, `terminal.py`, `coding_agent.py`,
  `workflows.py`).
- Loop: `bots/lmstudio_dispatcher_unified.py` (`MultiAgentDispatcher.chat()`
  :1191, `FileManager` :732).
- Registries: newer Python `backups/ante/command_registry.py` (101 effective),
  middle `.lsp/…/ante/command_registry.py` (74, the catalog's source), older
  `backups/ante/ante/command_registry.py` (73); JS engine
  `src/arden/core/arden-engine.js` (62) + `src/arden/commands/` (10 modules).
- Workspace contract: `ARDEN_LOCAL_WORKSPACE_CONTRACT.md` (in the ANTE tree).
- Catalog: `ARDEN_COMMAND_CATALOG_AUDIT.json` (136 entries, Aug 2026 snapshot).
- Scaffold: `<workspace>/arden-v2/` (`arden.py`, `arden.html`, `test_arden.py`,
  `ARCHITECTURE.md`, `README.md`).
- Ollama port: `<workspace>/arden-plain-talk-ollama.zip` (extracted to /tmp only).
- JS confinement: `src/arden/commands/file-ops.js` (`resolveSafePath`).

**Companion file:** `catalog_review.json` in this directory — per-command
review of all 163 commands (101 Python + 62 JS). Counts verified by script
(see §9).

---

## 1. Planner architecture summary

### 1.1 What the planner is

`backups/arden_runtime/` is a separate, later-looking runtime (FastAPI,
SQLite, typed registry, policy/approval gate) with **no counterpart in the
live tree** — backups-only, never went live. It is the best-designed agent
loop in the audited tree and the spine for v1. Its own docstring calls it
"P0": read-only by default, deny-by-default for side effects.

Composition root is `app.py:create_runtime()`:
`RuntimeConfig.from_env()` → `RuntimeStore` (SQLite) →
`CapabilityPolicy(store, default_tool_policies())` →
`build_registry(config, store, policy)` → `OpenAICompatibleLocalProvider` →
`ArdenRuntime(store, provider, registry, max_plan_steps)`, then attaches
`command_catalog` (imports legacy sources at startup), `command_memory`,
`workflows`, `personalization`, `coding_agent`, `workflow_runner`,
`integrations`. `api.py:create_app()` wraps it in FastAPI.

**v1 delta (important):** v1 does NOT run `command_catalog.import_legacy_sources()`
at startup against the ANTE tree — the tree is not part of the v1 deployment
and the newer registry cannot be imported as placed (P2-01). Instead v1 seeds
its catalog table from the reviewed `catalog_review.json` shipped in this
directory (static data, not a live import). See §8.6.

### 1.2 Policy gate semantics — exact detail

Source: `policy.py` (59–77 `CapabilityPolicy`, `default_tool_policies()`),
`registry.py` (`ToolRegistry.execute`), `store.py` (`grant_approval`,
`consume_approval`).

**Five policy classes** (`RiskLevel`, `policy.py:13-18` — the same five as the
workspace contract):

| Class | Meaning | Approval |
|---|---|---|
| `read_only` | Reads only; no state change | No |
| `workspace_write` | Creates/mutates files inside the workspace | Yes, one-time |
| `host_execution` | Runs a subprocess / controls a process / loads a model | Yes, one-time |
| `external_side_effect` | Acts outside the machine (push, deploy, post, network publish) | Yes, one-time |
| `financial` | Reads or changes trading state / moves money | Yes, one-time |

**ToolPolicy** (frozen dataclass): `name`, `risk_level`, `description`,
`approval_required: bool`, `enabled_by_default: bool`. The default catalog
has 18 entries (§1.4). A tool with no policy entry cannot be registered:
`ToolRegistry.register()` calls `policy.policy_for(name)` first and raises
`PolicyDenied` for unknown tools; it also raises `ValueError` on a duplicate
name. Deny-by-default holds at registration time, not just at execution.

**Approval lifecycle (the exact sequence the builder must reproduce):**

1. **Gate check — `CapabilityPolicy.require_authorized(task_id, call)`:**
   - `policy_for(tool_name)` — unknown/unregistered tool raises
     `PolicyDenied("unknown or unregistered tool: ...")`.
   - If the policy is `enabled_by_default and not approval_required`
     (i.e. the read-only tools), return the policy immediately — no approval.
   - Otherwise compute the fingerprint (§1.3) and call
     `store.consume_approval(task_id, tool_name, fingerprint, now)`.
   - If a matching granted, unexpired approval exists, it is consumed
     (status flips to `consumed`, `consumed_at` set) and the policy is
     returned — the handler may now run.
   - If not, raise `PolicyDenied("<tool> is <risk> and requires a valid
     one-time approval. Request approval for fingerprint <hex>.")`.
   - The registry turns this into a structured `ToolResult(ok=False,
     error_code="policy_denied", data={"approval_fingerprint": <hex>})` —
     the handler is **never invoked**.
2. **Grant — `CapabilityPolicy.grant_approval(task_id, call, approved_by,
   ttl_seconds=300)`:**
   - Raises `PolicyDenied` if the tool does not require approval
     ("does not require a high-risk approval").
   - Raises `PolicyDenied` if `approved_by` is blank.
   - `expires_at = now(UTC) + max(1, ttl_seconds)` seconds, ISO-8601.
     Default TTL is **300 s**; the planner's HTTP layer caps TTL at 3600 s,
     but **v1 fixes TTL at 300 s with no client override** (contract).
   - Fingerprint is computed, the row is inserted with
     `status='granted'`, and the call returns
     `{approval_id, fingerprint, expires_at, tool_name, risk_level}`.
   - `approval_id` is `uuid4().hex`.
3. **Consume — `RuntimeStore.consume_approval(task_id, tool_name,
   action_fingerprint, now)`:**
   - `SELECT id FROM approvals WHERE task_id=? AND tool_name=? AND
     action_fingerprint=? AND status='granted' AND expires_at > ? ORDER BY
     created_at ASC LIMIT 1` — then `UPDATE approvals SET status='consumed',
     consumed_at=? WHERE id=?`. Returns the id or `None`.
   - **One-time:** a consumed approval can never match again. An expired
     approval (`expires_at <= now`) can never match. A fingerprint for a
     different argument set can never match.
   - Timestamps are TEXT ISO-8601 UTC (`models.utc_now()`); the `expires_at
     > now` comparison is lexicographic on ISO strings, which is correct for
     UTC `…+00:00` values. The builder must keep all timestamps in that
     format and never mix in local time.
4. **Deny / expiry:** the planner has no deny endpoint and no `pending`
   state — grant is proactive (client grants with the full `ToolCall`, then
   invokes). **v1 adds the request-then-approve flow** (§3): when the loop
   hits `policy_denied`, the server creates a `pending` approval record and
   emits `approval_request`; approve moves it to `granted`; deny moves it to
   `denied`; a late approve after `expires_at` is rejected. The store schema
   gains the columns in §3.4. Consumption still happens only at execution
   time inside `require_authorized` — approving must NOT consume, or a
   crash between approve and execute would burn a one-time approval.

**Store schema (relevant tables, `store.py:_initialize`):**

```sql
CREATE TABLE task_runs (
  id TEXT PRIMARY KEY, goal TEXT NOT NULL, status TEXT NOT NULL,
  plan_json TEXT, report TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE task_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
  event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL, FOREIGN KEY (task_id) REFERENCES task_runs(id));
CREATE TABLE approvals (
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, tool_name TEXT NOT NULL,
  action_fingerprint TEXT NOT NULL, approved_by TEXT NOT NULL,
  status TEXT NOT NULL, expires_at TEXT NOT NULL, created_at TEXT NOT NULL,
  consumed_at TEXT, FOREIGN KEY (task_id) REFERENCES task_runs(id));
CREATE UNIQUE INDEX idx_approvals_action
  ON approvals(task_id, tool_name, action_fingerprint, status);
CREATE TABLE command_catalog (
  name TEXT PRIMARY KEY, description TEXT NOT NULL, category TEXT NOT NULL,
  risk_level TEXT NOT NULL, aliases_json TEXT NOT NULL, source TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL);
-- plus command_events, workflows, profile_preferences, interaction_feedback
```

Notes for the builder:
- `approvals.task_id` is a foreign key: **an approval requires an existing
  `task_runs` row**. Every chat turn creates a task row first
  (`TaskRun.new(goal=message)`), and approvals are scoped to that task.
- The unique index on `(task_id, tool_name, action_fingerprint, status)`
  means the server must **look up an existing pending/granted row for the
  same (task, tool, fingerprint) and reuse it** instead of inserting a
  duplicate — re-requesting the same tool call in the same turn must not
  crash on a constraint violation.
- `PRAGMA foreign_keys = ON` per connection; one transaction-scoped
  connection per operation, always closed (`_connect` context manager).
- State dir default is `<workspace>/.arden_runtime/`, DB file
  `arden_runtime.sqlite3` (config §1.5). `.arden_runtime` is itself a
  protected path part (§1.5) — the workspace tools can never read/write it.

### 1.3 Fingerprint algorithm (exact)

`CapabilityPolicy.action_fingerprint(call)` (`policy.py:37-45`):

```python
canonical = json.dumps(
    {"tool": call.tool_name, "arguments": call.arguments},
    ensure_ascii=False, sort_keys=True, separators=(",", ":"))
return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

- The fingerprint covers **the exact tool name and the exact argument
  object** — approval for the exact task and exact argument fingerprint
  (workspace contract). Any change to any argument (including whitespace in
  file content) produces a different fingerprint and needs a new approval.
- `ToolCall` also carries an `idempotency_key` (`uuid4().hex` by default);
  the fingerprint does **not** include it, so the same logical call
  re-issued gets the same fingerprint (which is what lets the loop re-ask
  for the same approval without minting a new one).
- The UI must display the fingerprint (first 12 chars are enough for the
  eye; the API carries the full hex) and the approve call must echo it back
  exactly; the server compares with a constant-time compare and rejects
  mismatches (see §3.3).

### 1.4 Registry shape

`registry.py`: `ToolDefinition` (frozen dataclass: `name`, `description`,
`input_schema` (JSON Schema), `risk_level`, `handler`, `planner_visible=True`)
and `ToolRegistry(policy)`:

- `register(definition)` — policy check + duplicate rejection (§1.2).
- `catalog(planner_visible_only=True, read_only_only=False)` — sorted by
  name; `to_catalog_entry()` returns `{name, description, input_schema,
  risk_level}`.
- `get(tool_name)` → definition or `None`.
- `execute(task_id, call)` — the single gateway; **a handler is never
  invoked until its exact tool call has passed the policy gate**:
  1. Unregistered tool → `ToolResult(ok=False,
     error_code="tool_not_registered")`.
  2. `policy.require_authorized` raises `PolicyDenied` → `ToolResult(
     ok=False, error_code="policy_denied",
     data={"approval_fingerprint": ...})`.
  3. `_validate_object(arguments, input_schema)` — dependency-free
     validator: schema must be `type: object`; required fields present;
     `additionalProperties: False` rejects unknown fields; per-property type
     checks for `string` / `boolean` / `number` / `array` / `object`.
     Failure → `error_code="invalid_arguments"`.
  4. Handler runs; any exception becomes `ToolResult(ok=False,
     error_code="tool_error", message="tool error: <Type>: <msg>")` —
     exceptions never escape into the task loop.
- `ToolResult`: `{ok, tool_name, data, message, error_code}`.
- `ToolCall.from_dict` accepts `tool`/`tool_name` and
  `arguments`/`params` keys; arguments must be an object; tool name required.

**The planner's 18 tools (13 + 5 ANTE-bridge) — documentation of the spine,
NOT the v1 registry** (see §1.6 for what v1 actually registers):

| Tool | Risk | Planner-visible | Notes |
|---|---|---|---|
| `workspace.list` | read_only | yes | list dir, max 200 entries |
| `workspace.read` | read_only | yes | max 64 KiB, binary refused |
| `workspace.search` | read_only | yes | max 100 matches |
| `runtime.status` | read_only | **no** | task status + event count |
| `workspace.write` | workspace_write | no | create/replace file |
| `workspace.patch` | workspace_write | no | `find` must occur exactly once |
| `host.command` | host_execution | no | allowlist (see §1.5) |
| `host.python` | host_execution | no | script must be inside root, `.py` |
| `testing.unittest` | host_execution | no | `tests/` only, pattern-checked |
| `process.inspect` | host_execution | no | needs psutil |
| `process.control` | host_execution | no | start only; stop deferred |
| `trading.portfolio` | financial | no | via `core.trade_executor` adapter |
| `trading.order` | financial | no | paper default; live needs `ARDEN_TRADING_ALLOW_LIVE=1` + `confirmed_live=true` |
| `ante.command.readonly` | read_only | no | legacy bridge |
| `ante.command.workspace` | workspace_write | no | legacy bridge |
| `ante.command.host` | host_execution | no | legacy bridge |
| `ante.command.external` | external_side_effect | no | legacy bridge |
| `ante.command.financial` | financial | no | legacy bridge |

The ANTE bridge (`ante_bridge.py`) dispatches an imported legacy command
**only through the matching risk tool**: it looks the command up in the
imported catalog, and if the catalog's `risk_level` does not equal the
tool's expected risk, it refuses with `error_code="risk_mismatch"`. The
legacy registry is lazy-imported only after the risk class matches
(`_dispatch` falls back to `CommandRegistry().dispatch`).

### 1.5 Workspace confinement + execution hardening (planner)

`workspace.py:WorkspaceTools` — the confinement model v1 adopts:

- `_resolve(raw_path, for_write)`: relative paths join the workspace root;
  absolute paths are used as given; then `.resolve(strict=False)` (this
  resolves symlinks); the resolved path **must** be under one of
  `allowed_read_roots` (via `relative_to`, i.e. real containment, not a
  string prefix) or `ValueError("path escapes the approved workspace
  roots")`; protected paths are rejected for both read and write.
- Protected names: `.env`, `.env.local`, `.env.production`, `.env.staging`,
  `.env.sample`, `.env.template`. Protected parts (any path component):
  `.git`, `.ssh`, `.gnupg`, `node_modules`, `__pycache__`, `.arden_runtime`.
- `_read_text`: binary detection — NUL byte in the first 2048 bytes, or a
  `UnicodeDecodeError`, means "appears binary" and the read is refused.
- `list`: protected entries skipped; entries returned as paths **relative**
  to the matching root; `max_entries` clamped 1–1000 (default 200).
- `search`: walks only safe files (protected dirs pruned from `os.walk`);
  skips files over the read limit; match text truncated to 500 chars.
- `patch`: `find` must occur **exactly once** (`occurrences != 1` →
  `patch_ambiguous`).
- `write`: `parent.mkdir(parents=True, exist_ok=True)`, then `write_text`
  UTF-8. **The planner's `write` has no diff and no backup** — v1 adds
  both (§5.3).

**Gap the builder must close (planner defect, not in the audit):**
`_PROTECTED_NAMES` is an exact-match set, so `.env.new`, `.env.arden-trading`,
`.env.local.bak` and any other `.env*` variant are NOT protected — and the
audited tree really contains `.env.new` with live credentials (P3-04).
v1 must protect by pattern: any basename starting with `.env`, plus
`credentials*`, `*secret*`, `*.pem`, `*.key`, `id_rsa*`, and anything under
`.ssh` / `.aws` / `.gnupg` — i.e. adopt the scaffold's `_is_secret` rule
(§6) in addition to the planner's lists. Never read a credential file into
model context, even on a user request for it.

`tools.py` execution hardening (for the record; v1 does **not** register
these tools, but the patterns are the reference if host execution is ever
added later):
- `host.command`: allowlist from env `ARDEN_HOST_COMMAND_ALLOWLIST`,
  default `python,python3,pytest,git,node,npm,pnpm,ruff`; executable matched
  on basename, lowercased, `.exe` stripped; list-form `subprocess.run`,
  `shell=False`, `cwd=workspace_root`, `stdin=DEVNULL`, timeout clamped
  1–300 s (default 60); stdout/stderr truncated to the last 8000 chars;
  child env is a minimal allowlist (`PATH`, `SYSTEMROOT`, `WINDIR`,
  `COMSPEC`, `HOME`, `USERPROFILE`, `TMP`, `TEMP`, `PYTHONIOENCODING`).
- `host.python`: script resolved inside the root, must be an existing `.py`
  file, then run as `[sys.executable, script, ...args]` through
  `_host_command`.
- `testing.unittest`: pattern must match `[A-Za-z0-9_.?*-]+` with no `..`;
  `tests/` must exist; `python -m unittest discover -s tests -p <pattern>
  -v`, timeout 1–600 s (default 120), output truncated to 12000 chars.
- `process.control`: only processes declared in
  `ARDEN_MANAGED_PROCESS_COMMANDS` (JSON env); `start` only — `stop`
  intentionally returns `ownership_required` ("stop is intentionally
  deferred until process ownership tracking is implemented").
- `trading.order`: `buy`/`sell`, positive amount; live orders additionally
  require env `ARDEN_TRADING_ALLOW_LIVE=1` **and** `confirmed_live=true`;
  paper orders require the executor to report `paper_trading=True`.

`config.py:RuntimeConfig.from_env()` — env knobs (planner names; v1 renames
the workspace one, see §8.5): `ARDEN_WORKSPACE_ROOT` (default: CWD),
`ARDEN_RUNTIME_STATE_DIR` (default `<root>/.arden_runtime`),
`ARDEN_ALLOWED_READ_ROOTS` (default: just the root),
`ARDEN_LLM_BASE_URL` (default `http://127.0.0.1:1234/v1` — **LM Studio;
v1 must override to Ollama, see §8.4**), `ARDEN_LLM_MODEL` (default `""` =
auto-pick first from `/models`), `ARDEN_LLM_TIMEOUT_S` (30),
`ARDEN_MAX_PLAN_STEPS` (6), `ARDEN_MAX_READ_BYTES` (65536, min 1024),
`ARDEN_MAX_SEARCH_RESULTS` (100).

### 1.6 What v1 actually registers

The planner's 18 are the spine's vocabulary. **v1 registers only five
tools** (the brief's v1 executable tool set, §3.5):

| Tool | Risk | Planner-visible | v1 notes |
|---|---|---|---|
| `workspace.list` | read_only | yes | as planner, plus `.env*` pattern protection |
| `workspace.read` | read_only | yes | as planner |
| `workspace.search` | read_only | yes | as planner |
| `runtime.status` | read_only | no | as planner (task lookup only) |
| `workspace.write` | workspace_write | no | as planner **plus** diff preview before approval and `.bak` backup on overwrite (§5.3) |

**v1.4 adds four Gmail tools** (the registry is then nine tools;
`server/gmail.py`, `server/tools.py`):

| Tool | Risk | Planner-visible | v1.4 notes |
|---|---|---|---|
| `gmail.search` | read_only | yes | Gmail API search; id/from/subject/date/snippet per match |
| `gmail.read` | read_only | yes | full message by id; text/plain preferred, HTML converted, attachments listed never downloaded |
| `gmail.draft` | external_side_effect | no | creates a draft in the mailbox, sends nothing — no approval by design |
| `gmail.send` | external_side_effect | no | **one-time approval with the full recipient/subject/body preview**, exactly like `workspace.write` (§3) |

Auth is OAuth2 (`gmail.modify` scope); the token lives at
`~/.arden_runtime/gmail_token.json`, outside the workspace and the
repo, minted once by `gmail_setup.py` (see `GMAIL_SETUP.md`). The
token file is never readable through any workspace tool
(`workspace.py` rejects `gmail_token` / `client_secret` /
`*_token.json` names). No password, no app password.

NOT registered in v1: `workspace.patch`, `host.command`, `host.python`,
`testing.unittest`, `process.inspect`, `process.control`,
`trading.portfolio`, `trading.order`, and all five `ante.command.*`
bridge tools. The bridge tools would import the legacy registry
(`CommandRegistry().dispatch`), which cannot be imported as placed (P2-01)
and would pull the whole ANTE tree into the server process — out of scope.
`workspace.patch` is deferred: the v1 write flow covers create/overwrite;
a patch tool is a later addition, gated the same way.

### 1.7 Runtime lifecycle (planner) — what v1 keeps, what it replaces

`runtime.py:ArdenRuntime` — plan → act → verify, **one planning call, then
execute, no re-planning**:
- `submit(goal)` → `create_task(TaskRun.new(goal))` → `_run_task`.
- `_make_plan`: catalog is `read_only_only=True`; `Plan.from_dict` enforces
  1..`max_plan_steps` steps (default 6); rejects unregistered tools and any
  non-read-only tool in the plan.
- Each step: `registry.execute(task.id, call)` with `TOOL_STARTED` /
  `TOOL_FINISHED` / `POLICY_DENIED` events appended to `task_events`.
- `_verify`: passed iff every planned step succeeded and at least one step
  ran; status `COMPLETED` or `PARTIAL`; report is a JSON dump of
  `{goal, plan_summary, verification, results}`.
- `invoke_tool(task_id, call)` — manual invocation of any registered tool
  through the same gate (used by the terminal and the API).

**v1 replaces the plan-then-act runtime with the iterative loop of §2**
(the planner's model never sees tool results; the dispatcher's loop does).
What v1 keeps verbatim: the store, the policy, the registry, the workspace
tools, the event/task model (`task_runs` / `task_events`), and the
`invoke_tool` manual path (used by the approval-resume path).

### 1.8 HTTP surface (planner `api.py`) — what v1 keeps, what it changes

Planner (FastAPI `title="Arden Local Workspace"`, `version="0.3.0"`,
`__main__` runs uvicorn on `127.0.0.1:8765`):
`GET /` (inline `_WORKSPACE_HTML` — single-file chat page: sidebar,
command palette fed by `GET /api/suggestions?query=`, `POST /api/chat`),
`GET /api/health` (provider health + registered/planning tools),
`GET /api/tools`, `GET /api/catalog` (bare list),
`GET /api/suggestions`, `GET /api/integrations`, `GET /api/memory`,
`GET/POST /api/profile`, `POST /api/feedback`, `GET /api/optimization`,
`GET/POST /api/workflows`, `POST /api/workflows/{name}/run`,
`GET/POST /api/tasks`, `POST /api/chat` (**synchronous**, returns
`{response, execution}` where `execution` is `completed` or
`approval_required`), `GET /api/tasks/{id}`, `GET /api/tasks/{id}/events`,
`POST /api/approvals` (**grant-first**: body is a full `ToolCall` +
`approved_by` + `ttl_seconds`, returns the grant dict),
`POST /api/tools/invoke`.

`terminal.py:UnifiedTerminal.dispatch()` is the planner's chat routing and
shows the intended slash-command semantics v1 preserves for the palette:
- `/help` / `/commands` → catalog listing; `/memory`, `/profile`,
  `/optimize`, `/workflows` → read-only reports.
- `/code:explain|review|test|complete` → the planner's `CodingAgent`
  (read-only analysis; `complete` proposes, never writes).
- `/test:run` → `testing.unittest` through the gate.
- Any other `/name` → catalog lookup; unknown → "Unknown command … Use
  /help"; known → route through the matching `ante.command.*` risk tool via
  `invoke_tool`; on `policy_denied` it prints "Approval required for
  `<name>` (`<risk>`). Task: `<id>` Fingerprint: `<hex>`" and tells the user
  to approve with the exact tool call, then invoke again.
- Plain text (no leading `/`) → `runtime.submit(text)` (the plan-act task).

**v1 changes:** `POST /api/chat` becomes the SSE streaming endpoint of §3
(the planner's synchronous chat is replaced, not kept alongside); the
approval flow becomes request-then-approve (§3.3) instead of grant-first;
`GET /api/catalog` is wrapped as `{"commands": [...]}`; `GET /health` is
added with the brief's shape. The palette/suggestions behaviour and the
`/help` catalog listing are kept.

---

## 2. Loop semantics — dispatcher tags → Ollama native tool calling

### 2.1 What the dispatcher actually does

Source: `bots/lmstudio_dispatcher_unified.py`, `MultiAgentDispatcher.chat()`
(:1191–1231), `_execute_file_tools` (:1224–1255), `FileManager` (:732–780).
It is the only live model-driven loop in the audited tree.

- **Entry:** `main()` REPL (:1862, `:1913`): slash commands go to
  `handle_command()` (:1672); anything else goes to `chat(line)`.
- **Agent/model selection:** `_get_agent(user_input)` picks an agent profile
  by keyword; `switcher.switch_if_needed(user_input)` picks the model by
  **keyword scoring** (`AutoModelSwitcher.classify_task`, :484) — not by the
  model, not by embedding. Profile supplies `temperature`.
- **The loop:** `MAX_TOOL_ROUNDS = 5` (:1197). Each round makes one LM
  Studio call (`repair.safe_chat`, :1200 — `LMStudioClient.chat`, :393,
  POSTs `{base}/v1/chat/completions` with **no `tools` field and no
  `response_format`**; server auto-detection scans `localhost` and
  `<lan-host>` across ports 1234–1240; `AutoRepairBot.safe_chat` retries
  failed calls and tries a model reload on HTTP 503), then
  `_execute_file_tools` regex-parses the reply for:
  - `[READ: path]`
  - `[WRITE: path] ```…``` [/WRITE]`
  - `[APPEND: path] … [/APPEND]`
  and executes them against the filesystem via `FILE_MANAGER`, feeding
  results back as a new user message:
  `[TOOL RESULT for <cmd>]\n<output>\n[/TOOL RESULT]`.
- **Termination:** if a round produces no tool results, that reply is the
  final answer. History is kept per agent (last 10 messages,
  `_build_messages`, :1183). The system prompt teaches the model the tag
  protocol (:1085, :1103, :1142, :1159).
- **Round-5 edge:** tools found in the 5th round ARE executed, but their
  results are never fed back to the model — `final_reply = result` is set
  and the loop ends. The model never sees what its last tools did.
- **No approval step anywhere.** A `[WRITE:]` tag writes immediately.
- **`FileManager._resolve` (P3-14, HIGH):**
  ```python
  def _resolve(self, path: str) -> Path:
      p = Path(path)
      return p if p.is_absolute() else self.root / p
  ```
  Absolute paths are returned as-is; relative paths are joined to the root
  with **no `..` check and no containment check** — the model can read or
  write any file the process can touch, including `.env`. `[READ: .env]`
  would feed the full `.env` back as a `[TOOL RESULT]` into the LM Studio
  conversation. `ROOT_DIR` defaults to `<project-dir>` (:122), overridable by
  `ANTE_DIR`. `write_file` makes a timestamped `.bak_<ts>` backup before
  overwriting; `append_file` does not; `read_file` has no size limit and
  reads with `errors="ignore"`.

### 2.2 Translation to Ollama native tool calling (v1)

The tag protocol is replaced, not ported. The loop shape (5 rounds,
tool-results-fed-back) is kept; the mechanism changes:

| Dispatcher (LM Studio, tags) | v1 (Ollama, native tools) |
|---|---|
| `POST {base}/v1/chat/completions`, no `tools` | `POST http://127.0.0.1:11434/api/chat` with a `tools` array (JSON Schema, flat/simple — strings, numbers, booleans, string arrays; no deep nesting; Ollama's tool schemas are a limited JSON Schema subset) |
| Model "chooses" tools by emitting `[READ:]`/`[WRITE:]` text | Model returns `message.tool_calls[]`; the server parses them, never regexes reply text for tags |
| `safe_chat` retries + 503 reload | Ollama client retries once on connection error / 5xx; on repeated failure the turn ends with an `error` SSE event naming Ollama on port 11434 (never LM Studio) |
| File tools only, ungated, unconfined | The 5 registered tools of §1.6, gated by `CapabilityPolicy`, confined by `WorkspaceTools._resolve` |
| Results fed back as `[TOOL RESULT …]` user text | Results fed back as `{"role": "tool", "content": <result>}` messages (Ollama native tool-result role) |
| History: last 10 messages per agent | History: full turn messages in the session, with tool results truncated (see below); system prompt carries tool rules + memory preload |
| Agent profile by keyword scoring | Model routing rule §2.3 (same keyword-scoring idea, applied to the 7b/32b choice) |

**Tool schemas (v1.4):** the nine tools of §1.6, each with a flat schema
(`workspace.list {path?, max_entries?}`, `workspace.read {path}`,
`workspace.search {query, path?}`, `runtime.status {task_id}`,
`workspace.write {path, content}`). Keep the scaffold's discipline: keep
schemas flat and simple — the 7b model mis-routes complex schemas.

**System prompt (v1):** instructs the model to use the tools for any
file/workspace question, to never claim a file was changed before a tool
result says so, to never read credential files, and to answer in plain text
when no tool is needed. It does NOT teach any tag protocol. The scaffold's
`SYSTEM_PROMPT` (arden.py) is the starting text; the builder adapts it to
the nine v1.4 tools and the approval rule ("writes always need the user's
approval; show what you propose, then wait").

**Context budget:** the 32b model runs at `num_ctx` 32768 (scaffold default,
matches his Hermes config). Tool results are truncated to 6000 chars each
(scaffold `MAX_TOOL_OUTPUT_CHARS`) and the loop summarizes aggressively.
Long tool loops squeeze context sooner — this is the honest limit the
scaffold documents, and the 5-round cap is part of managing it.

**Round limit — v1 rule (differs deliberately from the dispatcher):**
max **5 model calls per turn** (the brief; the dispatcher also used 5, the
scaffold used 12 — the brief governs). On the 5th call:
- If the model returns no tool calls, that reply is the final answer.
- If it returns tool calls, execute **read-only ones only** and end the
  turn with a short note that the round limit was reached; **mutating calls
  from round 5 are NOT executed** — the turn ends with an `error` event
  telling the user the write was not performed and to re-ask. (The
  dispatcher's behaviour — executing 5th-round tools but never showing the
  model their results — is the unsafe version of this; v1 refuses instead.)
- If a round produces a `policy_denied` result for a mutating call, the
  approval flow of §2.4 starts; the round still counts as used.

### 2.3 Router 7b vs 32b decision rule

Models (brief, confirmed against the scaffold and the Ollama port):
- **32b:** `huihui_ai/qwen2.5-coder-abliterate:32b` — default; multi-step /
  tool use / coding. Slower (tens of seconds per multi-step turn on the
  a discrete GPU is normal).
- **7b:** `qwen2.5-coder:7b` — router / short turns / quick questions.
  Faster; mis-routes tools more often — keep tasks small.

`POST /api/chat` takes `"model": "auto" | "32b" | "7b"`:
- `"32b"` → always the 32b model. `"7b"` → always the 7b model.
- `"auto"` (default) → **keyword + length heuristic, dispatcher-style**
  (the dispatcher picked agent/model by keyword scoring, not by the
  model — v1 keeps that pattern, applied to the 7b/32b choice):
  - Route to **32b** if the message names a file, code, the workspace, or
    a multi-step task (keywords: file/read/write/edit/code/fix/test/git/
    project/ANTE, a path-like token, or length > ~400 chars, or an explicit
    multi-step request).
  - Route to **7b** otherwise (short question, greeting, single-fact
    lookup, status check).
  - **Escalation:** if the 7b's reply contains a tool call, re-run the turn
    on 32b (one escalation, then stay on 32b for the rest of the turn).
    The 7b is never allowed to execute a mutating tool — a mutating call
    from the 7b is treated as an escalation trigger, not executed.
- The routing decision is recorded in the task events (`tool_calls` are
  not the only thing logged; log `model` per turn) so a mis-route is
  visible in `GET /api/tasks/{id}/events`.
- **Live verification required (see §8.3):** native `tool_calls` from the
  abliterate 32b tag are unverified on the local machine. If the 32b abliterate
  tag fails to emit clean tool calls, fall back to plain
  `qwen2.5-coder:32b` for tool turns (or, as a last resort, the dispatcher's
  text-tag protocol). Do not silently downgrade the model without telling
  the user which model actually ran the turn — the SSE stream's first event
  should name the model used.

### 2.4 What happens on approval wait

The loop pauses mid-turn, exactly like the scaffold's `Session.confirm`
(arden.py): the turn's thread blocks on an event with a timeout; the SSE
stream stays open; the UI shows an Approve/Deny card carrying the diff
preview (§3.2). One pending approval per session at a time; turns are
single-threaded per session (no concurrent turns in v1).

- **Approve:** `POST /api/approvals/{id}/approve {"fingerprint": ...}`
  verifies id + fingerprint + not-expired + still pending → status
  `granted` (§3.3). The loop resumes, `require_authorized` **consumes**
  the approval (one-time), the tool executes, the result is appended as a
  `tool` message, the loop continues to the next round, and the result is
  emitted as a `tool_result` SSE event.
- **Deny:** status `denied`. The loop records the tool call as denied and
  **ends the turn**: the model is told (in a final `tool` message, not
  shown as a new round) that the action was denied by the user and nothing
  was done — and the model does **not** get to retry a different write in
  the same turn (this prevents approval-shopping: deny, rephrase, ask
  again until the user slips). The user can start a new turn if they
  change their mind.
- **Timeout / expiry:** if no decision arrives within the 300 s TTL, the
  pending approval expires and the wait resolves as a deny (same turn-end
  behaviour). A late approve gets `410 Gone` (§3.3).
- **Ollama down mid-turn:** the turn ends with an `error` event naming
  Ollama on port 11434. Any pending approval from that turn stays pending
  until its TTL expires (it is not auto-consumed).
- **Approval is per exact call:** approving `workspace.write` for
  `notes/todo.md` with content X does not approve the same tool for a
  different path or different content — the fingerprint differs and the
  gate raises `policy_denied` again. The UI must make this visible ("this
  approval covers exactly this file and this content").

---

## 3. API contract

The brief's contract is adopted as-is except for the two adjustments flagged
in §3.6 (approve response has no `result`; TTL is fixed at 300 s). Base:
`http://127.0.0.1:8765`, localhost only (never `0.0.0.0`). Stack: FastAPI +
uvicorn, following the planner's `api.py` (the scaffold's stdlib server is
the fallback only if FastAPI is unavailable — it is not the v1 stack).

### 3.1 Endpoints

**`GET /health`** →

```json
{"status": "ok", "version": "1.0.0", "port": 8765,
 "ollama": "ok|unavailable",
 "catalog": {"python": 101, "js": 62, "exposed": 22},
 "pending_approvals": 0}
```

- `status` is `"ok"` whenever the server answers (even if Ollama is down —
  Ollama health is the separate `ollama` field).
- `ollama`: `"ok"` if `GET http://127.0.0.1:11434/api/tags` answers 200,
  else `"unavailable"`. (The planner's `provider.health()` hits `/models`
  on an OpenAI-compatible base URL; v1 hits Ollama's `/api/tags`.)
- `catalog` counts come from the seeded catalog (static; see §1.1).
  `exposed` is **22** (14 Python + 8 JS, per `catalog_review.json`).
- `pending_approvals`: count of approvals with `status='pending'` and
  `expires_at > now`.

**`GET /api/catalog`** → `{"commands": [{name, layer, description,
policy_class, exposed, aliases}]}` — all 163 entries, sorted by layer then
name. This is the seeded `catalog_review.json` served from the store's
`command_catalog` table (upserted at startup from the JSON file, not from a
live import of the ANTE tree). The planner's endpoint returned a bare list;
v1 wraps it per the contract.

**`GET /api/approvals`** → `{"pending": [{id, created_at, expires_at, tool,
args_fingerprint, policy_class, diff_preview, summary}]}` — pending
approvals only (status `pending`, not expired), oldest first. `tool` is the
v1 tool name (e.g. `workspace.write`); `args_fingerprint` is the full
sha256 hex (§1.3); `policy_class` is the tool's risk level;
`diff_preview` is the unified diff for write calls (empty string for
non-write tools — only `workspace.write` produces a diff in v1);
`summary` is a one-line human description (e.g. `Write notes/todo.md
(142 bytes, 12 lines)`).

**`POST /api/chat`** `{"message": str, "model": "auto"|"32b"|"7b"}` →
`text/event-stream` (SSE), one event per line (`data: {...}\n\n`):

| Event | Payload | Meaning |
|---|---|---|
| `token` | `{"type":"token","text":"..."}` | A streamed text token from the model |
| `approval_request` | `{"type":"approval_request","approval":{...}}` | The loop hit a mutating tool call; the approval object is the same shape as a `GET /api/approvals` pending entry, plus `task_id`. The loop is paused waiting. |
| `tool_result` | `{"type":"tool_result","tool":"...","result":{...}}` | A tool executed; `result` is the `ToolResult` dict |
| `done` | `{"type":"done"}` | Turn finished (final answer already streamed as tokens) |
| `error` | `{"type":"error","message":"..."}` | Turn failed (Ollama down, round limit hit with an unexecuted mutating call, loop error). No `done` follows an `error`. |

- `message` is required, 1–12000 chars (planner's `ChatRequest` bound).
- The first event of a turn names the model actually used (include
  `"model"` in the first `token` event's payload or as a `{"type":"model",
  "model":"..."}` event — builder's choice, but it must be present; see
  §8.3).
- The stream stays open across an approval wait (§2.4). The server must
  send periodic SSE comments/heartbeats so proxies do not time the stream
  out during a long user wait.

**`POST /api/approvals/{id}/approve`** `{"fingerprint": str}` →

- Success: `200 {"status": "approved", "approval_id": "<id>",
  "fingerprint": "<hex>", "expires_at": "<iso>"}`. The tool executes when
  the paused loop resumes; its result arrives as a `tool_result` SSE event,
  not in this response (see §3.6).
- Errors (all 4xx, JSON `{"detail": "..."}`):
  - `404` unknown approval id.
  - `409` fingerprint mismatch (constant-time compare), or the approval was
    already decided (`granted` / `consumed` / `denied`).
  - `410` the approval expired (`expires_at <= now`).

**`POST /api/approvals/{id}/deny`** `{}` → `200 {"status": "denied",
"approval_id": "<id>"}`. Same 404/409/410 rules (denying an expired or
already-decided approval is a 409/410, not a silent success). Deny ends the
turn (§2.4).

**`GET /`** → the single-file chat UI (see §6). Static file served from
`server/static/index.html`; the planner inlined its HTML in `api.py`, the
scaffold kept `arden.html` as a separate file — v1 follows the scaffold
(separate file, easier to iterate), served at `/`.

### 3.2 Diff preview (mandatory, before approval)

For every `workspace.write` approval request, the server computes a unified
diff **before** anything is written, from the current file content (or
"new file" if it does not exist) to the proposed content, using
`difflib.unified_diff` (stdlib, as the scaffold does). The diff is capped
(at 6000 chars, scaffold `MAX_TOOL_OUTPUT_CHARS`, with a "…(diff
truncated)" marker) and placed in `diff_preview`. The UI renders it in the
Approve/Deny card (scaffold `arden.html` `.confirm` card pattern). This is
the P2-05 fix applied structurally: the diff exists **before** the user
decides, not after the write. The fingerprint the user approves covers the
exact proposed content, so the diff shown and the content written cannot
drift apart — if the file changes between preview and approval, the server
re-computes the diff at execute time and refuses to execute if the current
content no longer matches the previewed base (the write would otherwise
silently clobber a concurrent edit).

On execution after approval, the server writes a `.bak` backup of the
existing file before overwriting (same convention as `arden_code.py` and
the dispatcher `FileManager`: timestamped `.bak_<YYYYMMDD_HHMMSS>` next to
the file). The backup file itself is inside the workspace root and is
therefore listable/readable by the read tools — that is intended (it is how
a bad write is undone).

### 3.3 Approval storage (v1 deltas vs the planner)

The planner's `approvals` table (§1.2) gains three columns, and a new
status value:

```sql
-- v1 additions to the planner's approvals table
ALTER TABLE approvals ADD COLUMN arguments_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE approvals ADD COLUMN diff_preview TEXT NOT NULL DEFAULT '';
ALTER TABLE approvals ADD COLUMN summary TEXT NOT NULL DEFAULT '';
-- status gains 'pending' and 'denied' alongside 'granted' / 'consumed'
```

The planner stored only the fingerprint, so `GET /api/approvals` could
never show what was being approved — v1 stores the full argument object
(needed to re-verify the fingerprint on approve and to render the diff).
New store methods the builder adds: `create_pending_approval(...)`,
`list_pending_approvals()`, `decide_approval(id, decision, fingerprint)`,
`count_pending_approvals()`. The unique index (§1.2) is kept; the server
reuses an existing pending/granted row for the same (task, tool,
fingerprint) instead of inserting a duplicate.

### 3.4 Workspace root

Server env `ARDEN_WORKSPACE`, else `./workspace` under the project dir
(`<project-dir>/workspace/`, already present). All file tools are
confined to it: no absolute paths outside the root, no `..` escape, no
symlink escape (resolve-then-contain, §1.5), `.env`/credential-file reads
rejected by the gate (§1.5 hardening). Note the planner's env name is
`ARDEN_WORKSPACE_ROOT` — v1 uses `ARDEN_WORKSPACE` (see §8.5); the builder
may accept the planner's name as a fallback alias but must document
`ARDEN_WORKSPACE` as canonical.

### 3.5 Ollama

`POST http://127.0.0.1:11434/api/chat`; models
`huihui_ai/qwen2.5-coder-abliterate:32b` (multi-step/tool use) and
`qwen2.5-coder:7b` (router/simple). LM Studio is OUT of scope for v1.
Request shape (scaffold `OllamaClient.chat_stream`): `{"model", "messages",
"tools", "stream": true, "options": {"num_ctx": 32768}}`. Health:
`GET http://127.0.0.1:11434/api/tags`. If Ollama is down, `/health` reports
`"ollama": "unavailable"` and any chat turn fails fast with an `error` event
naming Ollama on port 11434.

### 3.6 Contract adjustments vs the brief (flagged, not silent)

1. **Approve response has no `result`.** The brief's approve shape was
   `200 {"status":"approved","result":...}`. The result cannot exist at
   approve time: the loop is paused in another thread, and the tool only
   executes after the loop resumes and consumes the approval (§2.4).
   v1 returns approval metadata instead (§3.1); the tool result arrives as
   a `tool_result` SSE event. If the parent wants approve to block until
   execution finishes, that is a different design (approve handler waits on
   the loop) — say so explicitly; do not fake a result.
2. **TTL is fixed at 300 s.** The planner's grant API accepted
   `ttl_seconds` 1–3600; v1 does not accept a client-supplied TTL.
3. **`GET /api/catalog` is wrapped** (`{"commands": [...]}`) where the
   planner returned a bare list.
4. **`POST /api/chat` is SSE**, where the planner's was synchronous JSON.
   The scaffold used a split design (`POST /api/chat` triggers,
   `GET /api/events` streams); v1 uses the brief's simpler shape (the POST
   itself returns the stream).
5. **`GET /health` is new.** The planner's health lived at `/api/health`
   with a different shape; v1 keeps `/api/health` as an alias returning the
   planner's shape (provider health + tool catalogs) for debugging, and
   `GET /health` returns the brief's shape. Both exist; the UI uses
   `/health`.

---

## 4. `/arden:` commands — verdict

**They are registered NOWHERE. Do NOT offer them in v1.**

- Grep for `"/arden` across every `.py` and `.js` in the ANTE.zip tree
  (`ante-src/ANTE/`, excluding vendored dirs): **zero hits**. No registry
  copy registers any `/arden:` name; the module `ante.arden.commands` does
  not exist.
- The comprehensive guide's registry-integration code block
  (`register_lazy(..., "ante.arden.commands", ...)` registering
  `/arden:status`, `/arden:projects`, `/arden:task:add`, …) is aspirational
  or stale — the engine exists, the wiring does not (audit P2b.2 #3).
- The engine itself is real but backups-only:
  `backups/ante/ante/arden/engine.py` defines `ArdenEngine` with all nine
  modules (ProjectManager, TaskManager, IdeaEngine, FileEditor, CodeIntel,
  CodeIndexer, GitOps, FileBrowser, AgentOrchestrator), state at
  `~/.arden/state.json`. Nothing in the live tree imports it except the
  newer registry's `from ante.arden.engine import get_engine` (line 1270).
- The Python `agent_orchestrator` still simulates work (1.5 s sleep);
  the JS one does not, but neither is a model-driven loop.
- `catalog_review.json` therefore contains **no `/arden:` entries at all** —
  there is nothing to review, and nothing to expose. If the engine is ever
  wired in (register its methods as registry handlers, or port them as v1
  tools), that is a separate task with its own review; the UI must not
  advertise `/arden:` commands until then.
- Related: `/setup` (catalog Python entry, aliases `/configure`,
  `/wizard`) exists only in the middle-generation `.lsp` registry with a
  real handler (`_cmd_setup` → `ante.setup_wizard.run_setup_wizard`); it
  was **dropped from the newer 101-command registry** and is therefore not
  in `catalog_review.json` either. Do not offer `/setup` in v1.

---

## 5. The audit's small fixes — and how v1 avoids each by design

v1 imports **no file from the ANTE tree**. Every item below is therefore
avoided structurally, not patched. The builder must not "borrow" a legacy
file to save time — that re-imports the bug.

| # | Audit item | What it was | How v1 avoids it by design |
|---|---|---|---|
| P1-1 | `arden_omni_agent.py:37` — missing `Path` import | `Path(...)` used with no `from pathlib import Path` → `NameError` on the "launch zsnes" / "play rom" branch | Fresh codebase; the omni-agent is not reused. v1 tests import every module (scaffold's 32-test pattern) so a missing import fails in CI, not in the user's hands. |
| P2-04 | `/env` leaks secrets | Docstring says "keys (not values)" but the code prints every variable's value (truncated to 60 chars), in all three registry copies | **There is no `/env` tool in v1.** The v1 tool set (§1.6) has no environment-dumping tool at all. `/system` (exposed, read-only info) must never render environment values — if it ever shows env data, it shows names only. |
| P2-05 | `arden_code.py:348–362` — diff shown after apply | Docstring promises "diff shown first, confirm before apply"; the code prints action + path, asks to confirm, applies, then prints the diff. The user confirms blind. | Diff-before-approval is a structural requirement (§3.2): the server computes the unified diff from the proposed content, the approval request carries it, the UI shows it in the card, and the fingerprint binds the exact content. A write cannot execute without a diff having been shown. |
| P2-17 / P1-3 | `mistral:latest` defaults | `core/trading_firm.py:59-60` and `ante_hive.py:131` / `ante_healer.py:26` default to `"mistral:latest"`, which is not in his Ollama model list; calls fail unless it was pulled separately | v1 has exactly two model names, both from config with no `mistral` anywhere: `huihui_ai/qwen2.5-coder-abliterate:32b` and `qwen2.5-coder:7b`. No default-model fallback that invents a name: if neither is configured, startup fails loudly. The Ollama health check (`/api/tags`) lists the models actually present. |
| P2-13 / P1-2 | Dead MCP servers | Four servers use `FastMCPServer` + `@server.handler(...)` + `from mcp.types import Tool` — none of which exist in real fastmcp 4.2.0 / MCP SDK 2.3.0; they fail at import. Same defect class as Part 1 §7.2. | **No MCP servers in v1 at all.** No MCP client, no MCP server, no `fastmcp` dependency. If MCP is ever added, it is a separate task that verifies against the installed library version first. |
| P2-01 | Newer registry unimportable as placed | `from core.launcher_utils import ...` fails — no `backups/core/`; import success is CWD luck (from the ANTE root it silently binds the live root's `core/launcher_utils`, changing the effective `ANTE_DIR`) | v1 has no ANTE-tree imports and no CWD-dependent resolution: the workspace root comes from `ARDEN_WORKSPACE` or the project `./workspace`, resolved once at startup and logged. |
| P2-02 | Alias collisions eat commands | `/meta:learn` overwritten by a `/meta:train` alias; `/meta:analyze` alias-only; `/workspace:status` + `/workspace:optimize` registered twice (why the count is 101, not 102) | v1's registry rejects duplicate tool names at registration (`ValueError`, planner behaviour) and v1 has no alias layer at all — the catalog's aliases are display data only, never dispatch targets. |
| P2-03 | `/code:*` five stubs | Handlers return "(Direct LM Studio query — run in terminal for response)" and never call a model; `/code:commit` reads the git diff then discards it | v1 has no `/code:*` tools. Code explanation/review is a plain chat turn on the 32b model (it can read the file first with `workspace.read`); it is never advertised as a tool. |
| P3-14 | Dispatcher `_resolve` — no confinement | Absolute paths returned as-is, no `..` check (see §2.1) | v1 uses the planner's resolve-then-contain (`_resolve` + `_is_relative_to`) with the §1.5 `.env*` hardening, not the dispatcher's resolver and not the JS naive `startsWith` check. |
| P3-08 | JS `shell:exec` / `alpaca:start-trader` | Ungated arbitrary shell; live trader with a fail-open `EMERGENCY_STOP` guard | Neither is a v1 tool. `host.command` is not registered (§1.6); trading tools are not registered (§1.6). See §7. |
| S2/S3 | `python-exec` / `process-tools` MCP servers | Unguarded `eval`/`exec` / arbitrary process control, no auth | Not exposed, not installed, not imported. See §7. |
| S4 | Editor `delete_path`/`rename` — no confinement | `_resolve()` accepts absolute paths, never checks the workspace root | The legacy editor module is not used. v1's only write path is `workspace.write` through the confined resolver, and there is no delete/rename tool in v1 at all. |
| S12 | `skill_slashcommander` `exec()` | Model-created command handlers stored as code and executed with full `__builtins__` | No dynamic code creation or execution in v1. The tool set is fixed at startup (5 tools); the model cannot register tools. |
| P3-10 | `arden_mission` `python` tool | Bare `exec(code)` with no check; the `human_approved` parameter is never read | No Python-execution tool in v1. |
| P3-11 | JS `createSkill` | Writes model-supplied code verbatim into `src/arden/skills/` and registers it | No skill-creation tool in v1. |
| P2-15 | `coinbase_handler` stub prices | Deterministic stub prices (e.g. BTC-USD 90000.0) returned when the live API fails | No price data in v1 at all — no trading, no market data, no stubs. |
| P3-12 | `shell:server:stop` pkill injection | Port interpolated into a shell string with no numeric validation | No shell tools in v1. |
| P3-01–P3-06 | Live credentials in the tree | Real `.env` files, 4 distinct Alpaca pairs, Coinbase key + PEM + passphrase, Anthropic key, LM token, 2 Stripe test keys, credentials pasted into Markdown | v1 reads no `.env` file, stores no credential, and refuses credential-file reads (§1.5). The audit's rotation/purge recommendation stands independently of this build and is not part of it. **No secret value appears in this spec or in `catalog_review.json`.** |

---

## 6. Recommended file layout for the new codebase

```
<project-dir>/
  SPEC.md                    # this file
  catalog_review.json        # reviewed catalog (seed data for /api/catalog)
  server/
    __init__.py
    app.py                   # FastAPI app factory; route table (§3); uvicorn entry (127.0.0.1:8765)
    config.py                # RuntimeConfig: ARDEN_WORKSPACE, Ollama URL/models, TTL=300, limits
    policy.py                # RiskLevel, ToolPolicy, CapabilityPolicy, PolicyDenied (fingerprint, grant/consume)
    registry.py              # ToolDefinition, ToolRegistry, _validate_object, ToolCall/ToolResult
    store.py                 # RuntimeStore: tasks, events, approvals (+pending cols §3.3), catalog seed
    workspace.py             # WorkspaceTools: resolve/list/read/search/write (+.bak, diff helper)
    tools.py                 # build_registry(): the 9 v1.4 tools only (§1.6)
    provider.py              # OllamaClient: /api/chat (native tools, streaming), /api/tags health
    loop.py                  # AgentLoop: 5 rounds, 7b/32b routing (§2.3), approval wait/resume (§2.4)
    catalog.py               # loads catalog_review.json into command_catalog at startup
    static/
      index.html             # single-file chat UI (scaffold arden.html patterns, §6.1)
    tests/
      test_policy.py         # fingerprint, grant/consume, TTL expiry, one-time use
      test_workspace.py      # traversal, symlink escape, protected names incl. .env*
      test_loop.py           # mock-Ollama turn, approval wait/resume, deny ends turn, round-5 rule
      test_api.py            # health/catalog/approvals/chat SSE against a test client
  workspace/                 # default ARDEN_WORKSPACE root for first runs (already present)
```

Rules:
- **Dependencies:** FastAPI + uvicorn + Python stdlib only. No ANTE-tree
  imports, no `fastmcp`, no Redis, no LM Studio client.
- **Tests follow the scaffold's pattern** (`test_arden.py`: self-tests with
  a mock Ollama, no real model needed; 32 tests there). Every module must
  import cleanly in a VM with no Ollama running; the live-model check runs
  on the local machine (§8.3).
- **Single process, localhost only.** No auth in v1 (nothing leaves the
  machine); if it is ever exposed (Tailscale), add a token first — the
  scaffold's §5 rule, unchanged.

### 6.1 UI patterns (from the scaffold, kept)

- Single-file page, no CDN, dark theme (`arden.html`).
- Streaming tokens appended to the current Arden message; `[tool]` lines
  for tool calls; grey `tool_result` lines (truncated).
- **Approve/Deny card** (`.confirm`): amber border, title "Needs your
  approval — \<summary\>", `<pre>` with the diff, Approve (green) / Deny
  buttons; both disable after a decision and the title gains "— approved"
  / "— denied". The card posts to `/api/approvals/{id}/approve` with the
  fingerprint (not just the id) or `/deny`.
- Header status line from `GET /health` (Ollama ok/unavailable + model).
- Composer: Enter sends, Shift+Enter newline; input disabled while a turn
  is running (`busy` flag).
- Command palette (planner pattern, kept): typing `/` shows suggestions
  from `GET /api/catalog` (the v1 equivalent of `/api/suggestions`),
  filtered by prefix, with the policy class shown as a tag. Tab selects.
  Only the 22 exposed entries appear in the palette; the other 141 are
  listed in a read-only catalog view (they are documented, not offered).

---

## 7. Do-not-expose list (restated)

Nothing in this section is a v1 tool, a v1 endpoint, or a v1 dependency.
If a future task proposes any of them, it needs its own review and its own
approval gate — it is not "already approved" by appearing here.

| Item | Source | Why |
|---|---|---|
| `python-exec` MCP server (`py_eval` / `py_exec` / `run_script`) | S2 — `python-exec/server.py`, `nexus_mcp/python-exec/server.py`, `tools/python-exec/server.py` | Arbitrary Python `eval()`/`exec()` of caller-supplied code, any script by path. Correct modern FastMCP API, no auth, no allowlist, no sandbox. Now live at top level in three places. |
| `process-tools` MCP server (`run_process` / `list_processes` / `kill_process`) | S3 — `process-tools/server.py`, `tools/process-tools/server.py` | Runs any binary in PATH (list-form), kills any PID. No auth. Live in two top-level locations. |
| JS `shell:exec` | P3-08 — `src/arden/commands/shell.js:70`, `arden-engine.js:252` | Raw `execSync`, arbitrary shell, no allowlist, no approval; only a cwd check. |
| JS `shell:server:start` / `shell:server:stop` | P3-08 / P3-12 | `spawn(command, [], {shell:true})`; `pkill -f` with an unvalidated interpolated port (injection). |
| JS `alpaca:start-trader` | P3-08 — `arden-engine.js:700`, `alpaca_trader.js` | Spawns the live trader (`--live`); guard is env `EMERGENCY_STOP`, default unset = not blocking (fail-open). |
| Editor `delete_path` / `rename` (and `write_file`) | S4 — `ante/arden/modules/editor.py` | No path confinement; `_resolve()` accepts absolute paths. The `/edit:*` registry surface for these is unexposed in v1 except as re-implemented confined tools (§3.5, `catalog_review.json`). |
| `skill_slashcommander` `exec()` | S12 — `backups/ante/skill_slashcommander.py:117` | Model-created command handlers executed with full `__builtins__`. |
| `arden_mission` `python` tool | P3-10 — `backups/arden_mission/core.py:138-146, 256-263` | Bare `exec(code)` with no check; `human_approved` parameter is never read. The mission constitution itself is well-built (`.env` in `PROTECTED_PATHS`, root confinement) but the `python` tool bypasses it. |
| `desktop_controller.launch_app` | S8 — `local_agent/desktop_controller.py:995-1030` | Runs any PATH executable with no confirmation; the file's confirm gate fails open (returns `True` if the dialog can't be shown) and `launch_app` is not in the gated list. |
| Dispatcher `[WRITE:]` / `[APPEND:]` (ungated) | P3-14 — `bots/lmstudio_dispatcher_unified.py:1191-1255, 732-780` | Executes immediately with no approval and no confinement (`_resolve` returns absolute paths as-is). `[READ: .env]` feeds secrets into model context. |
| `/env` | P2-04 — all three registry copies | Prints secret values despite its docstring. |
| `/signals:inject` | registry `_cmd_signals_inject` | Publishes a test signal into the live trading pipeline. |
| `/slashcommander` | S12 (registry surface) | See `skill_slashcommander` above. |
| `agent:skill-create` (JS) | P3-11 — `agent-orchestrator.js:231-250` | Writes model-supplied code verbatim into `src/arden/skills/` and registers it. |
| `/site:deploy` (ungated) | registry `site_handler` → `zam_site_manager.deploy_site` | SFTP/rsync `--delete` to a production host. Gated approval + a separate deploy review before any exposure. |
| `apply_ante_upgrade.py` | P3-09 | Installer that appends an `exec()`-based validator into the evolution controller. Do not run as-is. |
| Dead MCP servers (`fs` / `proc` / `python_exec_v1` / `redis`) | P2-13 — `tools/*_mcp_server.py` | Dead API (`FastMCPServer`, `@server.handler`); fail at import. Rewrite or drop, never wire. |
| `coinbase_handler` stub prices | P2-15 — `nexus_mcp/handlers/coinbase_handler.py:82-96` | Deterministic invented prices (e.g. BTC-USD 90000.0) when the live API fails. Never act on them. |
| Trading tools (`trading.portfolio`, `trading.order`, `ante.command.financial`) | planner `tools.py` | Not registered in v1. No live funds/trading in v1, full stop. |
| The four live Alpaca pairs, Coinbase key + PEM + passphrase, Anthropic key, LM token, two Stripe test keys | P3-01–P3-06, S1/S1b | Rotate/revoke and purge from the tree (`.env` files, `.env.new`, `project_info__11.md`, `ANTE_SYSTEM_REVIEW.md`, `refuse/` blob, `env_backups`, `server.js` fallbacks). This is a separate task from the build; it is not done by building v1. No values are reproduced here or in `catalog_review.json`. |

---

## 8. Source/brief contradictions and adjustments

Everything here is a place where a source contradicts the task brief, or
where the brief's contract had to be adjusted to match the sources. The
builder should treat these as decided (the brief governs unless noted),
not as open questions — except §8.3, which needs a live check on the laptop.

### 8.1 Counts: the brief is right, with one off-by-one

- **136** (74 Python + 62 JS) is the Aug 2026 catalog snapshot — verified
  against the middle registry (74 effective, `.lsp` copy) and the live JS
  engine (62). It is a snapshot, not today's count.
- **163 = 101 Python + 62 JS** is today's verified count (newer registry
  101 effective + live JS engine 62, name sets verified equal to the
  catalog's JS half). The brief's numbers check out.
- **"29 newer Python commands" is off by one.** Precisely: **28** names in
  the newer registry are not in the catalog (`/auto-model*` ×4, `/bot:*`
  ×4, `/bots:leaderboard`, `/bots:record`, `/fusion:*` ×2, `/hedge:*` ×2,
  `/meta:*` ×8, `/portfolio:rebalance`, `/signals:*` ×2,
  `/slashcommander`, `/solveaproblem`, `/trade:why`), and **1** catalog name
  is not in the newer registry (`/setup`, dropped). 28 + 1 = 29 differences;
  28 is the count of untagged newer commands. All 28 are classified in
  `catalog_review.json`; `/setup` is not (see §4).
- **17 JS aliases** the catalog importer missed — confirmed, all 17 now
  present in `catalog_review.json` (on `shop:products`, `site:build`,
  `lm:health`, `lm:models`, `lm:chat` ×2, `lm:roles`, `lm:load`,
  `lm:role-model`, `lm:config`, `alpaca:start-trader` ×2, `media:scan`,
  `media:map`, `media:link`, `media:generate`, `media:update-site`).

### 8.2 The catalog's risk tags are wrong in specific, known ways

The catalog's `risk_level` is a keyword heuristic
(`commands.py:classify_command`): `trade`/`portfolio`/`pnl`/`alpaca`/
`estop` → financial; `deploy`/`social`/`publish`/`push` → external;
`shell`/`start`/`stop`/`restart`/`git:commit`/`process` →
host_execution; `write`/`replace`/`insert`/`delete`/`rename`/`create`/
`add`/`done`/`edit` → workspace_write; default read_only. The real
review in `catalog_review.json` reclassifies by handler behaviour. The
consequential corrections:
- The catalog's **9 host_execution** reclassify as 8 host_execution +
  1 financial (`/emergency-stop` — it sets a trading halt flag in Redis,
  not a process control).
- The catalog's **4 financial** reclassify as 1 financial
  (`alpaca:start-trader`) + 3 read_only (`/pnl`, `/portfolio`,
  `/trade-history` — pure Redis reads; no money moves). The contract's
  live test classed `/portfolio` as financial and stopped at approval —
  conservative and safe, but the handler only reads.
- `shop:publish` was external_side_effect; it only flips a local status
  field in `products.json` → workspace_write (it publishes nothing).
- `/edit:read` was workspace_write in the contract's live test; the handler
  only reads → read_only (the conservative classification is noted in its
  review note).
- The real distribution is: read_only 93, workspace_write 35,
  host_execution 26, financial 4, external_side_effect 5 (of 163).

### 8.3 Ollama native tool calling from the abliterate 32b tag is unverified

The scaffold's research says `qwen2.5-coder` supports native tools at all
sizes on Ollama 0.3.11+ (local Ollama is 0.40.14), and the abliterate 32b
is Hermes's configured default and has answered prompts correctly — but
**no run in the audited material demonstrates the exact tag
`huihui_ai/qwen2.5-coder-abliterate:32b` emitting clean Ollama `tool_calls`**.
The 7b's tool-calling is the shakier side (small models mis-route more
often), which is why §2.3 forbids the 7b from executing mutating tools.
**Live check on the laptop before calling the loop done:** run the
scaffold's two one-shot checks (`list the files in this directory`; `read
the first 20 lines of main_pro.py and tell me what it does`) against the
32b model and confirm it emits tool calls with real file contents. If it
narrates instead of calling tools, or loops the same call, fall back to
plain `qwen2.5-coder:32b` for tool turns — and record which model actually
ran the turn in the SSE stream (§2.3).

### 8.4 The planner defaults to LM Studio, not Ollama

`config.py` defaults `ARDEN_LLM_BASE_URL` to `http://127.0.0.1:1234/v1`
and `provider.py` speaks OpenAI-compatible `/chat/completions` with
`response_format: json_schema`. v1 must not inherit either default: the
base URL is `http://127.0.0.1:11434`, the endpoint is Ollama's `/api/chat`,
and there is no `response_format` (Ollama's `/api/chat` takes
`"format": "json"` for plain JSON mode, which is not a full JSON Schema).
The planner's `provider.py` is therefore **not reused as-is** — v1's
`provider.py` is a new Ollama client modelled on the scaffold's
`OllamaClient`, keeping the planner's error-handling shape (provider
errors become turn `error` events, never crashes).

### 8.5 Env names differ

Planner: `ARDEN_WORKSPACE_ROOT`, `ARDEN_LLM_BASE_URL`, `ARDEN_LLM_MODEL`,
`ARDEN_RUNTIME_STATE_DIR`, `ARDEN_MAX_PLAN_STEPS`, `ARDEN_MAX_READ_BYTES`,
`ARDEN_MAX_SEARCH_RESULTS`, `ARDEN_ALLOWED_READ_ROOTS`,
`ARDEN_HOST_COMMAND_ALLOWLIST`, `ARDEN_MANAGED_PROCESS_COMMANDS`.
Brief/v1: `ARDEN_WORKSPACE`. The builder uses `ARDEN_WORKSPACE` as
canonical and may accept `ARDEN_WORKSPACE_ROOT` as a fallback alias.
`ARDEN_MAX_PLAN_STEPS` is meaningless in v1 (no planner; the round cap is
5, fixed). The host-command/process env vars are dead in v1 (those tools
are not registered).

### 8.6 The catalog is seeded from a file, not imported live

The planner imports legacy sources at startup (`import_legacy_sources`:
AST-parses `ante/command_registry.py`, regexes `arden-engine.js`). v1
cannot do that: the ANTE tree is not in the v1 deployment, the newer
registry cannot be imported as placed (P2-01), and a live import would
re-introduce the heuristic risk tags. v1 seeds `command_catalog` from
`catalog_review.json` at startup. The importer's two artefacts to be aware
of: all 62 JS descriptions in the catalog JSON are the identical stub
("Imported from JavaScript Arden engine.") — the reviewed JSON carries the
real descriptions from the engine source; and the importer never captured
the 17 JS aliases — the reviewed JSON has them.

### 8.7 Port 8765 has three claimants

`local_agent/ui_server.py` (live in the ANTE tree, binds `0.0.0.0:8765`,
no auth — routes are read-only/log-only today), `arden_runtime/api.py`
(backups-only, 127.0.0.1:8765), and the arden-v2 scaffold (127.0.0.1:8765).
The brief fixes 8765 for v1. The builder must confirm nothing else owns
the port on the laptop before starting v1 — in particular do not run
`ui_server.py` at the same time. v1 binds `127.0.0.1` only, never `0.0.0.0`
(the live `ui_server.py` binds all interfaces; v1 must not copy that).

### 8.8 The brief's exposed list vs the planner's planner-visible set

The brief lists the v1 tool set as "read_file, list_dir/read_dir,
write_file (diff + approval), plus read-only info tools (status/health/
catalog lookup)". The planner's planner-visible read-only set is
`workspace.list`, `workspace.read`, `workspace.search` (+ `runtime.status`
as a non-planner-visible read-only tool). v1's registered set (§1.6) is
those five. **`workspace.search` is therefore included as exposed** even
though the brief's literal list does not name search — it is in the spine's
read-only set, and `/file:search` + `/search:text` are marked exposed in
`catalog_review.json` on that basis. If the parent wants search withheld
from v1, strike those two entries (exposed → false) and remove
`workspace.search` from the registered set; the loop still works, it just
cannot search.

### 8.9 `run.py --runtime serve` was never recovered — v1 does not depend on it

The Aug 2026 browser runtime (`run.py --runtime --workspace <project-dir> serve
--host 127.0.0.1 --port 8765`, with `/api/suggestions` and `/api/chat`)
was live-tested on the Windows machine but its code is absent from every
copy in the tree (P3.2 Hunt 3). It remains the only open recovery item.
v1 is a fresh build on the planner spine, not a recovery of that runtime,
and must not assume any file from it exists. If it is ever recovered from
the laptop or the Windows machine, compare it against this spec before
merging anything — it predates the 101-command registry and the Ollama
migration.

### 8.10 Terminology: "Hermes" is two different things

The Sixth/Hermes guide uses "Hermes" as an organisational metaphor
(Hermes-style organisation); the arden-v2 research uses "Hermes" for the
Hermes Agent framework (Nous Research, Ollama agent host). This spec means
the framework only when it says "Hermes", and v1 does not use Hermes — the
scaffold is the portable fallback and v1 is built on it plus the planner.
Do not design against the guide's "Hermes" (there is no learning system to
integrate: `core/ante_learning_system.py` exists but is orphaned — zero
imports anywhere — and its phase model and storage paths do not match the
guide).

### 8.11 What the guides get wrong that the builder might otherwise trust

- The comprehensive guide says the file editor is a **mock** (writes don't
  persist). False — `FileEditor.write_file` really writes, creates parent
  dirs, and makes timestamped `.bak_` backups (P2b.2 #5). That is why the
  confinement warning matters.
- The guides say agents **simulate** (1.5 s fake work). True for the Python
  orchestrator; false for the JS one, which genuinely calls LM Studio and
  runs shell tool tasks (P3.2 Hunt 1).
- The registry audit says `<project-dir>` is not a Git work tree (Aug 2026).
  Stale — `<project-dir>` on the local machine is a git repo (10,463 tracked
  files).
- The audit's own P2.3 table label ("Combined, non-vendored: 1,866") was
  corrected in P3.10: 1,866 is the total unique contents including
  vendored sd-next; the true non-vendored baseline is 597 files / 3,585
  public callables. Not a build issue, but do not quote 1,866 as the
  non-vendored count.

---

## 9. Deliverables and counts

- **This spec:** `<project-dir>/SPEC.md`.
- **Catalog review:** `<project-dir>/catalog_review.json` —
  163 entries: **101 Python + 62 JS**, **22 exposed** (14 Python + 8 JS).
  Policy classes: read_only 93, workspace_write 35, host_execution 26,
  financial 4, external_side_effect 5. Every entry carries `name`, `layer`,
  `aliases`, `description`, `policy_class`, `exposed`, `review_note`.
  The 28 newer Python commands the catalog left untagged and the 17 JS
  aliases it missed are all present, classified by handler review.
  Alias accounting: the newer registry has 53 alias entries per call (50
  distinct); the JSON carries 49 alias items on the 101 effective entries
  because `/meta:learn`'s two aliases (`/meta:remember`, `/meta:teach`)
  belong to a command shadowed out of existence by a `/meta:train` alias
  (P2-02), and `/ws:status` + `/ws:optimize` are registered twice with the
  same aliases. `/meta:analyze` is listed on both `/meta:route` and
  `/meta:reflect` (last registration wins → `/meta:reflect`).
  No `/arden:` entries exist (registered nowhere — §4). No secret values
  anywhere in either file.
- **Verification command** (run before finishing; the builder should
  re-run it after any catalog edit):
  `python3 -c "import json; d=json.load(open('catalog_review.json')); print(len(d['entries']), sum(1 for e in d['entries'] if e['layer']=='python'), sum(1 for e in d['entries'] if e['layer']=='js'), sum(1 for e in d['entries'] if e['exposed']))"` → `163 101 62 22`.

---

## 10. v1.2 — voice + animated Arden (2026-11-17)

- **Push-to-talk**: hold SPACE (not in a text field) or hold the 🎙
  button; MediaRecorder captures webm/opus, `POST /api/voice`
  transcribes locally with faster-whisper (PyAV decodes the
  container), and the transcript re-enters the existing `/api/chat`
  flow as the user's message — a voice-asked write raises the same
  approval card; the voice path cannot bypass the gate.
- **TTS**: after a voice-asked turn completes, `POST /api/voice/speak`
  synthesizes the reply locally with Piper and the browser plays the
  WAV. Speaker toggle (default on); replies trimmed to ~500 spoken
  chars; typed turns stay text-only.
- **Arden's voice**: Arden is a Russian woman with a very thick
  accent. The picker prefers `ru_RU-irina-medium` (a Russian voice
  reading English — thick accent, imperfect English pronunciation by
  design), then any Russian female voice, then a feminine English
  voice, then any Russian voice, then any voice. `ARDEN_TTS_VOICE`
  names the preferred voice, `ARDEN_PIPER_MODEL` pins an exact .onnx
  path. `GET /api/voice/status` reports the picked voice file.
- **Optional engines**: faster-whisper and Piper are optional deps
  (listed as comments in requirements.txt). Without them the server
  boots and serves chat/approvals normally; the voice endpoints
  answer 503 `voice_unavailable` and the UI disables the mic. The
  server never downloads models or audio; the irina voice is a
  documented one-time setup step (README).
- **Animated Arden**: one inline SVG block in `static/arden.html`
  (marked ARDEN CHARACTER) — the Timeless Librarian, a woman, hooded
  robe, star-map motifs, 16-bit style. Five CSS-class states on
  `#arden-char` (idle/listening/thinking/speaking/approval) wired to
  real UI events. No new runtime dependencies, no assets, no network.
- **Invariants unchanged**: §1.2 approval model, confinement, and the
  do-not-expose list (§7) all still hold; voice adds no tool, no
  shell, no trading, no secrets.
