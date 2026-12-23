# © 2026 Zachary Scott Nelson (O.G. Interwebs) / ANTE — MIT License.
"""Arden v2.10 Auto routing — replaces choose_model() keyword logic.

Why (2026-12-22 live): a trivial status question went to the 32b
and produced ~110 chars in 5+ minutes. Root causes in v2.9 loop.py:
  * SUBSTRING keyword match: "run" matched "running", "read"
    matched "already", etc. One weak keyword escalated to 32b.
  * len(message) > 400 escalated — the heartbeat prompt is always
    >400 chars, so every heartbeat ran on the slow 32b and held
    the shared lock while doing it.

v2.10 policy:
  * Explicit selector choice always wins (7b / 32b / cloud).
  * Heartbeat kind: ALWAYS 7b router. It inventories and notes;
    it never needs heavy reasoning, and it must be fast.
  * Chat/status/greeting/short questions: 7b.
  * 32b only on strong signals: code block, file path, explicit
    multi-step/plan language, or >=2 distinct heavy keywords
    (word-boundary matched), or very long AND heavy.
  * Cloud only on explicit request phrases (unchanged).
  * Reachability fallback: if the chosen backend is down (health
    dict injected), fall to the other local backend and say why.
    Never silently route to a dead backend; never claim health
    that was not measured.
  * 7b tool-call escalation (loop.py) should fire only for
    mutating/approval-gated tools; read-only tools may execute
    from a 7b turn. See snippets/loop-escalation.md.
"""
from __future__ import annotations

import re

HEAVY_KEYWORDS = (
    "refactor", "debug", "implement", "migrate", "architecture",
    "multi-step", "step by step", "codebase", "algorithm",
    "optimize", "benchmark", "root cause", "stack trace",
)
CODE_HINTS = ("```", "def ", "class ", "function(", "import ", "traceback")
_PATH_RE = re.compile(r"[\w.~/-]+/[\w.~/-]+|\.(py|md|json|js|ts|html|css|toml|ya?ml|sh|txt|log|csv)\b")
_STATUS_RE = re.compile(
    r"\b(status|healthy|health|version|which model|are you (up|ok|running)|"
    r"hello|hi|hey|thanks|thank you|good (morning|night|evening))\b")
_CLOUD_PHRASES = (
    "use the cloud", "ask gemini", "ask groq", "use groq", "use gemini", "ask openrouter",
    "use openrouter", "cloud model", "heavy reasoning",
)


def _heavy_hits(lowered: str) -> list[str]:
    return [k for k in HEAVY_KEYWORDS
            if re.search(r"\b" + re.escape(k) + r"\b", lowered)]


def decide(message: str, choice: str = "auto", kind: str = "chat",
           health: dict | None = None) -> tuple[str, str]:
    """Return (model_key, reason). model_key: '7b'|'32b'|'cloud'.

    health: optional {"7b": bool, "32b": bool} measured reachability.
    """
    choice = (choice or "auto").lower()
    if choice in ("7b", "32b", "cloud"):
        key, reason = choice, f"explicit selector: {choice}"
    elif kind == "heartbeat":
        key, reason = "7b", "heartbeat always routes to 7b router"
    else:
        lowered = (message or "").lower()
        if any(p in lowered for p in _CLOUD_PHRASES):
            key, reason = "cloud", "explicit cloud request phrase"
        elif any(h in lowered for h in CODE_HINTS) or _PATH_RE.search(message or ""):
            key, reason = "32b", "code/path signal"
        elif len(_heavy_hits(lowered)) >= 2:
            key, reason = "32b", f"heavy keywords: {_heavy_hits(lowered)}"
        elif len(message or "") > 1200 and _heavy_hits(lowered):
            key, reason = "32b", "very long + heavy keyword"
        elif _STATUS_RE.search(lowered) or len(message or "") <= 400:
            key, reason = "7b", "chat/status/short turn -> 7b router"
        else:
            key, reason = "7b", "default -> 7b router (escalate on tool need)"

    # Reachability fallback (local backends only; cloud chain has
    # its own fallback in loop.py).
    if health and key in ("7b", "32b") and health.get(key) is False:
        other = "32b" if key == "7b" else "7b"
        if health.get(other) is not False:
            return other, f"{reason}; {key} backend unreachable, fell back to {other}"
        return key, f"{reason}; WARNING both local backends unreachable"
    return key, reason
