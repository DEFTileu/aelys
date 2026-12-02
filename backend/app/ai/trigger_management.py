"""Owner-requested inventory and version-bound pause of personal agent rules."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal

from app.automation import schedules
from app.core.models import AutomationRule as Rule
from pydantic import Field, StrictInt
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .owner_trigger_tools import SCOPE, Args
from .tools import ToolDescriptor, ToolRegistry

LIST = "list_personal_agent_triggers"
PAUSE = "pause_personal_agent_trigger"
READ = "agent_triggers.read"
PAGE_SIZE = 20


class Management(Args):
    kind: Literal["list", "pause"]
    target: str = ""

    @property
    def scope(self) -> str:
        return READ if self.kind == "list" else SCOPE


class Page(Args):
    after_id: str | None = Field(default=None, min_length=1, max_length=36)


class Target(Args):
    id: str = Field(min_length=1, max_length=36)
    version: StrictInt = Field(ge=1)
    name: str = Field(max_length=200)


def management_request(text: str) -> Management | None:
    command = text.strip()
    if re.fullmatch(
        r"(?:(?:какие (?:у меня )?(?:(?:есть|настроены) )?|покажи (?:мои )?)"
        r"(?:автозапуски|правила(?: агента)?)|list (?:my )?(?:personal agent triggers|triggers))[?.!]?",
        command,
        re.IGNORECASE,
    ):
        return Management(kind="list")
    match = re.fullmatch(
        r'(?:поставь на паузу|приостанови|pause) (?:(?:автозапуск|правило|trigger) )?'
        r'(«[^»\n]{1,200}»|“[^”\n]{1,200}”|"[^"\n]{1,200}"|[\w][\w -]{0,199})[.!]?',
        command,
        re.IGNORECASE,
    )
    if not match:
        return None
    target = match[1].strip()
    if target.startswith(("«", "“", '"')):
        target = target[1:-1].strip()
    return Management(kind="pause", target=target) if target else None


def _rules(owner_id: str):
    from app.automation.agent import SUPPORTED_EVENTS

    return (
        Rule.owner_id == owner_id,
        Rule.deleted_at.is_(None),
        Rule.policy_ref == "personal_agent",
        Rule.trigger_kind.in_(SUPPORTED_EVENTS),
        func.json_array_length(Rule.actions_json) == 1,
        Rule.actions_json[0]["kind"].as_string() == "run_personal_agent",
    )


def _summary(rule: Rule) -> dict:
    # Rules registered from chat can use the instruction itself as their default name.
    instruction = rule.actions_json[0].get("args", {}).get("instruction")
    name = rule.name[:200]
    if isinstance(instruction, str) and name == instruction[:200]:
        name = rule.trigger_kind
    schedule = {}
    if rule.trigger_kind in schedules.KINDS:
        try:
            schedules.validate_conditions(rule.trigger_kind, rule.conditions_json)
        except ValueError:
            pass
        else:
            schedule = {k: v[:128] for k, v in rule.conditions_json.items()}
    return {
        "id": rule.id,
        "version": rule.version,
        "name": name,
        "trigger_kind": rule.trigger_kind,
        "schedule": schedule,
        "enabled": rule.enabled,
    }


async def register_management(
    registry: ToolRegistry, db: AsyncSession, owner_id: str, request: Management
) -> None:
    rules = select(Rule).where(*_rules(owner_id)).order_by(Rule.id)
    if request.kind == "list":

        async def inventory(args: Mapping[str, Any]) -> Mapping[str, Any]:
            query = rules.where(Rule.id > args["after_id"]) if args["after_id"] else rules
            rows = (await db.scalars(query.limit(PAGE_SIZE + 1))).all()
            return {
                "items": [_summary(row) for row in rows[:PAGE_SIZE]],
                "next_after_id": rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None,
            }

        registry.register(
            ToolDescriptor(
                LIST,
                "List the owner's personal agent triggers. Pass next_after_id as after_id for the next page.",
                READ,
                lambda args: Page.model_validate(args).model_dump(mode="json"),
                inventory,
                input_schema=Page.model_json_schema(),
            )
        )
        return

    names = {request.target.casefold()}
    if "ежедневную сводку" in names:
        names.add("ежедневная сводка")
    target = None
    # SQLite's lower() only handles ASCII. Stream to resolve Unicode names and detect duplicates.
    rows = await db.stream_scalars(rules.execution_options(yield_per=100))
    try:
        async for row in rows:
            if row.id != request.target and row.name.casefold() not in names:
                continue
            if target is not None:
                target = None
                break
            target = Target(id=row.id, version=row.version, name=_summary(row)["name"])
    finally:
        await rows.close()
    register_pause(registry, db, owner_id, target=target)


def register_pause(
    registry: ToolRegistry,
    db: AsyncSession,
    owner_id: str,
    *,
    target: Target | None = None,
    approval: bool = False,
) -> None:
    def validate(args: Mapping[str, Any]) -> Mapping[str, Any]:
        if approval:
            return Target.model_validate(args).model_dump(mode="json")
        Args.model_validate(args)
        if target is None:
            raise ValueError("No unique matching trigger. Ask the owner for its ID.")
        return target.model_dump(mode="json")

    receipt: dict | None = None

    async def pause(args: Mapping[str, Any]) -> Mapping[str, Any]:
        nonlocal receipt
        if receipt is not None:
            return receipt
        filters = (*_rules(owner_id), Rule.id == args["id"], Rule.version == args["version"])
        updated = await db.scalar(
            update(Rule)
            .where(*filters, Rule.enabled.is_(True))
            .values(enabled=False, version=Rule.version + 1)
            .returning(Rule.version)
        )
        if updated is None:
            updated = await db.scalar(select(Rule.version).where(*filters, Rule.enabled.is_(False)))
        if updated is None:
            raise ValueError("Trigger changed. Request a new pause.")
        receipt = {"id": args["id"], "version": updated, "enabled": False}
        if updated == args["version"]:
            receipt["changed"] = False
        return receipt

    registry.register(
        ToolDescriptor(
            PAUSE,
            "Pause only the trigger named by the current owner. The server selects its ID and version.",
            SCOPE,
            validate,
            pause,
            input_schema=Args.model_json_schema(),
        )
    )
