"""Register the trigger specified in the current owner's standalone request."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.models import AIMessage, AutomationRule
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .owner_time import Countdown, WallTime, resolve_schedule
from .tools import ToolDescriptor, ToolRegistry

TOOL = 'register_personal_agent_trigger'
SCOPE = 'agent_triggers.write'
ReadScope = Literal['tasks.read', 'notes.read', 'calendar.read', 'chat_history.read']


class Args(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class Delay(Args):
    kind: Literal['delay']
    minutes: StrictInt = Field(ge=1, le=525600)


def _valid_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError('Unknown owner timezone') from exc
    return value


OwnerZone = Annotated[str, Field(max_length=64), AfterValidator(_valid_zone)]


class Once(Args):
    kind: Literal['schedule.once']
    at: AwareDatetime
    timezone: OwnerZone | None = None


class Daily(Args):
    kind: Literal['schedule.daily']
    time: str = Field(pattern=r'^([01][0-9]|2[0-3]):[0-5][0-9]$')
    timezone: OwnerZone


class Telegram(Args):
    chat_id: StrictInt = Field(ge=-(2**52-1), le=2**52-1)

    @field_validator('chat_id')
    @classmethod
    def nonzero(cls, value: int) -> int:
        if not value:
            raise ValueError('Expected nonzero Telegram chat ID')
        return value


class TelegramMessage(Telegram):
    kind: Literal['telegram.message']


class TelegramMention(Telegram):
    kind: Literal['telegram.mention']
    mention_target: Literal['owner', 'bot'] | None = None


class OwnerTrigger(Args):
    trigger: Annotated[Delay | Once | Daily | TelegramMessage | TelegramMention, Field(discriminator='kind')]
    instruction: str = Field(min_length=1, max_length=2000)
    read_scopes: list[ReadScope] = Field(default_factory=list, max_length=4)
    include_event_text: StrictBool = False
    delivery: Literal['app', 'telegram'] = 'app'

    @model_validator(mode='after')
    def valid_grants(self):
        if self.include_event_text and not isinstance(self.trigger, Telegram):
            raise ValueError('Event text requires a Telegram trigger')
        if len(set(self.read_scopes)) != len(self.read_scopes):
            raise ValueError('Repeated read scope')
        return self


TELEGRAM_DAILY_LIMIT = 10
_POLITE = r'(?:(?:please|пожалуйста),? )?'
_WAKE = r'(?:wake up|wake the agent|разбуди агента|проснись) '
_DELAY = r'(?:in|через) (?:([0-9]{1,6}) (minutes?|минут(?:у|ы)?|hours?|час(?:а|ов)?)|(час|минуту))'
_CLOCK = r'([0-9]{1,2}:[0-9]{2})'
_DAILY = r'(?:daily at|every day at|каждый день в|ежедневно в) ' + _CLOCK
_TOMORROW = r'(?:tomorrow at|завтра в) ' + _CLOCK
_MESSAGE = r'(?:on telegram message in|при (?:новом )?сообщении в чате)'
_MENTION = r'(?:on telegram mention in|при упоминании в чате)'
_OWNER_MENTION = r'когда меня упомянут в чате'
_BOT_MENTION = r'когда упомянут бота в чате'
_EVENT = rf'({_MESSAGE}|{_MENTION}|{_OWNER_MENTION}|{_BOT_MENTION}) (-?[0-9]{{1,16}})'
_NATURAL = re.compile(
    rf'{_POLITE}(?P<wake>{_WAKE})?(?P<header>{_DELAY}|{_DAILY}|{_TOMORROW}|{_EVENT})'
    r'(?:,\s*|\s+)(?:(?:and|и) )?(?P<action>.+)', re.IGNORECASE,
)
_TASK_LIST = r'(?:список (?:моих )?задач|мои задачи)'
_CALENDAR = r'(?:план|список|расписание) встреч из (?:моего )?календаря'
_SUMMARY = r'(?:(?:кратко )?перескажи (?:его|сообщение)|кратко,? о ч[её]м (?:это )?сообщение)'


def _schedule(schedule: str, timezone: str, at: datetime) -> Once | Daily | TelegramMessage | TelegramMention | None:
    if match := re.fullmatch(_DELAY, schedule):
        amount, unit, singular = match.groups()
        minutes = int(amount or 1) * (60 if (unit or singular).startswith(('hour', 'час')) else 1)
        return Once(kind='schedule.once', at=resolve_schedule(Countdown(in_minutes=minutes), at, timezone), timezone=timezone)
    if match := re.fullmatch(r'(?:at|once at|однократно в) (\d{4}-\d\d-\d\dt\S+)', schedule):
        return Once.model_validate({'kind': 'schedule.once', 'at': match[1].upper(), 'timezone': timezone})
    if match := re.fullmatch(_DAILY, schedule):
        return Daily(kind='schedule.daily', time=match[1].zfill(5), timezone=timezone)
    if match := re.fullmatch(_TOMORROW, schedule):
        wall = WallTime(day='tomorrow', local_time=match[1].zfill(5))
        return Once(kind='schedule.once', at=resolve_schedule(wall, at, timezone), timezone=timezone)
    if match := re.fullmatch(_EVENT, schedule):
        chat_id = int(match[2])
        if re.fullmatch(_MESSAGE, match[1]):
            return TelegramMessage(kind='telegram.message', chat_id=chat_id)
        target: Literal['owner', 'bot'] | None = None
        if match[1] == _OWNER_MENTION:
            target = 'owner'
        elif match[1] == _BOT_MENTION:
            target = 'bot'
        return TelegramMention(kind='telegram.mention', chat_id=chat_id, mention_target=target)
    return None


def owner_trigger_request(text: str, timezone: str, *, at: datetime, telegram: bool = False) -> OwnerTrigger | None:
    """Compile only a standalone owner command. Grants match the entire requested object."""
    text = text.strip()
    header, strict, instruction = text.partition(': ')
    if not strict and any(mark in text for mark in ('?', '\n', '«', '»', '"', '“', '”', '`')):
        return None
    if '\n' in header or '\r' in header:
        return None
    natural = None
    if not strict:
        natural = _NATURAL.fullmatch(text)
        if not natural:
            return None
        header, instruction = natural['header'], natural['action']
    schedule, *options = header.casefold().split(';')
    try:
        trigger = _schedule(re.sub('^' + _POLITE + _WAKE, '', schedule), timezone, at)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    if trigger is None:
        return None

    scopes: list[str] = []
    event_text = False
    delivery = 'app'
    destinations = ['send to me on telegram', 'пришли мне в telegram', 'пришли мне в телеграм',
                    'отправь мне в telegram', 'отправь мне в телеграм']
    if telegram:
        destinations.extend(('напиши мне сюда', 'пришли мне сюда', 'отправь мне сюда'))
    body = instruction.casefold().rstrip('.!')
    direct_delivery = False
    for destination in destinations:
        if body.startswith(destination + ' '):
            body = body[len(destination) + 1:]
            direct_delivery = True
            delivery = 'telegram'
            break
        suffix = re.search(r'(?:,? (?:and|и) |, )' + re.escape(destination) + r'[.!]?$', instruction, re.IGNORECASE)
        if suffix:
            instruction = instruction[:suffix.start()]
            body = instruction.casefold().rstrip('.!')
            delivery = 'telegram'
            break
    if natural:
        if re.search(r'\b(?:не|not|never)\b', instruction, re.IGNORECASE):
            return None
        event_text = isinstance(trigger, Telegram) and bool(re.fullmatch(_SUMMARY, body))
        read_command = re.fullmatch(r'(?:покажи|подготовь|составь) (?:мне )?(.+)', body)
        if read_command:
            body = read_command[1]
        if not (natural['wake'] or direct_delivery or read_command or event_text):
            return None
        if (direct_delivery or read_command) and re.fullmatch(_TASK_LIST, body):
            scopes.append('tasks.read')
        if (direct_delivery or read_command) and re.fullmatch(_CALENDAR, body):
            scopes.append('calendar.read')
    for option in options:
        option = option.strip()
        if option.startswith(('read ', 'читать ')):
            scopes.extend(part.strip() for part in option.split(' ', 1)[1].split(','))
        elif option in {'include event text', 'включи текст сообщения'}:
            event_text = True
        elif option in destinations:
            delivery = 'telegram'
        else:
            return None
    try:
        return OwnerTrigger.model_validate({
            'trigger': trigger, 'instruction': instruction, 'read_scopes': scopes,
            'include_event_text': event_text, 'delivery': delivery,
        })
    except ValidationError:
        return None


def register_owner_trigger(registry: ToolRegistry, db: AsyncSession, owner_id: str, source_id: str,
                           seed: OwnerTrigger | None = None) -> None:
    def validate(arguments: Mapping[str, Any]) -> dict:
        if seed is not None:
            Args.model_validate(arguments)
            return seed.model_dump(mode='json')
        return OwnerTrigger.model_validate(arguments).model_dump(mode='json')

    async def save(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        request = OwnerTrigger.model_validate(arguments)
        trigger = request.trigger
        if isinstance(trigger, Delay):
            # Pending proposals saved before relative schedules were frozen.
            message = await db.get_one(AIMessage, source_id)
            instant = resolve_schedule(Countdown(in_minutes=trigger.minutes), message.created_at, 'UTC')
            trigger = Once(kind='schedule.once', at=instant)
        conditions = trigger.model_dump(mode='json', exclude={'kind'}, exclude_none=True)
        rule_id = str(uuid5(NAMESPACE_URL, f'aelys/owner-trigger/{owner_id}/{source_id}'))
        insert = pg_insert if db.get_bind().dialect.name == 'postgresql' else sqlite_insert
        async with db.begin_nested():
            created = await db.scalar(insert(AutomationRule).values(
                id=rule_id, owner_id=owner_id, name=request.instruction[:200], trigger_kind=trigger.kind, conditions_json=conditions,
                actions_json=[{'kind': 'run_personal_agent', 'args': request.model_dump(exclude={'trigger'})}],
                policy_ref='personal_agent', enabled=True, rate_limit_json=(
                    {'max_executions': TELEGRAM_DAILY_LIMIT, 'window_seconds': 86400} if isinstance(trigger, Telegram) else {}
                ),
            ).on_conflict_do_nothing(index_elements=['id']).returning(AutomationRule.id))
            if created and isinstance(trigger, Once) and trigger.at <= datetime.now(UTC):
                raise ValueError("The one-time schedule must be in the future")
            rule = await db.get_one(AutomationRule, rule_id)
            if created and request.delivery == 'telegram':
                from app.integrations.telegram_agent_delivery import (
                    configure_rule_delivery,
                )
                await configure_rule_delivery(db, rule, 'telegram')
        return {'id': rule.id, 'trigger_kind': rule.trigger_kind, 'conditions': rule.conditions_json,
                'enabled': rule.enabled and rule.deleted_at is None}

    description = (
        "Register the personal agent trigger specified by the current owner. "
        "The server supplies the instruction and grants. "
        f"Telegram event rules run at most {TELEGRAM_DAILY_LIMIT} times in 24 hours."
    )
    registry.register(ToolDescriptor(
        TOOL, description, SCOPE, validate, save,
        input_schema=Args.model_json_schema() if seed else OwnerTrigger.model_json_schema(),
    ))
