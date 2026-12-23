"""Runtime configuration for the Arden browser UI v1 server.

Env names follow SPEC.md §8.5: ``ARDEN_WORKSPACE`` is canonical,
``ARDEN_WORKSPACE_ROOT`` is accepted as a fallback alias. All defaults
are localhost-only; the server never binds 0.0.0.0.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

VERSION = "2.10.0"
HOST = "127.0.0.1"
PORT = 8765

# Ollama (SPEC.md §3.5). LM Studio is out of scope for v1.
OLLAMA_BASE_URL = "http://127.0.0.1:11434"
MODEL_32B = "huihui_ai/qwen2.5-coder-abliterate:32b"
MODEL_7B = "qwen2.5-coder:7b"
MODEL_CHAT = "llama3.2:3b"  # v2.10.1 non-coder instruct, local Fedora

# Per-model backends (v1.3). Each model may point at a different
# Ollama server: the 7b router is small enough to run on a second
# machine (e.g. a Mac on the same LAN), while the 19 GB 32b stays on
# the machine that can hold it. Defaults stay local-only; nothing
# here hardcodes a remote host.

# Gmail (v1.4). The OAuth token lives OUTSIDE the workspace and
# outside the repo — default ~/.arden_runtime/gmail_token.json,
# overridable with ARDEN_GMAIL_TOKEN_PATH. Minted once by
# gmail_setup.py (see GMAIL_SETUP.md); the server only reads it,
# refreshes the access token in place, and never serves it through
# any tool (workspace.py rejects the name too).
GMAIL_TOKEN_PATH = ""
# Cloud fallback (v2.4, Groq). The key lives OUTSIDE the workspace
# and outside the repo: GROQ_API_KEY env var wins, else a JSON file
# ~/.arden_runtime/groq_api_key.json (env ARDEN_GROQ_KEY_FILE
# overrides the path). The free tier is 1,000 requests / 200,000
# tokens per UTC day — the ledger in server/store.py enforces it.
# Groq is NOT in the active chain in v2.8 (its key 403s at the
# account level, Nov 27, 2026) — the chain is Gemini, then
# OpenRouter (below). The Groq settings stay so the provider can be
# re-enabled if the account is fixed.
GROQ_API_BASE = "https://api.groq.com/openai/v1"
GROQ_MODEL_HEAVY = "openai/gpt-oss-120b"
GROQ_MODEL_LIGHT = "openai/gpt-oss-20b"
CLOUD_PROVIDER = "groq"
CLOUD_DAILY_TOKEN_CAP = 200000
CLOUD_DAILY_REQUEST_CAP = 1000
# Cloud fallback chain (v2.8): Gemini first, then OpenRouter.
# Gemini speaks its OpenAI compatibility layer; OpenRouter uses
# only :free models so no credit is spent. Same key pattern as
# Groq: GEMINI_API_KEY / OPENROUTER_API_KEY env var wins, else a
# JSON file ~/.arden_runtime/gemini_key.json /
# ~/.arden_runtime/openrouter_key.json (env ARDEN_GEMINI_KEY_FILE /
# ARDEN_OPENROUTER_KEY_FILE overrides the path). Caps are
# conservative safety bounds, not the providers' real limits.
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_MODEL_HEAVY = "gemini-2.0-flash"
GEMINI_MODEL_LIGHT = "gemini-1.5-flash"
GEMINI_DAILY_TOKEN_CAP = 200000
GEMINI_DAILY_REQUEST_CAP = 1000
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL_HEAVY = "meta-llama/llama-3.1-70b-instruct:free"
OPENROUTER_MODEL_LIGHT = "meta-llama/llama-3.1-8b-instruct:free"
OPENROUTER_DAILY_TOKEN_CAP = 200000
OPENROUTER_DAILY_REQUEST_CAP = 500
CLOUD_CHAIN_ORDER = ("gemini", "openrouter")

# n8n (v2.4). The server runs on the same machine, localhost only
# (default http://localhost:5678). The API key lives OUTSIDE the
# workspace: ARDEN_N8N_API_KEY env var wins, else a JSON file
# ~/.arden_runtime/n8n_api_key.json (env ARDEN_N8N_API_KEY_FILE
# overrides). Webhook names map to URLs in
# ~/.arden_runtime/n8n_hooks.json (env ARDEN_N8N_HOOKS_FILE
# overrides) — raw URLs never appear in chat or the briefing.
N8N_BASE_URL = "http://localhost:5678"

# Alpaca MCP (v2.6). The paper pair lives OUTSIDE the workspace and
# outside the repo: ALPACA_PAPER_API_KEY / ALPACA_PAPER_SECRET_KEY
# env vars win, else a JSON file ~/.arden_runtime/alpaca_paper_key.json
# (env ARDEN_ALPACA_PAPER_KEY_FILE overrides the path). Phase 1 is
# paper-only, read-only — the bridge hardcodes ALPACA_PAPER_TRADE=true
# and refuses mutating tools by name. The live pair is never read.
ALPACA_PAPER_KEY_FILE = ""

# TradingView indicator search (v2.7). The MCP server is a git repo,
# not a package: its src/server.js lives at
# ~/tradingview-indicator-search-mcp-server/src/server.js by default
# (env ARDEN_TV_INDICATOR_SEARCH_PATH overrides). No account, no API
# key — every endpoint the server uses is public. Read-only research
# tools; the bridge refuses anything not in its allowlist.

# Console (v2.8) — Arden drives the laptop's tmux console (route A
# from the Dec 8 design: direct local tmux, no browser tab, no
# tailnet, no ttyd, no password anywhere in the path). The session
# allowlist defaults to ["ante"] — the engine session, the one Zach
# debugs. sora-console and arden-2.8 are never on the default list.
# Env overrides: ARDEN_CONSOLE_SESSIONS (comma-separated names) and
# ARDEN_CONSOLE_ENABLED ("0"/"false"/"no"/"off" disables the tools
# entirely — they vanish from the catalog on restart, which is the
# revoke path). The per-type log lives in the state dir.
CONSOLE_SESSIONS = ("ante",)
CONSOLE_ENABLED = True

# faster-whisper STT: model name as faster-whisper knows it ("base"
# is what Talkernal uses), CPU with int8. Piper TTS: Arden is a
# Russian woman with a very thick accent, so the voice picker prefers
# ru_RU-irina-medium (a Russian voice reading English gives the thick
# accent; English pronunciation will be imperfect — the model was
# trained on Russian phonemes). ARDEN_TTS_VOICE names the preferred
# voice (a name fragment like "ru_RU-irina-medium" or "en_US-amy-medium",
# or a full path to a .onnx file); ARDEN_PIPER_MODEL pins an exact
# .onnx path and wins over the name.
WHISPER_MODEL = "base"
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE_TYPE = "int8"
TTS_VOICE = "ru_RU-irina-medium"

# Heartbeat / colony (v2.2). The heartbeat runs inside the server
# while it is up: every HEARTBEAT_MINUTES it inventories the project
# folders, picks ONE focused job, and either does it or spawns a
# specialist. Env overrides: ARDEN_HEARTBEAT_MINUTES (default 30,
# clamped 5–1440), ARDEN_HEARTBEAT_ENABLED ("0"/"false" disables),
# ARDEN_HEARTBEAT_ROOTS (colon-separated paths, default the
# workspace root; roots outside the workspace are refused).
HEARTBEAT_MINUTES = 30
HEARTBEAT_ENABLED = True
# Stuck-turn clearing (v2.8.1). A chat turn held longer than this
# is treated as stuck and may be cleared by hand from the UI.
# Default is the provider's 900 s model timeout (server/provider.py)
# plus 300 s of margin. Env override: ARDEN_STUCK_TURN_SECONDS
# (clamped 60–86400).
STUCK_TURN_SECONDS = 1200
APPROVAL_TTL_SECONDS = 300  # fixed; no client override
MAX_ROUNDS = 5
MAX_READ_BYTES = 65536
MAX_SEARCH_RESULTS = 100
MAX_TOOL_OUTPUT_CHARS = 6000
NUM_CTX = 32768
STATE_DIR_NAME = ".arden_runtime"
DB_FILE_NAME = "arden_runtime.sqlite3"


def _first_env(names: tuple[str, ...], default: str) -> str:
    """First set, non-empty env var in ``names``; else ``default``.
    Trailing slashes are stripped so URL comparisons stay exact."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.rstrip("/")
    return default


@dataclass(frozen=True)
class RuntimeConfig:
    """Everything the server needs to know at startup."""

    project_dir: Path
    workspace_root: Path
    state_dir: Path
    ollama_base_url: str = OLLAMA_BASE_URL
    ollama_base_url_7b: str = OLLAMA_BASE_URL
    ollama_base_url_32b: str = OLLAMA_BASE_URL
    model_32b: str = MODEL_32B
    model_7b: str = MODEL_7B
    model_chat: str = MODEL_CHAT
    approval_ttl_seconds: int = APPROVAL_TTL_SECONDS
    max_rounds: int = MAX_ROUNDS
    max_read_bytes: int = MAX_READ_BYTES
    max_search_results: int = MAX_SEARCH_RESULTS
    max_tool_output_chars: int = MAX_TOOL_OUTPUT_CHARS
    num_ctx: int = NUM_CTX
    # Voice (v1.2, optional engines).
    whisper_model: str = WHISPER_MODEL
    whisper_device: str = WHISPER_DEVICE
    whisper_compute_type: str = WHISPER_COMPUTE_TYPE
    piper_model: str = ""
    tts_voice: str = TTS_VOICE
    # Gmail (v1.4): path to the OAuth token file. Empty means the
    # default (~/.arden_runtime/gmail_token.json).
    gmail_token_path: str = GMAIL_TOKEN_PATH
    # Cloud fallback (v2.4, Groq).
    cloud_provider: str = CLOUD_PROVIDER
    groq_api_key: str = ""
    groq_key_file: str = ""
    groq_model_heavy: str = GROQ_MODEL_HEAVY
    groq_model_light: str = GROQ_MODEL_LIGHT
    cloud_daily_token_cap: int = CLOUD_DAILY_TOKEN_CAP
    cloud_daily_request_cap: int = CLOUD_DAILY_REQUEST_CAP
    # Cloud fallback chain (v2.8): Gemini, then OpenRouter.
    cloud_chain_order: tuple = CLOUD_CHAIN_ORDER
    gemini_api_key: str = ""
    gemini_key_file: str = ""
    gemini_model_heavy: str = GEMINI_MODEL_HEAVY
    gemini_model_light: str = GEMINI_MODEL_LIGHT
    gemini_daily_token_cap: int = GEMINI_DAILY_TOKEN_CAP
    gemini_daily_request_cap: int = GEMINI_DAILY_REQUEST_CAP
    openrouter_api_key: str = ""
    openrouter_key_file: str = ""
    openrouter_model_heavy: str = OPENROUTER_MODEL_HEAVY
    openrouter_model_light: str = OPENROUTER_MODEL_LIGHT
    openrouter_daily_token_cap: int = OPENROUTER_DAILY_TOKEN_CAP
    openrouter_daily_request_cap: int = OPENROUTER_DAILY_REQUEST_CAP
    # n8n (v2.4).
    n8n_base_url: str = N8N_BASE_URL
    n8n_api_key: str = ""
    n8n_api_key_file: str = ""
    n8n_hooks_file: str = ""
    # Alpaca MCP (v2.6): path to the paper key file. Empty means the
    # default (~/.arden_runtime/alpaca_paper_key.json).
    alpaca_paper_key_file: str = ALPACA_PAPER_KEY_FILE
    # TradingView indicator search (v2.7): path to the MCP server's
    # src/server.js. Empty means the default
    # (~/tradingview-indicator-search-mcp-server/src/server.js).
    tvsearch_server_path: str = ""
    # Heartbeat / colony (v2.2).
    heartbeat_minutes: int = HEARTBEAT_MINUTES
    heartbeat_deadline_seconds: int = 180
    chat_deadline_seconds: int = 600
    tool_deadline_seconds: int = 600
    heartbeat_enabled: bool = HEARTBEAT_ENABLED
    # Stuck-turn clearing (v2.8.1).
    stuck_turn_seconds: int = STUCK_TURN_SECONDS
    # Inventory roots, as given (empty means [workspace_root]).
    # Resolved + confined by HeartbeatService.inventory_roots().
    heartbeat_roots: tuple = ()
    # Console (v2.8): tmux sessions she may type into / read, and
    # the kill switch. Empty sessions means the tools register but
    # refuse every session.
    console_sessions: tuple = CONSOLE_SESSIONS
    console_enabled: bool = CONSOLE_ENABLED

    @property
    def trails_dir(self) -> Path:
        """The pheromone ledger directory (v2.2)."""
        return self.workspace_root / ".arden" / "trails"

    @property
    def plans_dir(self) -> Path:
        """The quantified plans directory (v2.3)."""
        return self.workspace_root / ".arden" / "plans"

    @property
    def skills_dir(self) -> Path:
        """The self-taught skills directory (v2.3)."""
        return self.workspace_root / ".arden" / "skills"

    @property
    def learn_dir(self) -> Path:
        """The learn-attempt records directory (v2.3)."""
        return self.workspace_root / ".arden" / "learn"

    @property
    def db_path(self) -> Path:
        return self.state_dir / DB_FILE_NAME

    @property
    def console_log_path(self) -> Path:
        """One JSON line per approved console.type call (time, task,
        session, exact command) — the accountability log for the
        console tools (v2.8)."""
        return self.state_dir / "console.log"

    @property
    def gmail_token_file(self) -> Path:
        """The OAuth token file (v1.4). Env override wins; otherwise
        the default outside the workspace and outside the repo."""
        if self.gmail_token_path:
            return Path(self.gmail_token_path).expanduser()
        return Path.home() / ".arden_runtime" / "gmail_token.json"

    @property
    def groq_key_file_path(self) -> Path:
        """The Groq key file (v2.4). Env override wins; otherwise
        the default outside the workspace and outside the repo."""
        if self.groq_key_file:
            return Path(self.groq_key_file).expanduser()
        return Path.home() / ".arden_runtime" / "groq_api_key.json"

    @property
    def gemini_key_file_path(self) -> Path:
        """The Gemini key file (v2.8). Env override wins; otherwise
        the default outside the workspace and outside the repo."""
        if self.gemini_key_file:
            return Path(self.gemini_key_file).expanduser()
        return Path.home() / ".arden_runtime" / "gemini_key.json"

    @property
    def openrouter_key_file_path(self) -> Path:
        """The OpenRouter key file (v2.8). Env override wins;
        otherwise the default outside the workspace and outside the
        repo."""
        if self.openrouter_key_file:
            return Path(self.openrouter_key_file).expanduser()
        return Path.home() / ".arden_runtime" / "openrouter_key.json"

    @property
    def n8n_api_key_file_path(self) -> Path:
        """The n8n API key file (v2.4). Env override wins; otherwise
        the default outside the workspace and outside the repo."""
        if self.n8n_api_key_file:
            return Path(self.n8n_api_key_file).expanduser()
        return Path.home() / ".arden_runtime" / "n8n_api_key.json"

    @property
    def n8n_hooks_file_path(self) -> Path:
        """The named n8n webhook map (v2.4). Env override wins;
        otherwise the default outside the workspace."""
        if self.n8n_hooks_file:
            return Path(self.n8n_hooks_file).expanduser()
        return Path.home() / ".arden_runtime" / "n8n_hooks.json"

    @property
    def alpaca_paper_key_file_path(self) -> Path:
        """The Alpaca paper key file (v2.6). Env override wins;
        otherwise the default outside the workspace and outside the
        repo."""
        if self.alpaca_paper_key_file:
            return Path(self.alpaca_paper_key_file).expanduser()
        return Path.home() / ".arden_runtime" / "alpaca_paper_key.json"

    def __post_init__(self):
        # Accept plain strings for the directory fields.
        object.__setattr__(self, "project_dir", Path(self.project_dir).resolve())
        object.__setattr__(self, "workspace_root", Path(self.workspace_root).expanduser().resolve())
        object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser().resolve())

    @property
    def catalog_path(self) -> Path:
        return self.project_dir / "catalog_review.json"

    @property
    def context_path(self) -> Path:
        """ARDEN_CONTEXT.md — the human-editable briefing the server
        loads at startup (v1.3). Editing it + restarting the server
        updates what Arden knows."""
        return self.project_dir / "ARDEN_CONTEXT.md"

    @property
    def static_dir(self) -> Path:
        return self.project_dir / "static"

    @property
    def ui_path(self) -> Path:
        return self.static_dir / "arden.html"

    @classmethod
    def from_env(cls, project_dir: str | Path | None = None) -> "RuntimeConfig":
        if project_dir is None:
            project_dir = Path(__file__).resolve().parent.parent
        project_dir = Path(project_dir).resolve()

        workspace_raw = (
            os.environ.get("ARDEN_WORKSPACE")
            or os.environ.get("ARDEN_WORKSPACE_ROOT")
            or str(project_dir / "workspace")
        )
        workspace_root = Path(workspace_raw).expanduser().resolve()

        state_raw = os.environ.get("ARDEN_RUNTIME_STATE_DIR")
        state_dir = (
            Path(state_raw).expanduser().resolve()
            if state_raw
            else workspace_root / STATE_DIR_NAME
        )

        # Per-model Ollama backends (v1.3). Precedence per model:
        # model-specific var, then the shared var, then localhost.
        # Both the plain and ARDEN_-prefixed spellings are accepted;
        # the plain spelling is the documented one.
        shared_url = _first_env(
            ("OLLAMA_BASE_URL", "ARDEN_OLLAMA_BASE_URL"), OLLAMA_BASE_URL
        )
        url_7b = _first_env(
            (
                "OLLAMA_BASE_URL_7B",
                "ARDEN_OLLAMA_BASE_URL_7B",
                "OLLAMA_BASE_URL",
                "ARDEN_OLLAMA_BASE_URL",
            ),
        "http://127.0.0.1:11434",  # default local Ollama; set OLLAMA_BASE_URL_7B for a remote host
        )
        url_32b = _first_env(
            (
                "OLLAMA_BASE_URL_32B",
                "ARDEN_OLLAMA_BASE_URL_32B",
                "OLLAMA_BASE_URL",
                "ARDEN_OLLAMA_BASE_URL",
            ),
            OLLAMA_BASE_URL,
        )

        # Heartbeat / colony (v2.2).
        try:
            hb_minutes = int(os.environ.get("ARDEN_HEARTBEAT_MINUTES", ""))
        except ValueError:
            hb_minutes = HEARTBEAT_MINUTES
        hb_minutes = max(5, min(1440, hb_minutes or HEARTBEAT_MINUTES))
        # Stuck-turn clearing (v2.8.1).
        try:
            stuck_seconds = int(os.environ.get("ARDEN_STUCK_TURN_SECONDS", ""))
        except ValueError:
            stuck_seconds = STUCK_TURN_SECONDS
        stuck_seconds = max(60, min(86400, stuck_seconds or STUCK_TURN_SECONDS))
        hb_enabled_raw = os.environ.get("ARDEN_HEARTBEAT_ENABLED", "")
        hb_enabled = hb_enabled_raw.strip().lower() not in ("0", "false", "no", "off")
        hb_roots_raw = os.environ.get("ARDEN_HEARTBEAT_ROOTS", "")
        hb_roots = tuple(
            part.strip() for part in hb_roots_raw.split(":") if part.strip()
        )

        # Cloud fallback (v2.4, Groq): caps are ints, clamped to
        # sane ranges so a typo cannot open an unbounded budget.
        try:
            token_cap = int(
                os.environ.get("ARDEN_CLOUD_DAILY_TOKEN_CAP", "")
            )
        except ValueError:
            token_cap = CLOUD_DAILY_TOKEN_CAP
        token_cap = max(1000, min(10_000_000, token_cap or CLOUD_DAILY_TOKEN_CAP))
        try:
            request_cap = int(
                os.environ.get("ARDEN_CLOUD_DAILY_REQUEST_CAP", "")
            )
        except ValueError:
            request_cap = CLOUD_DAILY_REQUEST_CAP
        request_cap = max(10, min(100_000, request_cap or CLOUD_DAILY_REQUEST_CAP))

        # Cloud fallback chain (v2.8): per-provider caps, same
        # clamping; unknown names in the chain order are kept (the
        # chain raises on an unknown provider at startup, loudly).
        def _provider_cap(env_name: str, default: int, lo: int, hi: int) -> int:
            try:
                value = int(os.environ.get(env_name, ""))
            except ValueError:
                value = default
            return max(lo, min(hi, value or default))

        gemini_token_cap = _provider_cap(
            "ARDEN_GEMINI_DAILY_TOKEN_CAP", GEMINI_DAILY_TOKEN_CAP, 1000, 10_000_000
        )
        gemini_request_cap = _provider_cap(
            "ARDEN_GEMINI_DAILY_REQUEST_CAP", GEMINI_DAILY_REQUEST_CAP, 10, 100_000
        )
        openrouter_token_cap = _provider_cap(
            "ARDEN_OPENROUTER_DAILY_TOKEN_CAP",
            OPENROUTER_DAILY_TOKEN_CAP,
            1000,
            10_000_000,
        )
        openrouter_request_cap = _provider_cap(
            "ARDEN_OPENROUTER_DAILY_REQUEST_CAP",
            OPENROUTER_DAILY_REQUEST_CAP,
            10,
            100_000,
        )
        chain_order_raw = os.environ.get("ARDEN_CLOUD_CHAIN_ORDER", "")
        chain_order = tuple(
            part.strip()
            for part in chain_order_raw.split(",")
            if part.strip()
        ) or CLOUD_CHAIN_ORDER

        # Console (v2.8): session allowlist, comma-separated. The
        # variable's presence is what matters — present-but-empty
        # means an empty allowlist (tools register but refuse every
        # session); absent means the default ["ante"].
        sessions_raw = os.environ.get("ARDEN_CONSOLE_SESSIONS")
        if sessions_raw is None:
            console_sessions: tuple = CONSOLE_SESSIONS
        else:
            console_sessions = tuple(
                part.strip()
                for part in sessions_raw.split(",")
                if part.strip()
            )
        console_enabled_raw = os.environ.get("ARDEN_CONSOLE_ENABLED", "")
        console_enabled = console_enabled_raw.strip().lower() not in (
            "0", "false", "no", "off",
        )

        return cls(
            project_dir=project_dir,
            workspace_root=workspace_root,
            state_dir=state_dir,
            ollama_base_url=shared_url,
            ollama_base_url_7b=url_7b,
            ollama_base_url_32b=url_32b,
            model_32b=os.environ.get("ARDEN_LLM_MODEL_32B", MODEL_32B),
            model_7b=os.environ.get("ARDEN_LLM_MODEL_7B", MODEL_7B),
            whisper_model=os.environ.get("ARDEN_WHISPER_MODEL", WHISPER_MODEL),
            whisper_device=os.environ.get("ARDEN_WHISPER_DEVICE", WHISPER_DEVICE),
            whisper_compute_type=os.environ.get(
                "ARDEN_WHISPER_COMPUTE_TYPE", WHISPER_COMPUTE_TYPE
            ),
            piper_model=os.environ.get("ARDEN_PIPER_MODEL", ""),
            tts_voice=os.environ.get("ARDEN_TTS_VOICE", TTS_VOICE),
            gmail_token_path=os.environ.get("ARDEN_GMAIL_TOKEN_PATH", ""),
            cloud_provider=os.environ.get("ARDEN_CLOUD_PROVIDER", CLOUD_PROVIDER),
            groq_api_key=os.environ.get("GROQ_API_KEY", ""),
            groq_key_file=os.environ.get("ARDEN_GROQ_KEY_FILE", ""),
            groq_model_heavy=os.environ.get("ARDEN_GROQ_MODEL_HEAVY", GROQ_MODEL_HEAVY),
            groq_model_light=os.environ.get("ARDEN_GROQ_MODEL_LIGHT", GROQ_MODEL_LIGHT),
            cloud_daily_token_cap=token_cap,
            cloud_daily_request_cap=request_cap,
            cloud_chain_order=chain_order,
            gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            gemini_key_file=os.environ.get("ARDEN_GEMINI_KEY_FILE", ""),
            gemini_model_heavy=os.environ.get("ARDEN_GEMINI_MODEL_HEAVY", GEMINI_MODEL_HEAVY),
            gemini_model_light=os.environ.get("ARDEN_GEMINI_MODEL_LIGHT", GEMINI_MODEL_LIGHT),
            gemini_daily_token_cap=gemini_token_cap,
            gemini_daily_request_cap=gemini_request_cap,
            openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", ""),
            openrouter_key_file=os.environ.get("ARDEN_OPENROUTER_KEY_FILE", ""),
            openrouter_model_heavy=os.environ.get("ARDEN_OPENROUTER_MODEL_HEAVY", OPENROUTER_MODEL_HEAVY),
            openrouter_model_light=os.environ.get("ARDEN_OPENROUTER_MODEL_LIGHT", OPENROUTER_MODEL_LIGHT),
            openrouter_daily_token_cap=openrouter_token_cap,
            openrouter_daily_request_cap=openrouter_request_cap,
            n8n_base_url=os.environ.get("ARDEN_N8N_BASE_URL", N8N_BASE_URL),
            n8n_api_key=os.environ.get("ARDEN_N8N_API_KEY", ""),
            n8n_api_key_file=os.environ.get("ARDEN_N8N_API_KEY_FILE", ""),
            n8n_hooks_file=os.environ.get("ARDEN_N8N_HOOKS_FILE", ""),
            alpaca_paper_key_file=os.environ.get("ARDEN_ALPACA_PAPER_KEY_FILE", ""),
            tvsearch_server_path=os.environ.get("ARDEN_TV_INDICATOR_SEARCH_PATH", ""),
            heartbeat_minutes=hb_minutes,
            heartbeat_enabled=hb_enabled,
            stuck_turn_seconds=stuck_seconds,
            heartbeat_roots=hb_roots,
            console_sessions=console_sessions,
            console_enabled=console_enabled,
        )
