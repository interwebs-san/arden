"""n8n connection (v2.4) — Arden talks to the automation substrate.

n8n is a workflow automation server that runs on the same machine
and listens on a port (default 5678). Arden connects to it over
plain HTTP from her own server — she does not live inside n8n, she
talks to it. Two channels:

1. Trigger (webhooks, free, no paywall) — a workflow with a Webhook
   node gets a URL (production ``/webhook/<path>``, test
   ``/webhook-test/<path>``). Arden POSTs JSON to it and the
   workflow runs. With a "Respond to Webhook" node the call is
   synchronous — she gets the result back in the same request.
2. Manage (REST API, free on self-hosted) — base ``/api/v1``,
   header ``X-N8N-API-KEY``. List workflows, get executions,
   activate/deactivate, create a workflow from JSON.

Stdlib urllib only, same pattern as the Gmail client.

The API key lives OUTSIDE the workspace and outside the repo:
the ``ARDEN_N8N_API_KEY`` env var wins, else a JSON file
``~/.arden_runtime/n8n_api_key.json`` (``{"api_key": "..."}``,
env ``ARDEN_N8N_API_KEY_FILE`` overrides the path), created in
n8n Settings → n8n API. No key → the manage tools report
not-configured and the trigger tool still works (webhooks do not
need the API key).

Webhook URLs are secrets too: names map to URLs in
``~/.arden_runtime/n8n_hooks.json`` (``{name: url}``, env
``ARDEN_N8N_HOOKS_FILE`` overrides), so a raw URL never appears
in chat, in the briefing, or in a plan file. A hook URL must be
localhost (127.0.0.1 / localhost / ::1) — anything else is
refused, because a hook pointing outside the machine would
exfiltrate the payload. URLs and the API key are never logged,
never returned in any result, and never sent anywhere except the
request they belong to.

Localhost-only by design. Nothing here exposes n8n to the
internet: no public domain, no open port, no tunnel.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "http://localhost:5678"
DEFAULT_API_KEY_PATH = Path.home() / ".arden_runtime" / "n8n_api_key.json"
DEFAULT_HOOKS_PATH = Path.home() / ".arden_runtime" / "n8n_hooks.json"
API_KEY_FILE_NAME = "n8n_api_key.json"
HOOKS_FILE_NAME = "n8n_hooks.json"

MAX_RESPONSE_CHARS = 4000
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class N8nNotConfiguredError(Exception):
    """No API key is available. The manage tools report this; the
    trigger tool still works (webhooks need no key)."""


class N8nApiError(Exception):
    """An n8n API call failed (status + the API's message)."""


def default_api_key_path() -> Path:
    return DEFAULT_API_KEY_PATH


def api_key_path_from_env() -> Path:
    raw = os.environ.get("ARDEN_N8N_API_KEY_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_API_KEY_PATH


def default_hooks_path() -> Path:
    return DEFAULT_HOOKS_PATH


def hooks_path_from_env() -> Path:
    raw = os.environ.get("ARDEN_N8N_HOOKS_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return DEFAULT_HOOKS_PATH


def load_api_key(path: str | Path | None = None) -> str | None:
    """The API key: ARDEN_N8N_API_KEY env var wins, else the JSON
    key file. Returns None when there is no usable key. The value
    is never logged."""
    env_key = os.environ.get("ARDEN_N8N_API_KEY", "").strip()
    if env_key:
        return env_key
    if path is None:
        path = api_key_path_from_env()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("api_key")
    return value.strip() if isinstance(value, str) and value.strip() else None


def save_api_key(path: str | Path, api_key: str) -> None:
    """Write the key file with owner-only permissions (0600)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"api_key": api_key}, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def load_hooks(path: str | Path | None = None) -> dict:
    """The named webhook map ``{name: url}``. Missing or invalid
    file → an empty map (no hooks), never a crash."""
    if path is None:
        path = hooks_path_from_env()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(name): str(url)
        for name, url in data.items()
        if isinstance(name, str) and isinstance(url, str) and name and url
    }


def _is_localhost_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return host in _LOCAL_HOSTS


class N8nClient:
    """Minimal n8n client over stdlib urllib.

    ``transport`` is injectable for tests: a callable
    ``(method, url, headers, body_bytes) -> (status, parsed_json)``.
    The default transport does the real HTTP call.
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str | None = None,
        api_key_path: str | Path | None = None,
        hooks_path: str | Path | None = None,
        transport=None,
    ):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self._api_key = api_key if api_key is not None else load_api_key(api_key_path)
        self._hooks_path = hooks_path
        self._transport = transport or self._urllib_transport

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    @property
    def hooks(self) -> dict:
        """The named webhook map (names only are ever surfaced)."""
        return load_hooks(self._hooks_path)

    def status(self) -> dict:
        """For /health: configured or not, base URL, hook names.
        Never includes the key or any URL."""
        return {
            "configured": self.configured,
            "base_url": self.base_url,
            "hooks": sorted(self.hooks),
            "detail": (
                "connected"
                if self.configured
                else "n8n API key is not connected — create one in "
                "n8n Settings → n8n API (webhook triggers still work "
                "without it)"
            ),
        }

    def _require_key(self) -> str:
        if not self._api_key:
            raise N8nNotConfiguredError(
                "n8n is not connected. Create an API key in n8n "
                "Settings → n8n API and set ARDEN_N8N_API_KEY, or "
                "put it in ~/.arden_runtime/n8n_api_key.json — "
                "webhook triggers still work without it."
            )
        return self._api_key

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

    @staticmethod
    def _api_error_message(parsed) -> str:
        if isinstance(parsed, dict):
            message = parsed.get("message")
            if isinstance(message, str) and message:
                return message
            error = parsed.get("error")
            if isinstance(error, dict):
                return str(error.get("message") or error)
            if error:
                return str(error)
        if isinstance(parsed, str) and parsed:
            return parsed
        return "unknown error"

    def _api(self, method: str, path: str, body: dict | None = None) -> dict:
        key = self._require_key()
        url = f"{self.base_url}/api/v1{path}"
        headers = {
            "X-N8N-API-KEY": key,
            "Accept": "application/json",
        }
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, parsed = self._transport(method, url, headers, payload)
        if status >= 400:
            raise N8nApiError(
                f"n8n API {method} {path} failed (HTTP {status}): "
                f"{self._api_error_message(parsed)}"
            )
        return parsed if isinstance(parsed, dict) else {}

    # ---- manage (REST API, needs the key) ------------------------------

    def list_workflows(self) -> dict:
        """Workflows: id, name, active. Read-only."""
        listed = self._api("GET", "/workflows")
        workflows = []
        for item in listed.get("data", []) or []:
            workflows.append(
                {
                    "id": str(item.get("id", "")),
                    "name": item.get("name", ""),
                    "active": bool(item.get("active")),
                }
            )
        return {"count": len(workflows), "workflows": workflows}

    def executions(self, workflow_id: str, limit: int = 10) -> dict:
        """Recent executions for one workflow (newest first)."""
        workflow_id = (workflow_id or "").strip()
        if not workflow_id:
            raise ValueError("n8n.status needs a workflow id")
        limit = max(1, min(50, int(limit or 10)))
        params = urllib.parse.urlencode(
            {"workflowId": workflow_id, "limit": limit}
        )
        listed = self._api("GET", f"/executions?{params}")
        runs = []
        for item in listed.get("data", []) or []:
            runs.append(
                {
                    "id": str(item.get("id", "")),
                    "status": item.get("status", ""),
                    "mode": item.get("mode", ""),
                    "startedAt": item.get("startedAt", ""),
                    "finished": item.get("finished"),
                }
            )
        return {"workflow_id": workflow_id, "count": len(runs), "executions": runs}

    def set_active(self, workflow_id: str, active: bool) -> dict:
        """Publish (activate) or pause (deactivate) a workflow.
        Approval-gated at the registry — this method never approves
        anything itself.

        Verified against live n8n 2.49.5 (2026-11-25): there is NO
        PATCH on /workflows/{id} (405 — only GET, PUT, DELETE) and
        PUT treats `active` as read-only. Activation is
        POST /workflows/{id}/activate (or /deactivate). The API key
        needs the workflow:activate / workflow:deactivate scopes or
        the call is 403 Forbidden."""
        workflow_id = (workflow_id or "").strip()
        if not workflow_id:
            raise ValueError("n8n.activate/deactivate needs a workflow id")
        action = "activate" if active else "deactivate"
        updated = self._api(
            "POST",
            f"/workflows/{urllib.parse.quote(workflow_id)}/{action}",
            body={},
        )
        return {
            "id": str(updated.get("id", workflow_id)),
            "name": updated.get("name", ""),
            "active": bool(updated.get("active", active)),
        }

    def create_workflow(self, definition: dict) -> dict:
        """Create a workflow from a JSON definition. Approval-gated
        at the registry; the definition is shown on the approval
        card first. The definition must name the workflow and carry
        a nodes list — anything else is refused before it is sent."""
        if not isinstance(definition, dict):
            raise ValueError("n8n.create needs a workflow definition object")
        name = (definition.get("name") or "").strip()
        nodes = definition.get("nodes")
        if not name:
            raise ValueError("n8n.create needs a workflow 'name'")
        if not isinstance(nodes, list) or not nodes:
            raise ValueError("n8n.create needs a non-empty 'nodes' list")
        created = self._api("POST", "/workflows", body=definition)
        return {
            "id": str(created.get("id", "")),
            "name": created.get("name", name),
            "active": bool(created.get("active", False)),
        }

    # ---- trigger (webhooks, no key needed) ------------------------------

    def trigger(self, hook: str, payload: dict | None = None) -> dict:
        """POST a JSON payload to a named webhook. The name is
        resolved from the hooks file; an unknown name is refused.
        The URL must be localhost — anything else is refused. The
        result carries the hook name, the HTTP status, and the
        workflow's response (truncated) — never the URL."""
        hook = (hook or "").strip()
        if not hook:
            raise ValueError("n8n.trigger needs a hook name")
        hooks = self.hooks
        url = hooks.get(hook)
        if not url:
            raise ValueError(
                f"unknown n8n hook {hook!r} — add it to "
                "~/.arden_runtime/n8n_hooks.json (the URL itself is "
                "never typed in chat)"
            )
        if not _is_localhost_url(url):
            raise ValueError(
                f"n8n hook {hook!r} does not point at localhost — "
                "refused (webhooks stay on this machine)"
            )
        body = json.dumps(payload if isinstance(payload, dict) else {}).encode(
            "utf-8"
        )
        status, parsed = self._transport(
            "POST",
            url,
            {"Content-Type": "application/json", "Accept": "application/json"},
            body,
        )
        if status >= 400:
            raise N8nApiError(
                f"n8n webhook {hook!r} failed (HTTP {status}): "
                f"{self._api_error_message(parsed)}"
            )
        if isinstance(parsed, dict):
            response = parsed
        elif isinstance(parsed, str):
            response = {"text": parsed[:MAX_RESPONSE_CHARS]}
        else:
            response = {"text": str(parsed)[:MAX_RESPONSE_CHARS]}
        return {"hook": hook, "status": status, "response": response}


class N8nTools:
    """The tool-facing wrapper: the registry handlers call these.
    ``client`` is injectable so tests can stub n8n without a server
    or a key. Every method raises N8nNotConfiguredError when the
    manage tools have no key, which the registry reports as a clean
    tool_error with the setup instructions."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        api_key_path: str | Path | None = None,
        hooks_path: str | Path | None = None,
        client: N8nClient | None = None,
    ):
        self.client = client or N8nClient(
            base_url=base_url or DEFAULT_BASE_URL,
            api_key=api_key,
            api_key_path=api_key_path,
            hooks_path=hooks_path,
        )

    def status(self) -> dict:
        return self.client.status()

    def trigger(self, hook: str, payload: dict | None = None) -> dict:
        return self.client.trigger(hook, payload)

    def list_workflows(self) -> dict:
        return self.client.list_workflows()

    def executions(self, workflow_id: str, limit: int = 10) -> dict:
        return self.client.executions(workflow_id, limit=limit)

    def activate(self, workflow_id: str) -> dict:
        return self.client.set_active(workflow_id, True)

    def deactivate(self, workflow_id: str) -> dict:
        return self.client.set_active(workflow_id, False)

    def create_workflow(self, definition: dict) -> dict:
        return self.client.create_workflow(definition)
