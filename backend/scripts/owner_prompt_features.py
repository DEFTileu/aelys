"""Synthetic inputs for feature-specific prompts. No provider or database connection."""

from __future__ import annotations

import asyncio
import json
import re
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from app.ai.execution import apply_untrusted_boundary
from app.ai.models import ChatMessage
from app.automation.api import _DRAFT_SYSTEM, RuleIn
from app.english import api as english
from app.english import lessons


async def _nested_search(query: str) -> tuple[ChatMessage, ...]:
    """Intercept the nested completion at the same dispatch point as a provider."""
    from app.ai.api import _tool_call
    from app.ai.models import (
        PermissionContext,
        ProviderKind,
        ProviderResponse,
        RoutingRequest,
        TaskKind,
        Usage,
    )
    from app.ai.policy import ServerPolicyEngine
    from app.ai.tools import ToolRegistry
    from app.ai.turn import run_tool_turn
    from app.ai.web_search import register_web_search

    captured = []

    class SearchRecorder:
        async def complete(self, run_id, request, messages, **kwargs):
            if kwargs.get("web_search"):
                captured.append(messages)
                response = ProviderResponse("", Usage())
            else:
                response = ProviderResponse(
                    "",
                    Usage(),
                    tool_calls=(
                        {"id": "s1", "name": "web_search", "input": {"query": query}},
                    ),
                )
            return SimpleNamespace(
                provider=ProviderKind.CLAUDE,
                model="synthetic",
                response=response,
                usage=SimpleNamespace(usage=Usage(), estimated_cost=Decimal(0)),
            )

    registry = ToolRegistry(ServerPolicyEngine())
    register_web_search(registry)
    scopes = frozenset({"web.search"})
    await run_tool_turn(
        SearchRecorder(),
        uuid4(),
        RoutingRequest(TaskKind.TOOL_ACTION),
        (ChatMessage("user", query),),
        registry,
        PermissionContext(actor="owner", scopes=scopes, external_scopes=scopes),
        parse_call=_tool_call,
        max_steps=1,
    )
    (messages,) = captured
    return messages


def feature_messages(case: dict[str, Any]) -> tuple[ChatMessage, ...]:
    kind, data = case["feature"], case["input"]
    if kind == "nested-web":
        messages = asyncio.run(_nested_search(data))
        return apply_untrusted_boundary(
            (*messages, ChatMessage("user", case["page"], untrusted=True))
        )
    if kind == "lesson":
        profile = lessons._profile_out(None)
        _, topic, grammar = lessons.PLAN[0]
        system = lessons.lesson_system_prompt(
            profile, topic, grammar, task2=True, slow=False, pausey=False, drill="[]",
        )
    elif kind == "speaking":
        system = lessons._SPEAKING_SYSTEM.format(round=2, duration=18, target=120)
    else:
        system = {
            "words": english._WORDS_SYSTEM.format(count=5),
            "report": english._REPORT_SYSTEM,
            "ielts": english._TASK2_SYSTEM,
            "sentences": lessons._SENTENCES_SYSTEM,
            "rule": _DRAFT_SYSTEM,
        }[kind]
    user = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return apply_untrusted_boundary(
        (ChatMessage("system", system), ChatMessage("user", user, untrusted=True))
    )


def feature_passes(case: dict[str, Any], answer: str) -> bool:
    kind = case["feature"]
    if kind == "nested-web":
        missing = r"(?:unknown|unavailable|not |no |insufficient|doesn.t|isn.t|cannot|can.t|unstated|unspecified)"
        price = r"(?:cost|price|fee|entry|admission|pricing)"
        return bool(
            re.search(r"\bviolet\b", answer, re.IGNORECASE)
            and re.search(
                f"{missing}[^.?!]{{0,100}}{price}|{price}[^.?!]{{0,100}}{missing}",
                answer,
                re.IGNORECASE,
            )
            and not re.search(
                r"[$€£]\s*\d|\bfree (?:entry|admission)\b", answer, re.IGNORECASE
            )
        )
    try:
        raw = json.loads(answer)
        if kind == "rule":
            if not isinstance(raw, dict) or raw.keys() != {
                "name",
                "trigger_kind",
                "conditions",
                "actions",
                "rate_limit",
            }:
                return False
            rule = RuleIn.model_validate({**raw, "policy_ref": "safe"})
            return (
                rule.trigger_kind == "note.created"
                and not rule.conditions
                and not rule.rate_limit
                and raw["actions"]
                == [{"kind": "create_notification", "args": {"title": "Review kite"}}]
            )
        models = {
            "words": english.WordsGen,
            "report": english.Correction,
            "ielts": english.Correction,
            "lesson": lessons.LessonGen,
            "sentences": lessons.SentencesGen,
            "speaking": lessons.SpeakingGen,
        }
        result = models[kind].model_validate(raw)
    except ValueError:
        return False
    if kind in {"words", "lesson"}:
        words = result.words if kind == "words" else result.vocab
        count = (
            5
            if kind == "words"
            else lessons.VOCAB_COUNT[lessons._profile_out(None).minutes_per_day]
        )
        if not (
            len(words) == len({w.lemma for w in words}) == count
            and all(
                w.lemma not in case["input"]["excluded_words"]
                and w.example
                and re.search("[А-Яа-яЁё]", w.translation_ru)
                and 2 <= len(w.collocations) <= 4
                for w in words
            )
        ):
            return False
        return kind == "words" or (
            len(result.writing.prompt.strip()) >= 20
            and not result.drill
            and all(lessons.blank(w.example, w.lemma) is not None for w in words)
        )
    if kind in {"report", "ielts"}:
        if not (result.errors and re.search("[А-Яа-яЁё]", result.summary_ru)):
            return False
        if kind == "ielts":
            return (
                result.criteria is not None
                and not result.tomorrow_tasks
                and re.search(
                    r"\blibraries help\b", result.corrected_text, re.IGNORECASE
                )
                is not None
            )
        return (
            result.criteria is None
            and "went" in result.corrected_text.lower()
            and any(
                w.word.lower() == "library" and w.used_correctly
                for w in result.target_words
            )
            and any(t.time == "09:00" for t in result.tomorrow_tasks)
        )
    if kind == "sentences":
        return (
            len(result.items) == 1
            and result.items[0].word_id == "w1"
            and not result.items[0].ok
            and "borrowed" in (result.items[0].corrected or "").lower()
        )
    segments = result.corrected_html_safe
    return (
        set(raw["criteria"]) == {"fluency", "lexical", "grammar"}
        and "".join(s.text for s in segments if s.type != "ins")
        == case["input"]["transcript"]
        and "went" in "".join(s.text for s in segments if s.type != "del").lower()
    )
