"""Catalog bridge — loads the reviewed catalog at startup (§1.1, §8.6).

The catalog is seeded from ``catalog_review.json`` shipped in this
directory (static data, NOT a live import of the ANTE tree — the
newer registry cannot be imported as placed, P2-01).

Runtime overlay (coordinator decision): EXPOSED ⟺ HAS A REAL v1
HANDLER. Every entry with exposed:true must have a real handler the
loop can invoke. ``catalog_review.json`` itself is kept as the
reviewed record and is never edited; flips live here, with the
reason, and are recorded in README.md.
"""

from __future__ import annotations

import json
from pathlib import Path

from .alpaca_mcp import ALLOWED_TOOLS
from .tvsearch import ALLOWED_TOOLS as TVSEARCH_ALLOWED_TOOLS

# name -> (exposed, reason). Flips applied at load time, on top of
# the reviewed file.
EXPOSED_OVERLAY: dict[str, tuple[bool, str]] = {
    "/services": (
        False,
        "Lists registered infrastructure services from "
        "core.launcher_utils, which does not exist in v1; v1 has no "
        "services to list, so it is not offered (the legacy handler "
        "is not wired).",
    ),
}

# v1.4 Gmail entries. These are NOT in the audited ANTE tree — they
# are new browser-UI tools, so they are defined here (in code, not in
# the reviewed file) and appended by load_catalog. Layer "gmail"
# keeps the audit counts (101 Python + 62 JS) intact while the served
# counts become 101 Python · 62 JS · 4 Gmail · 4 Colony · 6 n8n ·
# 1 web · 47 alpaca · 4 ante · 7 tvsearch · 236 total · 94 offered (v2.7).
GMAIL_ENTRIES: list[dict] = [
    {
        "name": "/gmail:search",
        "layer": "gmail",
        "description": "Search the connected Gmail inbox by query.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v1.4 gmail tools",
    },
    {
        "name": "/gmail:read",
        "layer": "gmail",
        "description": "Read one Gmail message by id.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v1.4 gmail tools",
    },
    {
        "name": "/gmail:draft",
        "layer": "gmail",
        "description": "Compose a Gmail draft (sends nothing).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v1.4 gmail tools",
    },
    {
        "name": "/gmail:send",
        "layer": "gmail",
        "description": "Send an email (one-time approval, full preview).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v1.4 gmail tools",
    },
]

# v2.2 colony entries. New UI tools, defined in code like the
# Gmail entries — the reviewed file is never edited. Layer
# "colony" keeps the audit counts (101 Python + 62 JS) intact while
# the served counts become 101 Python · 62 JS · 4 Gmail · 4 Colony ·
# 6 n8n · 1 web · 47 alpaca · 4 ante · 7 tvsearch · 236 total · 94 offered (v2.7).
COLONY_ENTRIES: list[dict] = [
    {
        "name": "/colony:spawn",
        "layer": "colony",
        "description": "Spawn a specialist agent from a brief (goal, tools, scope, done-criteria).",
        "policy_class": "workspace_write",
        "exposed": True,
        "aliases": [],
        "source": "v2.2 colony tools",
    },
    {
        "name": "/colony:trail",
        "layer": "colony",
        "description": "Pheromone ledger: leave, read, or refresh trail markers.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.2 colony tools",
    },
    {
        "name": "/colony:quantify",
        "layer": "colony",
        "description": "Break a goal into a measurable task tree; report progress % and the next subtask.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.3 self-teach skill",
    },
    {
        "name": "/colony:learn",
        "layer": "colony",
        "description": "Teach herself a missing capability as a recipe of existing tools (bounded: depth 2, 3 attempts).",
        "policy_class": "workspace_write",
        "exposed": True,
        "aliases": [],
        "source": "v2.3 self-teach skill",
    },
]

# v2.4 n8n entries. New UI tools, defined in code like the Gmail
# and colony entries — the reviewed file is never edited. Layer
# "n8n" keeps the audit counts (101 Python + 62 JS) intact while
# the served counts become 101 Python · 62 JS · 4 Gmail · 4 Colony ·
# 6 n8n · 1 web · 47 alpaca · 4 ante · 7 tvsearch · 236 total · 94 offered (v2.7).
N8N_ENTRIES: list[dict] = [
    {
        "name": "/n8n:trigger",
        "layer": "n8n",
        "description": "POST a JSON payload to a named n8n webhook (one-time approval).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
    {
        "name": "/n8n:list",
        "layer": "n8n",
        "description": "List n8n workflows (id, name, active).",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
    {
        "name": "/n8n:status",
        "layer": "n8n",
        "description": "Recent executions for one n8n workflow.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
    {
        "name": "/n8n:activate",
        "layer": "n8n",
        "description": "Publish (activate) an n8n workflow (one-time approval).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
    {
        "name": "/n8n:deactivate",
        "layer": "n8n",
        "description": "Pause (deactivate) an n8n workflow (one-time approval).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
    {
        "name": "/n8n:create",
        "layer": "n8n",
        "description": "Create an n8n workflow from a JSON definition (one-time approval).",
        "policy_class": "external_side_effect",
        "exposed": True,
        "aliases": [],
        "source": "v2.4 n8n tools",
    },
]

# v2.5 web entries. One new UI tool, defined in code like the
# Gmail/colony/n8n entries — the reviewed file is never edited.
# Layer "web" keeps the audit counts (101 Python + 62 JS) intact
# while the served counts become 101 Python · 62 JS · 4 Gmail ·
# 4 Colony · 6 n8n · 1 web · 47 alpaca · 4 ante · 7 tvsearch · 236 total · 94 offered (v2.7).
WEB_ENTRIES: list[dict] = [
    {
        "name": "/web:fetch",
        "layer": "web",
        "description": "Fetch one public web page (GET only, SSRF-guarded, text only) and return readable text.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.5 web fetch",
    },
]

# v2.6 Alpaca MCP entries — one per allowlisted read tool, named
# /alpaca:<mcp tool> (the registry name is alpaca.<mcp tool>). All
# read_only, all exposed: the slash form takes optional JSON
# arguments, e.g. /alpaca:get_asset_by_symbol {"symbol": "LTCUSD"}.
# The bridge enforces the allowlist by tool name; mutating tools
# have NO entry here (and no registry entry) on purpose.
ALPACA_ENTRIES: list[dict] = [
    {
        "name": f"/alpaca:{tool}",
        "layer": "alpaca",
        "description": f"Alpaca paper account / market data read: {tool} (phase 1, read-only paper).",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.6 alpaca mcp (read-only paper)",
    }
    for tool in sorted(ALLOWED_TOOLS)
]

# v2.6 ANTE engine entries. ante.status / ante.indicators /
# ante.cycles are read-only; ante.propose is workspace_write
# (approval card, proposal file only, never the engine).
ANTE_ENTRIES: list[dict] = [
    {
        "name": "/ante:status",
        "layer": "ante",
        "description": "Paper engine status: equity/cash, positions, open orders, engine state, last cycle.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.6 ante engine tools",
    },
    {
        "name": "/ante:indicators",
        "layer": "ante",
        "description": "Per-symbol engine indicators: price, RSI, MACD, conf, action, position.",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.6 ante engine tools",
    },
    {
        "name": "/ante:cycles",
        "layer": "ante",
        "description": "Recent paper-engine decision cycles (last N).",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.6 ante engine tools",
    },
    {
        "name": "/ante:propose",
        "layer": "ante",
        "description": "Propose an engine change — validated against the ANTE invariants, written as a proposal file on approval, never applied to the engine.",
        "policy_class": "workspace_write",
        "exposed": True,
        "aliases": [],
        "source": "v2.6 ante engine tools",
    },
]

# v2.7 TradingView indicator-search entries — one per allowlisted
# tool, named /tvsearch:<mcp tool> (the registry name is
# tvsearch.<mcp tool>). All read_only, all exposed: the slash form
# takes optional JSON arguments, e.g.
# /tvsearch:search_scripts {"query": "trend following"}.
# The bridge enforces the allowlist by tool name; anything not
# allowlisted has NO entry here (and no registry entry) on purpose.
TVSEARCH_ENTRIES: list[dict] = [
    {
        "name": f"/tvsearch:{tool}",
        "layer": "tvsearch",
        "description": f"TradingView indicator search: {tool} (strategy research, read-only).",
        "policy_class": "read_only",
        "exposed": True,
        "aliases": [],
        "source": "v2.7 tvsearch mcp (read-only research)",
    }
    for tool in sorted(TVSEARCH_ALLOWED_TOOLS)
]

# Catalog entry name -> the v1 handler that serves it. The loop's
# slash dispatcher uses this table; the test suite asserts that
# every exposed entry has an entry here.
# Handler ids:
#   workspace.list / workspace.read / workspace.search / workspace.write
#       — the four workspace registry tools
#   runtime.status — the registry status tool
#   gmail.search / gmail.read / gmail.draft / gmail.send
#       — the four Gmail registry tools (v1.4; send is approval-gated)
#   catalog.lookup — GET /api/catalog (the /help listing)
#   workspace.status — v1 workspace health snapshot (inline handler)
#   system.info — OS / Python / resource info, env values never shown
#   task.logs — the v1 task-event log (the /logs surface)
#   ollama.health — Ollama /api/tags health (lm:health re-pointed)
#   server.health — this server's /health
EXPOSED_HANDLER_MAP: dict[str, str] = {
    # Python layer
    "/commands": "catalog.lookup",
    "/dir": "workspace.list",
    "/edit:read": "workspace.read",
    "/edit:write": "workspace.write",
    "/file:list": "workspace.list",
    "/file:read": "workspace.read",
    "/file:search": "workspace.search",
    "/help": "catalog.lookup",
    "/logs": "task.logs",
    "/search:text": "workspace.search",
    "/status": "runtime.status",
    "/system": "system.info",
    "/workspace:status": "workspace.status",
    # JS layer (bare names — the dispatcher also accepts them with a
    # leading slash, e.g. "/file:list")
    "file:list": "workspace.list",
    "file:read": "workspace.read",
    "file:write": "workspace.write",
    "help": "catalog.lookup",
    "lm:health": "ollama.health",
    "server:health": "server.health",
    "status": "runtime.status",
    "workspace:status": "workspace.status",
    # Gmail layer (v1.4) — slash forms, e.g. "/gmail:search carlo".
    "/gmail:search": "gmail.search",
    "/gmail:read": "gmail.read",
    "/gmail:draft": "gmail.draft",
    "/gmail:send": "gmail.send",
    # Colony layer (v2.2) — slash forms, e.g. "/colony:trail read".
    # Self-teach (v2.3) — "/colony:quantify progress <slug>",
    # "/colony:learn start <gap> | <goal>".
    "/colony:spawn": "colony.spawn",
    "/colony:trail": "colony.trail",
    "/colony:quantify": "colony.quantify",
    "/colony:learn": "colony.learn",
    "colony:spawn": "colony.spawn",
    "colony:trail": "colony.trail",
    "colony:quantify": "colony.quantify",
    "colony:learn": "colony.learn",
    # n8n layer (v2.4) — slash forms, e.g. "/n8n:trigger arden-test".
    "/n8n:trigger": "n8n.trigger",
    "/n8n:list": "n8n.list",
    "/n8n:status": "n8n.status",
    "/n8n:activate": "n8n.activate",
    "/n8n:deactivate": "n8n.deactivate",
    "/n8n:create": "n8n.create",
    "n8n:trigger": "n8n.trigger",
    "n8n:list": "n8n.list",
    "n8n:status": "n8n.status",
    "n8n:activate": "n8n.activate",
    "n8n:deactivate": "n8n.deactivate",
    "n8n:create": "n8n.create",
    # web layer (v2.5) — slash form, e.g. "/web:fetch https://example.com".
    "/web:fetch": "web.fetch",
    "web:fetch": "web.fetch",
    # Alpaca layer (v2.6) — slash forms, e.g.
    # "/alpaca:get_account_info" or
    # '/alpaca:get_asset_by_symbol {"symbol": "LTCUSD"}'.
    **{
        f"/alpaca:{tool}": f"alpaca.{tool}"
        for tool in sorted(ALLOWED_TOOLS)
    },
    **{
        f"alpaca:{tool}": f"alpaca.{tool}"
        for tool in sorted(ALLOWED_TOOLS)
    },
    # ANTE layer (v2.6) — slash forms, e.g. "/ante:status",
    # "/ante:indicators LTC/USD", "/ante:cycles 5",
    # '/ante:propose {"kind": "take_profit", "symbol": "LTC/USD", "value": 56.95}'.
    "/ante:status": "ante.status",
    "ante:status": "ante.status",
    "/ante:indicators": "ante.indicators",
    "ante:indicators": "ante.indicators",
    "/ante:cycles": "ante.cycles",
    "ante:cycles": "ante.cycles",
    "/ante:propose": "ante.propose",
    "ante:propose": "ante.propose",
    # TradingView layer (v2.7) — slash forms, e.g.
    # "/tvsearch:search_scripts" or
    # '/tvsearch:search_scripts {"query": "trend following"}'.
    **{
        f"/tvsearch:{tool}": f"tvsearch.{tool}"
        for tool in sorted(TVSEARCH_ALLOWED_TOOLS)
    },
    **{
        f"tvsearch:{tool}": f"tvsearch.{tool}"
        for tool in sorted(TVSEARCH_ALLOWED_TOOLS)
    },
}

# Aliases from the reviewed catalog that the dispatcher also accepts.
ALIAS_MAP: dict[str, str] = {
    "/?": "/help",
    "/h": "/help",
    "/s": "/status",
    "/ws:status": "/workspace:status",
    "lmstudio:health": "lm:health",
}


def load_catalog(path: str | Path) -> dict:
    """Load the reviewed catalog file, apply the overlay, return
    ``{"entries": [...], "counts": {...}, "flips": [...]}``."""
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    entries = [dict(e) for e in raw["entries"]]
    # v1.4 Gmail tools: new UI tools, defined in code above — the
    # reviewed file is never edited (see the module docstring).
    entries.extend(dict(e) for e in GMAIL_ENTRIES)
    # v2.2 colony tools: same pattern.
    entries.extend(dict(e) for e in COLONY_ENTRIES)
    # v2.4 n8n tools: same pattern.
    entries.extend(dict(e) for e in N8N_ENTRIES)
    # v2.5 web fetch: same pattern.
    entries.extend(dict(e) for e in WEB_ENTRIES)
    # v2.6 alpaca read tools + ante engine tools: same pattern.
    entries.extend(dict(e) for e in ALPACA_ENTRIES)
    entries.extend(dict(e) for e in ANTE_ENTRIES)
    # v2.7 TradingView indicator-search tools: same pattern.
    entries.extend(dict(e) for e in TVSEARCH_ENTRIES)
    flips = []
    for entry in entries:
        name = entry["name"]
        if name in EXPOSED_OVERLAY:
            exposed, reason = EXPOSED_OVERLAY[name]
            if entry.get("exposed") != exposed:
                flips.append(
                    {
                        "name": name,
                        "from": entry.get("exposed"),
                        "to": exposed,
                        "reason": reason,
                    }
                )
            entry["exposed"] = exposed
    # The served shape (§3.1) — exactly these seven fields, sorted by
    # layer then name. review_note stays in the file, not the API.
    served = [
        {
            "name": e["name"],
            "layer": e.get("layer", ""),
            "description": e.get("description", ""),
            "policy_class": e.get("policy_class", "read_only"),
            "exposed": bool(e.get("exposed")),
            "aliases": list(e.get("aliases", [])),
            "source": e.get("source", "catalog_review.json"),
        }
        for e in entries
    ]
    served.sort(key=lambda e: (e["layer"], e["name"]))
    counts = catalog_counts(served)
    return {"entries": served, "counts": counts, "flips": flips}


def catalog_counts(entries: list[dict]) -> dict:
    counts = {
        "python": sum(1 for e in entries if e.get("layer") == "python"),
        "js": sum(1 for e in entries if e.get("layer") == "js"),
        "gmail": sum(1 for e in entries if e.get("layer") == "gmail"),
        "colony": sum(1 for e in entries if e.get("layer") == "colony"),
        "n8n": sum(1 for e in entries if e.get("layer") == "n8n"),
        "web": sum(1 for e in entries if e.get("layer") == "web"),
        "alpaca": sum(1 for e in entries if e.get("layer") == "alpaca"),
        "ante": sum(1 for e in entries if e.get("layer") == "ante"),
        "tvsearch": sum(1 for e in entries if e.get("layer") == "tvsearch"),
        "exposed": sum(1 for e in entries if e.get("exposed")),
    }
    counts["total"] = (
        counts["python"] + counts["js"] + counts["gmail"]
        + counts["colony"] + counts["n8n"] + counts["web"]
        + counts["alpaca"] + counts["ante"] + counts["tvsearch"]
    )
    return counts


def resolve_command_name(name: str) -> str | None:
    """Normalize a typed command to its canonical catalog name, or
    None when it is not an offered command. Accepts a leading slash
    on JS (bare) names and the catalog's aliases."""
    if name in EXPOSED_HANDLER_MAP:
        return name
    if name in ALIAS_MAP:
        return ALIAS_MAP[name]
    stripped = name.lstrip("/")
    if stripped in EXPOSED_HANDLER_MAP:
        return stripped
    if stripped in ALIAS_MAP:
        return ALIAS_MAP[stripped]
    return None


def handler_for(name: str) -> str | None:
    canonical = resolve_command_name(name)
    if canonical is None:
        return None
    return EXPOSED_HANDLER_MAP.get(canonical)
