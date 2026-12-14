"""Tool registry — the single gateway every tool call passes through.

Follows SPEC.md §1.4 (planner ``registry.py``). A handler is never
invoked until its exact tool call has passed the policy gate, its
arguments have validated against its schema, and (for mutating tools)
a fingerprint-scoped one-time approval has been consumed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .policy import CapabilityPolicy, PolicyDenied, RiskLevel


@dataclass
class ToolCall:
    tool_name: str
    arguments: dict = field(default_factory=dict)
    idempotency_key: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Set by the approve endpoint from the stored approval row: the
    # write handler refuses to execute if the file's current content
    # no longer matches the content the diff preview was computed
    # from (§3.2). Never part of the fingerprint.
    expected_base_hash: str | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "ToolCall":
        if not isinstance(data, dict):
            raise ValueError("tool call must be an object")
        name = data.get("tool") or data.get("tool_name")
        if not name or not isinstance(name, str):
            raise ValueError("tool call requires a tool name")
        args = data.get("arguments", data.get("params", {}))
        if not isinstance(args, dict):
            raise ValueError("tool call arguments must be an object")
        return cls(tool_name=name, arguments=args)


@dataclass
class ToolResult:
    ok: bool
    tool_name: str
    data: dict | None = None
    message: str = ""
    error_code: str | None = None

    def to_dict(self) -> dict:
        out = {
            "ok": self.ok,
            "tool_name": self.tool_name,
            "data": self.data,
            "message": self.message,
            "error_code": self.error_code,
        }
        return out


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict
    risk_level: RiskLevel
    handler: Callable[[str, ToolCall], dict]
    planner_visible: bool = True

    def to_catalog_entry(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
            "risk_level": self.risk_level.value,
        }


def _validate_object(arguments: dict, schema: dict) -> str | None:
    """Dependency-free object validator (planner behaviour, §1.4).

    Returns an error string, or None when the arguments are valid.
    """
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "schema must be type object"
    props = schema.get("properties", {})
    for req in schema.get("required", []):
        if req not in arguments:
            return f"missing required field: {req}"
    if schema.get("additionalProperties") is False:
        for key in arguments:
            if key not in props:
                return f"unknown field: {key}"
    type_checks = {
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
    }
    for key, value in arguments.items():
        prop = props.get(key)
        if not prop:
            continue
        expected = prop.get("type")
        if expected and expected in type_checks and not type_checks[expected](value):
            return f"field {key} must be {expected}"
    return None


class ToolRegistry:
    def __init__(self, policy: CapabilityPolicy):
        self.policy = policy
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, definition: ToolDefinition) -> None:
        # Deny-by-default at registration: unknown tool, no registration.
        self.policy.policy_for(definition.name)
        if definition.name in self._tools:
            raise ValueError(f"duplicate tool name: {definition.name}")
        self._tools[definition.name] = definition

    def catalog(self, planner_visible_only: bool = True, read_only_only: bool = False):
        out = []
        for name in sorted(self._tools):
            d = self._tools[name]
            if planner_visible_only and not d.planner_visible:
                continue
            if read_only_only and d.risk_level != RiskLevel.READ_ONLY:
                continue
            out.append(d.to_catalog_entry())
        return out

    def get(self, tool_name: str) -> ToolDefinition | None:
        return self._tools.get(tool_name)

    def execute(self, task_id: str, call: ToolCall) -> ToolResult:
        definition = self._tools.get(call.tool_name)
        if definition is None:
            return ToolResult(
                ok=False,
                tool_name=call.tool_name,
                error_code="tool_not_registered",
                message=f"tool not registered: {call.tool_name}",
            )
        try:
            self.policy.require_authorized(task_id, call)
        except PolicyDenied as exc:
            return ToolResult(
                ok=False,
                tool_name=call.tool_name,
                error_code="policy_denied",
                message=str(exc),
                data={
                    "approval_fingerprint": self.policy.action_fingerprint(call),
                },
            )
        error = _validate_object(call.arguments, definition.input_schema)
        if error:
            return ToolResult(
                ok=False,
                tool_name=call.tool_name,
                error_code="invalid_arguments",
                message=error,
            )
        try:
            data = definition.handler(task_id, call)
        except Exception as exc:  # handler errors never escape into the loop
            return ToolResult(
                ok=False,
                tool_name=call.tool_name,
                error_code="tool_error",
                message=f"tool error: {type(exc).__name__}: {exc}",
            )
        if isinstance(data, ToolResult):
            return data
        return ToolResult(ok=True, tool_name=call.tool_name, data=data or {})
