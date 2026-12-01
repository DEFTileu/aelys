"""Typed tool registry with policy interception and redacted failures."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from .errors import RunCancelled, ToolValidationError, redact_error
from .models import PermissionContext, ToolCall
from .policy import PolicyEngine

Validator = Callable[[Mapping[str, Any]], Mapping[str, Any]]
Handler = Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


_call_id: ContextVar[str] = ContextVar("tool_call_id")


def write_identity(owner_id: str, turn_id: str, kind: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"aelys:{owner_id}:{turn_id}:{kind}:{_call_id.get()}"))


@dataclass
class ToolDescriptor:
    name: str
    description: str
    required_scope: str
    validator: Validator
    handler: Handler
    external_effect: bool = False
    input_schema: Mapping[str, Any] = field(default_factory=dict)


class ToolRegistry:
    def __init__(self, policy: PolicyEngine):
        self._policy = policy
        self._tools: dict[str, ToolDescriptor] = {}

    def register(self, descriptor: ToolDescriptor) -> None:
        if descriptor.name in self._tools:
            raise ValueError(f"duplicate tool: {descriptor.name}")
        self._tools[descriptor.name] = descriptor

    def schemas(self, scopes: frozenset[str] | None = None) -> tuple[dict[str, Any], ...]:
        return tuple({"name": t.name, "description": t.description, "input_schema": dict(t.input_schema)} for t in self._tools.values()
                     if scopes is None or t.required_scope in scopes)

    def descriptor(self, name: str) -> ToolDescriptor:
        descriptor = self._tools.get(name)
        if descriptor is None:
            raise ToolValidationError("unknown tool")
        return descriptor

    def validate(self, call: ToolCall) -> Mapping[str, Any]:
        descriptor = self.descriptor(call.name)
        try:
            return descriptor.validator(call.arguments)
        except Exception as exc:  # noqa: BLE001 - registered tool implementations cross a redaction boundary
            raise ToolValidationError(redact_error(exc)) from None

    def authorize(self, call: ToolCall, context: PermissionContext) -> None:
        self._policy.authorize(self.descriptor(call.name), call, context)

    async def invoke(self, call: ToolCall, context: PermissionContext) -> Mapping[str, Any]:
        descriptor = self.descriptor(call.name)
        self.authorize(call, context)
        args = self.validate(call)
        token = _call_id.set(call.call_id)
        try:
            return await descriptor.handler(args)
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - registered tool implementations cross a redaction boundary
            raise RuntimeError(f"tool failed: {redact_error(exc)}") from None
        finally:
            _call_id.reset(token)
