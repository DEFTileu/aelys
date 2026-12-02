"""Provider neutral types used by the Aelys AI harness.

The module deliberately contains no FastAPI, database, or provider SDK types.  It
is the small contract shared by transports, routing, tools, and run orchestration.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID, uuid4


class ProviderKind(str, Enum):
    CLAUDE = "claude"
    OPENROUTER = "openrouter"


class PrivacyClass(str, Enum):
    PUBLIC = "public"
    PERSONAL = "personal"
    SENSITIVE = "sensitive"
    LOCAL_ONLY = "local_only"


class TaskKind(str, Enum):
    UNKNOWN = "unknown"
    CLASSIFICATION = "classification"
    SUMMARY = "summary"
    TOOL_ACTION = "tool_action"
    REASONING = "reasoning"
    LOCAL_SESSION = "local_session"


class Capability(str, Enum):
    TOOL_CALLING = "tool_calling"
    JSON_SCHEMA = "json_schema"
    STREAMING = "streaming"
    LONG_CONTEXT = "long_context"
    REASONING = "reasoning"
    IMAGES = "images"
    DOCUMENTS = "documents"


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class MediaContent:
    """Ephemeral inline attachment; never include bytes in diagnostic reprs."""

    mime_type: str
    data: bytes = field(repr=False)
    filename: str = "attachment"

    def __post_init__(self) -> None:
        if self.mime_type not in {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"}:
            raise ValueError("Unsupported media MIME type")
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("Media data must be nonempty bytes")


class ContextTrust(str, Enum):
    INSTRUCTION = "instruction"
    DIALOGUE = "dialogue"
    EVIDENCE = "evidence"


class ContextSource(str, Enum):
    CURRENT = "current"
    HISTORY = "history"
    KNOWLEDGE = "knowledge"
    MEMORY = "memory"
    TOOL = "tool"


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str
    untrusted: bool = False
    media: tuple[MediaContent, ...] = field(default=(), repr=False)
    memory_refs: tuple[tuple[str, int], ...] = field(default=(), repr=False)
    # Assistant turns carry the calls they made; role "tool" messages answer one call by id.
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    source: ContextSource | None = None
    source_id: str | None = field(default=None, repr=False)

    # Server provenance used only when deciding whether to expose a reply to future chat searches.
    recall_safe: bool = field(default=False, repr=False, compare=False)
    source_scopes: frozenset[str] = field(default=frozenset(), repr=False, compare=False)

    @property
    def trust(self) -> ContextTrust:
        if self.untrusted or self.role == "tool":
            return ContextTrust.EVIDENCE
        return ContextTrust.INSTRUCTION if self.role == "system" else ContextTrust.DIALOGUE

    def __post_init__(self) -> None:
        if self.source is ContextSource.HISTORY and (self.role not in {"user", "assistant"} or self.tool_calls or self.tool_call_id):
            raise ValueError("Only persisted dialogue can be evicted as history")
        if self.source in (ContextSource.KNOWLEDGE, ContextSource.MEMORY, ContextSource.TOOL) and not self.untrusted:
            raise ValueError("Evidence must be marked untrusted")
        if not isinstance(self.media, tuple) or any(not isinstance(value, MediaContent) for value in self.media):
            raise ValueError("Media must be a tuple of MediaContent attachments")
        if self.media and self.role != "user":
            raise ValueError("Media is accepted only in user messages")


@dataclass(frozen=True)
class ProviderRequest:
    model: str
    messages: tuple[ChatMessage, ...]
    max_tokens: int = 1024
    temperature: Decimal = Decimal(0)
    tools: tuple[Mapping[str, Any], ...] = ()
    stream: bool = False
    effort: str | None = None
    web_search: bool = False
    output_limit: int | None = None
    include_stream_usage: bool = False


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    extra_cost: Decimal = Decimal(0)
    reported_cost: Decimal | None = None
    confirmed: bool = True


@dataclass(frozen=True)
class SourceDetail:
    url: str
    title: str = ""


@dataclass(frozen=True)
class ProviderResponse:
    text: str
    usage: Usage = Usage(confirmed=False)
    provider_request_id: str | None = None
    tool_calls: tuple[Mapping[str, Any], ...] = ()
    sources: tuple[str, ...] = ()
    search_used: bool = False
    source_details: tuple[SourceDetail, ...] = ()


@dataclass(frozen=True)
class ModelSpec:
    provider: ProviderKind
    model: str
    capabilities: frozenset[Capability]
    context_tokens: int
    input_cost_per_1k: Decimal
    output_cost_per_1k: Decimal
    enabled: bool = True
    privacy_classes: frozenset[PrivacyClass] = frozenset(
        {PrivacyClass.PUBLIC, PrivacyClass.PERSONAL}
    )


@dataclass(frozen=True)
class RoutingRequest:
    task_kind: TaskKind
    required_capabilities: frozenset[Capability] = frozenset()
    context_tokens: int = 0
    privacy: PrivacyClass = PrivacyClass.PERSONAL
    request_budget: Decimal = Decimal("1.00")
    manual_provider: ProviderKind | None = None
    manual_model: str | None = None
    favorite_model: str | None = None
    effort: str | None = None  # low|medium|high; validated at the API boundary


@dataclass(frozen=True)
class RoutingDecision:
    provider: ProviderKind
    model: str
    reason_codes: tuple[str, ...]
    estimated_cost: Decimal


@dataclass(frozen=True)
class UsageRecord:
    run_id: UUID
    provider: ProviderKind
    model: str
    usage: Usage
    estimated_cost: Decimal
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: Mapping[str, Any]
    call_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass(frozen=True)
class PermissionContext:
    actor: str
    scopes: frozenset[str] = frozenset()
    project_ids: frozenset[str] = frozenset()
    allow_external_effects: bool = False
    expires_at: datetime | None = None
    policy_id: str | None = None
    external_scopes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RunEvent:
    run_id: UUID
    event_type: str
    payload: Mapping[str, Any]
    sequence: int
    event_id: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
