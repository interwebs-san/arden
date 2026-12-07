"""Cloud fallback chain (v2.8) — Gemini, then OpenRouter.

The chain is a heavy-reasoning fallback next to the local Ollama
backends. The local 32b is the default, always; the chain runs only
when the user explicitly asks for the cloud or picks the cloud model.

Why a chain: Groq was the original cloud provider (v2.4), but its
key returns HTTP 403 even when freshly created (Nov 27, 2026) —
account-level, not a bad key — so Groq is EXCLUDED from the active
chain. All Groq code stays intact (GroqClient, config, tests) so it
can be re-enabled if the account is fixed; it is simply not in the
chain. The chain order is Gemini first, then OpenRouter; a failure
on Gemini (not configured, over budget, 429, API error) falls
through to OpenRouter, and if both fail the turn falls back to the
local 32b, exactly like the old Groq fallback.

All three providers speak the same OpenAI-compatible API: POST
/chat/completions with a Bearer key, stdlib urllib only, same
pattern as the Gmail client. Gemini's endpoint is the OpenAI
compatibility layer at
https://generativelanguage.googleapis.com/v1beta/openai/; OpenRouter
is https://openrouter.ai/api/v1 (free Llama models only, so no
credit is spent — the recommended HTTP-Referer / X-Title headers
are sent). Free-tier caps are enforced per provider per UTC day by
the ledger in server/store.py (keyed by (provider, model), so no
schema change was needed): Gemini 1,000 requests / 200,000 tokens,
OpenRouter 500 requests / 200,000 tokens. A 429 is recorded and
moves the chain to the next provider.

Privacy is the point of the design: a cloud call sends a TRIMMED
system prompt (role + task only) and the turn's user messages —
never the full ARDEN_CONTEXT.md briefing, never credentials, keys,
codes, or .env content. The trimmed prompt is a module constant so
a test can assert exactly what leaves the machine. The trim happens
in CloudClient.complete, so no provider implementation can ever
see the briefing.

Each key lives OUTSIDE the workspace and outside the repo: the
<PROVIDER>_API_KEY env var wins, else a JSON file
``~/.arden_runtime/<provider>_key.json`` (``{"api_key": "..."}``,
env ``ARDEN_<PROVIDER>_KEY_FILE`` overrides the path). No key → the
client reports not-configured and the chain moves on — a clean
degrade, never a crash. The key is never logged, never returned in
any status dict, and never sent anywhere except the Authorization
header of that provider's calls.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

# --- Groq (v2.4; kept intact, NOT in the active chain, v2.8) --------
GROQ_API_BASE = "https://api.groq.com/openai/v1"
GROQ_MODEL_HEAVY = "openai/gpt-oss-120b"
GROQ_MODEL_LIGHT = "openai/gpt-oss-20b"
PROVIDER_NAME = "groq"

# --- Gemini (v2.8, first in the chain) --------------------------------
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_MODEL_HEAVY = "gemini-2.0-flash"
GEMINI_MODEL_LIGHT = "gemini-1.5-flash"
GEMINI_DAILY_TOKEN_CAP = 200000
GEMINI_DAILY_REQUEST_CAP = 1000

# --- OpenRouter (v2.8, second in the chain) ---------------------------
OPENROUTER_API_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL_HEAVY = "meta-llama/llama-3.1-70b-instruct:free"
OPENROUTER_MODEL_LIGHT = "meta-llama/llama-3.1-8b-instruct:free"
OPENROUTER_DAILY_TOKEN_CAP = 200000
OPENROUTER_DAILY_REQUEST_CAP = 500
# Recommended by OpenRouter; identifies the app, spends nothing.
OPENROUTER_HEADERS = {
    "HTTP-Referer": "http://127.0.0.1:8765",
    "X-Title": "Arden",
}

# Chain order (v2.8): Gemini first, then OpenRouter. Config may
# override it (ARDEN_CLOUD_CHAIN_ORDER, comma-separated).
CHAIN_ORDER = ("gemini", "openrouter")

# Free-tier caps (Groq's, verified Nov 24, 2026; Gemini's and
# OpenRouter's are conservative safety bounds, not the providers'
# real limits). Env overrides in config.py; the ledger enforces
# these per UTC day.
DEFAULT_DAILY_TOKEN_CAP = 200000
DEFAULT_DAILY_REQUEST_CAP = 1000
# Three 429s in one day and the client stops asking that provider
# until tomorrow.
MAX_RATE_LIMITED_PER_DAY = 3

DEFAULT_KEY_PATH = Path.home() / ".arden_runtime" / "groq_api_key.json"
KEY_FILE_NAME = "groq_api_key.json"
GEMINI_DEFAULT_KEY_PATH = Path.home() / ".arden_runtime" / "gemini_key.json"
OPENROUTER_DEFAULT_KEY_PATH = (
    Path.home() / ".arden_runtime" / "openrouter_key.json"
)

# The ONLY system prompt that ever leaves the machine. Short on
# purpose: role + task, no briefing, no personal details, nothing
# the user would not want read by a cloud provider.
CLOUD_SYSTEM_PROMPT = (
    "You are Arden, a helpful local assistant. Answer the user's "
    "question directly and plainly, in as much depth as it needs. "
    "You are a reasoning helper for this one turn — you have no "
    "tools, no files, and no memory of anything outside this "
    "conversation. If you do not know something, say so; do not "
    "invent facts, file contents, prices, or results."
)

# A cloud turn is reasoning, not a tool turn: no tool calls are
# requested and none are accepted back.
_CLOUD_MAX_TOKENS = 4096


# --- errors ------------------------------------------------------------
# Generic errors (v2.8): the chain and the loop catch these, so a
# failure on any provider is the same shape. Each provider keeps
# its own subclasses so existing catches still work.
class CloudNotConfiguredError(Exception):
    """No API key is available for this provider. The caller falls
    back to the next provider, then to local — never a stack trace
    to the user."""


class CloudApiError(Exception):
    """A cloud API call failed (status + the API's message)."""


class CloudRateLimitedError(CloudApiError):
    """The provider answered 429. Recorded in the ledger; the chain
    moves to the next provider."""


class GroqNotConfiguredError(CloudNotConfiguredError):
    """No Groq API key is available."""


class GroqApiError(CloudApiError):
    """A Groq API call failed (status + the API's message)."""


class GroqRateLimitedError(GroqApiError, CloudRateLimitedError):
    """Groq answered 429. Recorded in the ledger; the turn falls
    back to local."""


class GeminiNotConfiguredError(CloudNotConfiguredError):
    """No Gemini API key is available."""


class GeminiApiError(CloudApiError):
    """A Gemini API call failed (status + the API's message)."""


class GeminiRateLimitedError(GeminiApiError, CloudRateLimitedError):
    """Gemini answered 429. Recorded in the ledger; the chain moves
    to the next provider."""


class OpenRouterNotConfiguredError(CloudNotConfiguredError):
    """No OpenRouter API key is available."""


class OpenRouterApiError(CloudApiError):
    """An OpenRouter API call failed (status + the API's message)."""


class OpenRouterRateLimitedError(OpenRouterApiError, CloudRateLimitedError):
    """OpenRouter answered 429. Recorded in the ledger; the chain
    moves to the next provider."""


# --- key loading -------------------------------------------------------
def load_key_for(
    env_var: str,
    file_env_var: str,
    default_file: str | Path,
    path: str | Path | None = None,
) -> str | None:
    """The API key for one provider: the <PROVIDER>_API_KEY env var
    wins, else the JSON key file (env <PROVIDER>_KEY_FILE overrides
    the path). Returns None when there is no usable key. The value
    is never logged."""
    env_key = os.environ.get(env_var, "").strip()
    if env_key:
        return env_key
    if path is None:
        raw = os.environ.get(file_env_var, "").strip()
        path = Path(raw).expanduser() if raw else Path(default_file)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("api_key")
    return value.strip() if isinstance(value, str) and value.strip() else None


def default_key_path() -> Path:
    return DEFAULT_KEY_PATH


def key_path_from_env() -> Path:
    raw = os.environ.get("ARDEN_GROQ_KEY_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_KEY_PATH


def load_key(path: str | Path | None = None) -> str | None:
    """The Groq API key: GROQ_API_KEY env var wins, else the JSON
    key file. Returns None when there is no usable key. The value
    is never logged."""
    return load_key_for(
        "GROQ_API_KEY", "ARDEN_GROQ_KEY_FILE", DEFAULT_KEY_PATH, path
    )


def load_gemini_key(path: str | Path | None = None) -> str | None:
    """The Gemini API key: GEMINI_API_KEY env var wins, else the
    JSON key file."""
    return load_key_for(
        "GEMINI_API_KEY",
        "ARDEN_GEMINI_KEY_FILE",
        GEMINI_DEFAULT_KEY_PATH,
        path,
    )


def load_openrouter_key(path: str | Path | None = None) -> str | None:
    """The OpenRouter API key: OPENROUTER_API_KEY env var wins,
    else the JSON key file."""
    return load_key_for(
        "OPENROUTER_API_KEY",
        "ARDEN_OPENROUTER_KEY_FILE",
        OPENROUTER_DEFAULT_KEY_PATH,
        path,
    )


def save_key(path: str | Path, api_key: str) -> None:
    """Write the key file with owner-only permissions (0600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"api_key": api_key}, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _estimate_tokens(text: str) -> int:
    """Rough token count when the API returns no usage object:
    ~4 characters per token. Only a fallback; real usage wins."""
    return max(1, len(text or "") // 4)


# --- provider clients --------------------------------------------------
class _OpenAiCompatibleClient:
    """One OpenAI-compatible chat-completions call over stdlib urllib.

    Subclasses set the provider constants (base URL, key env vars,
    key file, models, error classes, extra headers). ``transport``
    is injectable for tests: a callable
    ``(method, url, headers, body_bytes) -> (status, parsed_json)``.
    The default transport does the real HTTPS call.
    """

    PROVIDER = "groq"
    DISPLAY_NAME = "Groq"
    API_BASE = GROQ_API_BASE
    KEY_ENV_VAR = "GROQ_API_KEY"
    KEY_FILE_ENV_VAR = "ARDEN_GROQ_KEY_FILE"
    DEFAULT_KEY_FILE = DEFAULT_KEY_PATH
    KEY_HINT = "console.groq.com/keys"
    MODEL_HEAVY = GROQ_MODEL_HEAVY
    MODEL_LIGHT = GROQ_MODEL_LIGHT
    EXTRA_HEADERS: dict = {}
    ERROR_NOT_CONFIGURED = GroqNotConfiguredError
    ERROR_API = GroqApiError
    ERROR_RATE_LIMITED = GroqRateLimitedError

    def __init__(
        self,
        api_key: str | None = None,
        key_path: str | Path | None = None,
        base_url: str | None = None,
        transport=None,
    ):
        self._api_key = (
            api_key if api_key is not None else self.load_key(key_path)
        )
        self.base_url = (base_url or type(self).API_BASE).rstrip("/")
        self._transport = transport or self._urllib_transport

    @classmethod
    def load_key(cls, path: str | Path | None = None) -> str | None:
        return load_key_for(
            cls.KEY_ENV_VAR, cls.KEY_FILE_ENV_VAR, cls.DEFAULT_KEY_FILE, path
        )

    @property
    def provider(self) -> str:
        return type(self).PROVIDER

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _require_key(self) -> str:
        if not self._api_key:
            raise type(self).ERROR_NOT_CONFIGURED(
                f"{type(self).DISPLAY_NAME} is not connected. Create a free "
                f"key at {type(self).KEY_HINT} and set "
                f"{type(self).KEY_ENV_VAR}, or put it in "
                f"~/.arden_runtime/{type(self).DEFAULT_KEY_FILE.name} — the "
                "local models keep working without it."
            )
        return self._api_key

    @staticmethod
    def _urllib_transport(method, url, headers, body_bytes):
        req = urllib.request.Request(url, data=body_bytes, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except ValueError:
                parsed = {}
            return exc.code, parsed

    @staticmethod
    def _api_error_message(parsed: dict) -> str:
        error = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(error, dict):
            return str(error.get("message") or error)
        if error:
            return str(error)
        return "unknown error"

    def complete(
        self, messages: list[dict], model: str | None = None
    ) -> dict:
        """One non-streaming chat completion.

        ``messages`` is the turn's history; only the non-system
        messages are sent, under CLOUD_SYSTEM_PROMPT — the full
        briefing never leaves the machine. Returns
        ``{"content": str, "tokens_in": int, "tokens_out": int}``.
        Raises the provider's NotConfiguredError, RateLimitedError
        (429), or ApiError.
        """
        key = self._require_key()
        model = model or type(self).MODEL_HEAVY
        user_messages = [
            {"role": m.get("role", "user"), "content": m.get("content", "")}
            for m in (messages or [])
            if (m.get("role") or "") != "system"
        ]
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": CLOUD_SYSTEM_PROMPT},
                *user_messages,
            ],
            "max_completion_tokens": _CLOUD_MAX_TOKENS,
            "stream": False,
        }
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        headers.update(type(self).EXTRA_HEADERS)
        status, parsed = self._transport(
            "POST",
            f"{self.base_url}/chat/completions",
            headers,
            body,
        )
        if status == 429:
            raise type(self).ERROR_RATE_LIMITED(
                f"{type(self).DISPLAY_NAME} rate limit (HTTP 429): "
                f"{self._api_error_message(parsed)}"
            )
        if status >= 400:
            raise type(self).ERROR_API(
                f"{type(self).DISPLAY_NAME} chat completion failed "
                f"(HTTP {status}): {self._api_error_message(parsed)}"
            )
        choices = parsed.get("choices") or []
        content = ""
        if choices:
            content = (choices[0].get("message") or {}).get("content") or ""
        usage = parsed.get("usage") or {}
        tokens_in = usage.get("prompt_tokens")
        tokens_out = usage.get("completion_tokens")
        if tokens_in is None:
            tokens_in = _estimate_tokens(
                "".join(m["content"] for m in user_messages)
                + CLOUD_SYSTEM_PROMPT
            )
        if tokens_out is None:
            tokens_out = _estimate_tokens(content)
        return {
            "content": content,
            "tokens_in": int(tokens_in),
            "tokens_out": int(tokens_out),
        }


class GroqClient(_OpenAiCompatibleClient):
    """Minimal Groq chat-completions client over stdlib urllib.

    Kept intact from v2.4 (now a thin subclass of the shared
    OpenAI-compatible client). NOT in the active chain in v2.8 —
    its key 403s at the account level — but the code stays so it
    can be re-enabled if the account is fixed.
    """


class GeminiClient(_OpenAiCompatibleClient):
    """Gemini chat-completions client (v2.8, first in the chain).

    Gemini's OpenAI compatibility layer: POST /chat/completions at
    https://generativelanguage.googleapis.com/v1beta/openai/ with
    a Bearer key (created free at Google AI Studio). The key is
    53 chars and starts with AQ.REDACTED-EXAMPLE — the prefix is not validated;
    the API test is the real check.
    """

    PROVIDER = "gemini"
    DISPLAY_NAME = "Gemini"
    API_BASE = GEMINI_API_BASE
    KEY_ENV_VAR = "GEMINI_API_KEY"
    KEY_FILE_ENV_VAR = "ARDEN_GEMINI_KEY_FILE"
    DEFAULT_KEY_FILE = GEMINI_DEFAULT_KEY_PATH
    KEY_HINT = "Google AI Studio (aistudio.google.com)"
    MODEL_HEAVY = GEMINI_MODEL_HEAVY
    MODEL_LIGHT = GEMINI_MODEL_LIGHT
    ERROR_NOT_CONFIGURED = GeminiNotConfiguredError
    ERROR_API = GeminiApiError
    ERROR_RATE_LIMITED = GeminiRateLimitedError


class OpenRouterClient(_OpenAiCompatibleClient):
    """OpenRouter chat-completions client (v2.8, second in the chain).

    POST /chat/completions at https://openrouter.ai/api/v1 with a
    Bearer key (created free at openrouter.ai/keys). Only ``:free``
    models are used, so no credit is spent; the recommended
    HTTP-Referer / X-Title headers are sent with every call.
    """

    PROVIDER = "openrouter"
    DISPLAY_NAME = "OpenRouter"
    API_BASE = OPENROUTER_API_BASE
    KEY_ENV_VAR = "OPENROUTER_API_KEY"
    KEY_FILE_ENV_VAR = "ARDEN_OPENROUTER_KEY_FILE"
    DEFAULT_KEY_FILE = OPENROUTER_DEFAULT_KEY_PATH
    KEY_HINT = "openrouter.ai/keys"
    MODEL_HEAVY = OPENROUTER_MODEL_HEAVY
    MODEL_LIGHT = OPENROUTER_MODEL_LIGHT
    EXTRA_HEADERS = dict(OPENROUTER_HEADERS)
    ERROR_NOT_CONFIGURED = OpenRouterNotConfiguredError
    ERROR_API = OpenRouterApiError
    ERROR_RATE_LIMITED = OpenRouterRateLimitedError


# --- budget-enforced clients -------------------------------------------
_PROVIDER_SPECS = {
    "groq": {
        "display": "Groq",
        "client_cls": GroqClient,
        "model_heavy": GROQ_MODEL_HEAVY,
        "model_light": GROQ_MODEL_LIGHT,
        "token_cap": DEFAULT_DAILY_TOKEN_CAP,
        "request_cap": DEFAULT_DAILY_REQUEST_CAP,
        "api_error": GroqApiError,
        "detail_not_connected": (
            "Groq is not connected — create a free key at "
            "console.groq.com/keys (see the README); local models "
            "keep working without it"
        ),
    },
    "gemini": {
        "display": "Gemini",
        "client_cls": GeminiClient,
        "model_heavy": GEMINI_MODEL_HEAVY,
        "model_light": GEMINI_MODEL_LIGHT,
        "token_cap": GEMINI_DAILY_TOKEN_CAP,
        "request_cap": GEMINI_DAILY_REQUEST_CAP,
        "api_error": GeminiApiError,
        "detail_not_connected": (
            "Gemini is not connected — create a free key at Google "
            "AI Studio (see the README); local models keep working "
            "without it"
        ),
    },
    "openrouter": {
        "display": "OpenRouter",
        "client_cls": OpenRouterClient,
        "model_heavy": OPENROUTER_MODEL_HEAVY,
        "model_light": OPENROUTER_MODEL_LIGHT,
        "token_cap": OPENROUTER_DAILY_TOKEN_CAP,
        "request_cap": OPENROUTER_DAILY_REQUEST_CAP,
        "api_error": OpenRouterApiError,
        "detail_not_connected": (
            "OpenRouter is not connected — create a free key at "
            "openrouter.ai/keys (see the README); local models keep "
            "working without it"
        ),
    },
}


def _infer_provider(client) -> str:
    """The provider name for a client instance — explicit is
    better, but a passed-in client (tests) is usually a Groq
    stand-in, so unknown clients default to groq."""
    if isinstance(client, GeminiClient):
        return "gemini"
    if isinstance(client, OpenRouterClient):
        return "openrouter"
    return "groq"


class CloudClient:
    """The budget-enforced cloud fallback for one provider.

    Wraps a provider client with the ledger from server/store.py:
    every call checks the day's caps first, records the spend
    after, and records 429s. ``chat_stream`` yields the same event
    shapes as OllamaClient.chat_stream (one token event with the
    whole reply, then a final message with no tool calls) so the
    agent loop can consume it unchanged — a cloud turn is
    reasoning-only, never a tool turn.
    """

    def __init__(
        self,
        store,
        config=None,
        client: _OpenAiCompatibleClient | None = None,
        provider: str | None = None,
    ):
        self.store = store
        self.config = config
        provider = provider or _infer_provider(client)
        if provider not in _PROVIDER_SPECS:
            raise ValueError(f"unknown cloud provider: {provider}")
        spec = _PROVIDER_SPECS[provider]
        self.provider = provider
        self.model_heavy = (
            (getattr(config, f"{provider}_model_heavy", None) or spec["model_heavy"])
            if config is not None
            else spec["model_heavy"]
        )
        self.model_light = (
            (getattr(config, f"{provider}_model_light", None) or spec["model_light"])
            if config is not None
            else spec["model_light"]
        )
        if provider == "groq":
            token_cap_attr = "cloud_daily_token_cap"
            request_cap_attr = "cloud_daily_request_cap"
        else:
            token_cap_attr = f"{provider}_daily_token_cap"
            request_cap_attr = f"{provider}_daily_request_cap"
        self.daily_token_cap = (
            int(getattr(config, token_cap_attr, None) or spec["token_cap"])
            if config is not None
            else spec["token_cap"]
        )
        self.daily_request_cap = (
            int(getattr(config, request_cap_attr, None) or spec["request_cap"])
            if config is not None
            else spec["request_cap"]
        )
        self._api_error = spec["api_error"]
        self._detail_not_connected = spec["detail_not_connected"]
        self._display = spec["display"]
        if client is not None:
            self.client = client
        else:
            self.client = spec["client_cls"](
                api_key=(getattr(config, f"{provider}_api_key", "") or None)
                if config is not None
                else None,
                key_path=(getattr(config, f"{provider}_key_file", "") or None)
                if config is not None
                else None,
            )

    @property
    def configured(self) -> bool:
        return self.client.configured

    def status(self) -> dict:
        """For /health: configured or not, today's spend per model,
        and what is left of the day's budget. Never includes the key."""
        rows = self.store.cloud_today_all(self.provider)
        by_model = {r["model"]: r for r in rows}
        models = {}
        for model in (self.model_heavy, self.model_light):
            row = by_model.get(
                model,
                {
                    "requests": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "rate_limited": 0,
                },
            )
            spent = int(row["tokens_in"]) + int(row["tokens_out"])
            models[model] = {
                "requests": int(row["requests"]),
                "tokens_in": int(row["tokens_in"]),
                "tokens_out": int(row["tokens_out"]),
                "tokens_spent": spent,
                "rate_limited": int(row["rate_limited"]),
                "requests_remaining": max(
                    0, self.daily_request_cap - int(row["requests"])
                ),
                "tokens_remaining": max(0, self.daily_token_cap - spent),
            }
        total_requests = sum(m["requests"] for m in models.values())
        total_spent = sum(m["tokens_spent"] for m in models.values())
        return {
            "configured": self.configured,
            "provider": self.provider,
            "models": models,
            "daily_token_cap": self.daily_token_cap,
            "daily_request_cap": self.daily_request_cap,
            "requests_remaining": max(0, self.daily_request_cap - total_requests),
            "tokens_remaining": max(0, self.daily_token_cap - total_spent),
            "detail": (
                "connected" if self.configured else self._detail_not_connected
            ),
        }

    def check_budget(self, model: str) -> tuple[bool, str]:
        """True + "" when a call may go ahead; False + a plain
        reason when the day's budget is spent or the provider
        answered 429 too often today."""
        if not self.configured:
            return False, f"{self._display} is not connected"
        row = self.store.cloud_today(self.provider, model)
        if int(row["rate_limited"]) >= MAX_RATE_LIMITED_PER_DAY:
            return (
                False,
                f"{self._display} answered 429 too often today — local "
                "only until tomorrow",
            )
        if int(row["requests"]) >= self.daily_request_cap:
            return (
                False,
                f"{self._display}'s day budget is spent "
                f"({self.daily_request_cap} requests) — local only "
                "until tomorrow",
            )
        spent = int(row["tokens_in"]) + int(row["tokens_out"])
        if spent >= self.daily_token_cap:
            return (
                False,
                f"{self._display}'s day budget is spent "
                f"({self.daily_token_cap} tokens) — local only until "
                "tomorrow",
            )
        return True, ""

    def complete(
        self, messages: list[dict], model: str | None = None
    ) -> dict:
        """Budget-checked completion. Records the spend on success
        and the 429 on rate limit. Raises the provider's
        NotConfiguredError / RateLimitedError / ApiError (all also
        catchable as the generic Cloud* errors).

        The trim happens HERE, not in the provider client: the
        client receives only the trimmed prompt (CLOUD_SYSTEM_PROMPT
        + the turn's user messages), so no provider implementation
        can ever see the briefing."""
        model = model or self.model_heavy
        ok, reason = self.check_budget(model)
        if not ok:
            raise self._api_error(reason)
        trimmed = [
            {"role": "system", "content": CLOUD_SYSTEM_PROMPT},
            *(
                {"role": m.get("role", "user"), "content": m.get("content", "")}
                for m in (messages or [])
                if (m.get("role") or "") != "system"
            ),
        ]
        try:
            result = self.client.complete(trimmed, model=model)
        except CloudRateLimitedError:
            self.store.cloud_record_429(self.provider, model)
            raise
        self.store.cloud_record(
            self.provider, model, result["tokens_in"], result["tokens_out"]
        )
        return result

    def chat_stream(self, messages: list[dict], model: str | None = None):
        """Loop-compatible stream: one token event with the whole
        reply, then a final message with no tool calls. A cloud turn
        is reasoning-only — the loop feeds the reply back as text and
        the turn ends there."""
        result = self.complete(messages, model=model)
        content = result["content"]
        if content:
            yield {"kind": "token", "text": content}
        yield {
            "kind": "final",
            "message": {
                "role": "assistant",
                "content": content,
                "tool_calls": [],
            },
        }


# --- the chain ---------------------------------------------------------
class CloudChain:
    """The cloud fallback chain (v2.8): ordered budget-enforced
    per-provider clients — Gemini first, then OpenRouter. Groq is
    deliberately NOT in the chain (its key 403s at the account
    level); a CloudClient for Groq stays available in app.py so
    the code path is not lost.

    ``chat_stream`` tries each provider in order and yields the
    same event shapes as OllamaClient.chat_stream, so the agent
    loop consumes it unchanged. A provider that is not configured,
    over budget, rate-limited, or erroring is skipped; if every
    provider fails, the last error is raised and the loop falls
    back to local 32b. Spend is recorded under the provider that
    actually served the call.
    """

    def __init__(
        self,
        store,
        config=None,
        clients: list[CloudClient] | None = None,
        order: list[str] | tuple[str, ...] | None = None,
    ):
        self.store = store
        self.config = config
        if clients is not None:
            self.clients = list(clients)
        else:
            names = list(order or self._default_order())
            self.clients = [
                CloudClient(store, config, provider=name) for name in names
            ]
        self.order = [c.provider for c in self.clients]

    def _default_order(self) -> list[str]:
        raw = None
        if self.config is not None:
            raw = getattr(self.config, "cloud_chain_order", None)
        if raw:
            names = [p.strip() for p in raw if p.strip()]
            if names:
                return names
        return list(CHAIN_ORDER)

    @property
    def configured(self) -> bool:
        return any(c.configured for c in self.clients)

    def status(self) -> dict:
        """For /health: per-provider status plus the first
        provider's caps as top-level aggregates (so the old
        single-provider health shape keeps working). Never
        includes any key."""
        providers = {c.provider: c.status() for c in self.clients}
        first = self.clients[0].status() if self.clients else {}
        parts = []
        for name in self.order:
            st = providers.get(name, {})
            if st.get("configured"):
                parts.append(
                    f"{name}: {st.get('requests_remaining', 0)} requests, "
                    f"{st.get('tokens_remaining', 0)} tokens left today"
                )
            else:
                parts.append(f"{name}: not connected")
        return {
            "configured": self.configured,
            "chain": list(self.order),
            "providers": providers,
            "daily_token_cap": first.get("daily_token_cap", 0),
            "daily_request_cap": first.get("daily_request_cap", 0),
            "requests_remaining": first.get("requests_remaining", 0),
            "tokens_remaining": first.get("tokens_remaining", 0),
            "detail": "; ".join(parts) if parts else "no cloud providers",
        }

    def complete(
        self, messages: list[dict], model: str | None = None
    ) -> dict:
        """First provider that serves wins. Raises the last
        provider's error when every provider fails (a generic
        CloudApiError when the chain is empty)."""
        last_exc: Exception | None = None
        for client in self.clients:
            try:
                return client.complete(messages, model=model)
            except (
                CloudNotConfiguredError,
                CloudRateLimitedError,
                CloudApiError,
            ) as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            raise last_exc
        raise CloudApiError("No cloud providers are configured")

    def chat_stream(self, messages: list[dict], model: str | None = None):
        """Loop-compatible stream: the first provider that serves
        yields one token event with the whole reply, then a final
        message with no tool calls."""
        result = self.complete(messages, model=model)
        content = result["content"]
        if content:
            yield {"kind": "token", "text": content}
        yield {
            "kind": "final",
            "message": {
                "role": "assistant",
                "content": content,
                "tool_calls": [],
            },
        }
