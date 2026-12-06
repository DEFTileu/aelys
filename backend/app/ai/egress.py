"""Deterministic, local inspection of content before disclosure to an LLM.

A match rejects the entire request. This is deliberately conservative; it is
not a semantic classifier and cannot recognize every kind of private prose.
Never include matched values, field names or excerpts in errors or telemetry.
Only the closed category and source enums below may describe a match.
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import Any

from .errors import AIError
from .models import ProviderRequest

SENSITIVE_CATEGORIES = frozenset({
    "api_key", "token", "private_key", "bearer_token", "jwt", "credential", "url_credentials",
    "email", "phone", "id_document", "iban", "payment_card", "redacted_marker", "known_secret",
})
SENSITIVE_SOURCES = frozenset({
    "incoming_message", "chat_history", "quoted_message", "instructions", "owner_name", "active_status",
    "prompt", "conversation_history", "tool_output", "tool_arguments", "tool_schema", "system_context",
})


class SensitiveDataBlocked(AIError):
    code = "SENSITIVE_DATA_BLOCKED"

    def __init__(self, *, categories: Iterable[str] = (), sources: Iterable[str] = ()) -> None:
        super().__init__("Запрос не отправлен в LLM: обнаружены чувствительные данные. Удалите их и начните новый чат, если они остались в истории.")
        self.categories = tuple(sorted(set(categories) & SENSITIVE_CATEGORIES))
        self.sources = tuple(sorted(set(sources) & SENSITIVE_SOURCES))


_PATTERNS: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (category, re.compile(pattern, re.IGNORECASE), needles)
    for category, pattern, needles in (
        ("api_key", r"\bsk-[\w-]{8,}", ("sk-",)),
        ("token", r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16}|xox[baprs]-[\w-]{10,})", ()),
        ("token", r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b", (":",)),
        ("private_key", r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", ("private key-----",)),
        ("bearer_token", r"\bbearer\s+[A-Za-z0-9._~+/-]+", ("bearer",)),
        ("jwt", r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", ("eyj",)),
        # Also recognizes JSON keys, quoted values, and Russian labels.
        ("credential", r'''["']?(?:api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?)?token|secret|password|passwd|pwd|пароль|токен|секрет)["']?\s*[:=]\s*["']?[^\s"',}\]]+''', ()),
        ("url_credentials", r"\b[a-z][a-z0-9+.-]{0,31}://[^\s/:]+:[^\s/@]+@", ("://", "@")),
        # Bounded per RFC 5321 (64-char local part, 63-char labels) so large base64 payloads stay linear.
        ("email", r"\b[A-Z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Z0-9-]{1,63}(?:\.[A-Z0-9-]{1,63})+\b", ("@",)),
        ("phone", r"\+\d[\d ()-]{8,}\d\b", ("+",)),
        ("phone", r"(?:\b(?:phone|mobile|telephone|телефон)\b)\s*[:=]\s*[\d+][\d ()-]{6,}\d", ()),
        ("id_document", r"(?:\b(?:iin|ssn|passport|иин|паспорт)\b)\s*[:=]\s*[A-ZА-Я0-9][A-ZА-Я0-9 -]{4,}", ()),
        # Retrieval already redacts some raw secrets. Do not silently send the
        # remainder of that request under the owner's whole-request block policy.
        ("redacted_marker", r"\[REDACTED\]", ("[redacted]",)),
    )
)
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b")
_UUID4 = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b", re.IGNORECASE)
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_LABEL = re.compile(r"(?:api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?)?token|secret|password|passwd|pwd|пароль|токен|секрет)", re.IGNORECASE)
_PAIR_LABEL = re.compile(
    r"(?:api[_ -]?key|(?:access[_ -]?|refresh[_ -]?|auth[_ -]?)?token|secret|password|passwd|pwd|пароль|токен|секрет"
    r"|phone|mobile|telephone|телефон|iin|ssn|passport|иин|паспорт)",
    re.IGNORECASE,
)


def _iban(normalized: str) -> bool:
    for match in _IBAN.finditer(normalized.upper()):
        iban = match.group().replace(" ", "")
        rotated = iban[4:] + iban[:4]
        number = "".join(str(ord(char) - 55) if char.isalpha() else char for char in rotated)
        if int(number) % 97 == 1:
            return True
    return False


def _card(normalized: str) -> bool:
    # UUIDv4 groups can accidentally satisfy Luhn. Keep a nonnumeric
    # separator so the card check still sees numbers next to an identifier.
    for match in _CARD.finditer(_UUID4.sub("_", normalized)):
        digits = [int(char) for char in match.group() if char.isascii() and char.isdigit()]
        if not 13 <= len(digits) <= 19 or len(set(digits)) < 2:
            continue
        # Luhn validation avoids classifying arbitrary IDs as payment cards.
        checksum = sum((digit * 2 - 9 if digit > 4 else digit * 2) if index % 2 else digit
                       for index, digit in enumerate(reversed(digits)))
        if checksum % 10 == 0:
            return True
    return False


def _text_categories(text: str, known_secrets: tuple[str, ...]) -> set[str]:
    if text.isascii():
        normalized = text
    else:
        normalized = unicodedata.normalize("NFKC", text)
        normalized = "".join(char for char in normalized if unicodedata.category(char) != "Cf")
    lower = normalized.lower()
    found: set[str] = set()
    for category, pattern, needles in _PATTERNS:
        if needles and not all(needle in lower for needle in needles):
            continue
        if pattern.search(normalized):
            found.add(category)
    if any(secret and secret in text for secret in known_secrets):
        found.add("known_secret")
    if _iban(normalized):
        found.add("iban")
    if _card(normalized):
        found.add("payment_card")
    return found


def _collect(value: Any, known_secrets: tuple[str, ...], found: set[str]) -> None:
    if isinstance(value, str):
        found |= _text_categories(value, known_secrets)
        # Tool arguments may contain JSON unicode escapes hiding a token.
        stripped = value.lstrip()
        if stripped and stripped[0] in '{["':
            try:
                decoded = json.loads(value)
            except (ValueError, RecursionError):
                return
            if decoded != value:
                _collect(decoded, known_secrets, found)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            # JSON Schema property names describe possible user data. A field
            # named "secret" is not itself a credential (its supplied value is
            # still recursively inspected below).
            if key != "secret":
                _collect(str(key), known_secrets, found)
            # Scanning the key/value pair also recognizes structured secrets
            # whose value has no vendor-specific prefix.
            if isinstance(item, (str, int, float)) and isinstance(key, str) and _PAIR_LABEL.fullmatch(key):
                found |= _text_categories(f"{key}={item}", known_secrets)
            # Preserve the label across nested objects and arrays: the
            # payload may represent a credential as {password: {value: ...}}.
            if (isinstance(key, str) and _LABEL.fullmatch(key)
                    and item not in (None, "", [], {})
                    and not (isinstance(item, Mapping) and item.get("type") in {"boolean", "string", "integer", "number", "object", "array"})):
                found.add("credential")
            _collect(item, known_secrets, found)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect(item, known_secrets, found)


def classify_sensitive_payload(value: Any, *, known_secrets: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Sorted categories that ensure_safe_payload would block, without I/O."""
    found: set[str] = set()
    _collect(value, known_secrets, found)
    return tuple(sorted(found))


def diagnose_sensitive_parts(
    parts: Sequence[tuple[str, Any]], *, known_secrets: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Sorted categories and the allowlisted context locations that contain them."""
    categories: set[str] = set()
    sources: set[str] = set()
    for source, value in parts:
        if source not in SENSITIVE_SOURCES:
            continue
        found = classify_sensitive_payload(value, known_secrets=known_secrets)
        if found:
            categories.update(found)
            sources.add(source)
    return tuple(sorted(categories)), tuple(sorted(sources))


def blocked_details(error: SensitiveDataBlocked, *, provider_called: bool = False) -> dict[str, Any]:
    """The only description of a block that may enter run events: closed enums, never values."""
    return {"provider_called": provider_called, "sensitive_categories": list(error.categories),
            "sensitive_sources": list(error.sources)}


def ensure_safe_payload(value: Any, *, known_secrets: tuple[str, ...] = ()) -> None:
    """Inspect nested JSON values and encoded JSON tool arguments, without I/O."""
    categories = classify_sensitive_payload(value, known_secrets=known_secrets)
    if categories:
        raise SensitiveDataBlocked(categories=categories)


def ensure_safe_request(request: ProviderRequest, *, known_secrets: tuple[str, ...] = ()) -> None:
    categories = classify_sensitive_payload(asdict(request), known_secrets=known_secrets)
    if not categories:
        return
    prompt = max((index for index, message in enumerate(request.messages) if message.role == "user"), default=None)
    parts: list[tuple[str, Any]] = [("tool_schema", request.tools)]
    for index, message in enumerate(request.messages):
        source = ("system_context" if message.role == "system" else "tool_output" if message.role == "tool"
                  else "prompt" if index == prompt else "conversation_history")
        parts += [(source, message.content), ("tool_arguments", [asdict(call) for call in message.tool_calls])]
    raise SensitiveDataBlocked(categories=categories,
                               sources=diagnose_sensitive_parts(parts, known_secrets=known_secrets)[1])
