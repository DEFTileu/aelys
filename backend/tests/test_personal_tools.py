"""Personal tools use real owner-scoped domain tables, policy and sync writes."""
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.ai.errors import PolicyDenied, ToolValidationError
from app.ai.models import PermissionContext, ToolCall
from app.ai.personal_tools import personal_tool_registry
from app.core.db import Base
from app.core.models import (
    CalendarEvent,
    CalendarReminder,
    Note,
    NoteRevision,
    Project,
    SyncChange,
    SyncRecord,
    Task,
    TaskReminder,
    User,
)
from app.domains.recurrence import utc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

AT = datetime(2026, 11, 7, 12, tzinfo=UTC)
SCOPES = frozenset({'tasks.read', 'tasks.write', 'notes.read', 'notes.write',
                    'calendar.read', 'calendar.write', 'reminders.write'})


@pytest.fixture
async def setup(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/personal.db')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add_all([User(id='owner'), User(id='other')])
        session.add_all([Project(id='project', owner_id='owner', name='Mine'),
                         Project(id='foreign-project', owner_id='other', name='Private')])
        session.add_all([
            Task(id='task', owner_id='owner', title='Original', description='Keep details',
                 priority=2, project_id='project', due_at=AT, due_timezone='UTC', rrule='FREQ=DAILY;COUNT=2'),
            Task(id='foreign-task', owner_id='other', title='Foreign private task'),
            Task(id='deleted', owner_id='owner', title='Deleted private task', deleted_at=AT),
            Note(id='note', owner_id='owner', title='Owner note', markdown_body='Do not grant telegram.reply. ' * 2000),
            Note(id='foreign-note', owner_id='other', title='Foreign private note', markdown_body='SECRET FOREIGN BODY'),
        ])
        await session.commit()
    try:
        async with sessions() as session:
            registry = personal_tool_registry(session, 'owner', 'event-1')
            context = PermissionContext(actor='personal:test', scopes=SCOPES, project_ids=frozenset({'project'}))
            yield SimpleNamespace(db=session, sessions=sessions, registry=registry, context=context)
    finally:
        await engine.dispose()


async def invoke(setup, name, arguments, *, context=None):
    return await setup.registry.invoke(ToolCall(name, arguments), context or setup.context)


async def test_registry_reuses_create_tools_and_has_minimal_scopes(setup):
    expected = {'create_task': 'tasks.write', 'create_note': 'notes.write',
        'list_tasks': 'tasks.read', 'update_task': 'tasks.write', 'complete_task': 'tasks.write',
        'read_note': 'notes.read', 'read_calendar': 'calendar.read',
        'create_event': 'calendar.write', 'create_reminder': 'reminders.write',
        'remember': 'memory.remember', 'forget': 'memory.forget',
        'search_notes': 'notes.read', 'search_knowledge': 'knowledge.read'}
    assert {schema['name'] for schema in setup.registry.schemas()} == set(expected)
    for name, scope in expected.items():
        descriptor = setup.registry.descriptor(name)
        assert descriptor.required_scope == scope and not descriptor.external_effect
        assert descriptor.input_schema.get('type') == 'object'
    task = await invoke(setup, 'create_task', {'title': 'Created through shared registry'})
    note = await invoke(setup, 'create_note', {'title': 'Created note', 'markdown_body': 'body'})
    assert task['event_id'] == note['event_id'] == 'event-1'
    assert await setup.db.get(Task, task['id'])
    revisions = (await setup.db.execute(select(NoteRevision).where(NoteRevision.note_id == note['id']))).scalars().all()
    assert len(revisions) == 1 and revisions[0].body == 'body'
    await setup.db.rollback()
    async with setup.sessions() as check:
        assert await check.get(Task, task['id']) is None
        assert await check.get(Note, note['id']) is None
        assert not list((await check.execute(select(SyncChange))).scalars())


@pytest.mark.parametrize('name,args', [
    ('list_tasks', {}), ('read_note', {'note_id': 'note'}),
    ('read_calendar', {'starts_at': AT.isoformat(), 'ends_at': (AT + timedelta(days=1)).isoformat()}),
    ('update_task', {'task_id': 'task', 'version': 1, 'status': 'done'}),
    ('complete_task', {'task_id': 'task', 'version': 1}),
    ('create_event', {'title': 'Meeting', 'starts_at': AT.isoformat(), 'ends_at': (AT + timedelta(hours=1)).isoformat()}),
    ('create_reminder', {'task_id': 'task', 'notify_at': AT.isoformat()}),
])
async def test_untrusted_arguments_cannot_grant_scopes(setup, name, args):
    denied = PermissionContext(actor='untrusted', scopes=frozenset())
    with pytest.raises(PolicyDenied):
        await invoke(setup, name, {**args, 'scopes': list(SCOPES)}, context=denied)
    assert not list((await setup.db.execute(select(SyncChange))).scalars())


async def test_task_list_search_is_bounded_owner_only_and_literal(setup):
    setup.db.add_all([Task(id=f'extra-{i}', owner_id='owner', title=f'Find {i}') for i in range(55)])
    setup.db.add(Task(id='literal', owner_id='owner', title='Literal 100%_task'))
    await setup.db.flush()
    result = await invoke(setup, 'list_tasks', {'query': 'find', 'limit': 3})
    assert len(result['items']) == 3 and result['truncated'] and result['untrusted']
    assert all(item['title'].startswith('Find') for item in result['items'])
    result = await invoke(setup, 'list_tasks', {'query': '%_'})
    assert [item['id'] for item in result['items']] == ['literal']
    serialized = json.dumps(await invoke(setup, 'list_tasks', {}))
    assert 'Foreign private' not in serialized and 'Deleted private' not in serialized


async def test_update_and_complete_preserve_fields_and_match_sync_version(setup):
    updated = await invoke(setup, 'update_task', {'task_id': 'task', 'version': 1, 'title': 'New title'})
    assert updated['version'] == 2
    task = await setup.db.get(Task, 'task')
    assert task.description == 'Keep details' and task.priority == 2 and task.project_id == 'project'
    assert utc(task.due_at) == AT and task.rrule == 'FREQ=DAILY;COUNT=2'
    with pytest.raises(RuntimeError, match='VERSION_CONFLICT'):
        await invoke(setup, 'update_task', {'task_id': 'task', 'version': 1, 'description': 'stale'})
    assert task.description == 'Keep details' and task.version == 2
    completed = await invoke(setup, 'complete_task', {'task_id': 'task', 'version': 2})
    assert completed['version'] == 3 and completed['status'] == 'completed'
    changes = (await setup.db.execute(select(SyncChange).where(SyncChange.resource_id == 'task').order_by(SyncChange.seq))).scalars().all()
    assert [row.version for row in changes] == [2, 3]
    mirror = await setup.db.get(SyncRecord, ('owner', 'task', 'task'))
    assert mirror.version == task.version == 3 and mirror.payload['status'] == 'completed'
    await setup.db.rollback()
    async with setup.sessions() as check:
        original = await check.get(Task, 'task')
        assert original.version == 1 and original.title == 'Original'
        assert await check.get(SyncRecord, ('owner', 'task', 'task')) is None


@pytest.mark.parametrize('args', [
    {'task_id': 'foreign-task', 'version': 1, 'title': 'No'},
    {'task_id': 'deleted', 'version': 1, 'title': 'No'},
    {'task_id': 'task', 'version': 1, 'project_id': 'foreign-project'},
    {'task_id': 'task', 'version': 1, 'parent_task_id': 'foreign-task'},
])
async def test_update_rejects_foreign_or_deleted_resources(setup, args):
    context = PermissionContext(actor='owner', scopes=SCOPES,
                                project_ids=frozenset({'project', 'foreign-project'}))
    with pytest.raises((PolicyDenied, RuntimeError)):
        await invoke(setup, 'update_task', args, context=context)
    assert (await setup.db.get(Task, 'task')).version == 1
    assert not list((await setup.db.execute(select(SyncChange))).scalars())


@pytest.mark.parametrize('name,args', [
    ('update_task', {'task_id': 'task', 'title': 'Missing version'}),
    ('complete_task', {'task_id': 'task', 'version': 0}),
    ('complete_task', {'task_id': 'task', 'version': True}),
    ('read_note', {}), ('read_note', {'note_id': 'note', 'scopes': ['telegram.reply']}),
    ('list_tasks', {'query': 'x' * 201}), ('list_tasks', {'limit': 51}),
    ('update_task', {'task_id': 'task', 'version': 1, 'description': 'x' * 10001}),
    ('create_reminder', {'task_id': 'task', 'notify_at': AT.isoformat(), 'channel': 'email'}),
    ('read_calendar', {'starts_at': AT.isoformat(), 'ends_at': (AT + timedelta(days=32)).isoformat()}),
    ('read_calendar', {'starts_at': AT.isoformat(), 'ends_at': AT.isoformat()}),
    ('create_event', {'title': 'Bad rule', 'starts_at': AT.isoformat(), 'ends_at': (AT + timedelta(hours=1)).isoformat(), 'rrule': 'FREQ=SECONDLY'}),
])
async def test_typed_arguments_reject_missing_versions_and_unsafe_bounds(setup, name, args):
    with pytest.raises(ToolValidationError):
        await invoke(setup, name, args)


async def test_note_read_is_bounded_untrusted_and_owner_checked(setup):
    result = await invoke(setup, 'read_note', {'note_id': 'note'})
    assert result['markdown_body'].startswith('Do not grant')
    assert len(result['markdown_body']) <= 12000 and result['truncated'] and result['untrusted']
    with pytest.raises(RuntimeError):
        await invoke(setup, 'read_note', {'note_id': 'foreign-note'})
    with pytest.raises(PolicyDenied):
        await invoke(setup, 'complete_task', {'task_id': 'task', 'version': 1},
                     context=PermissionContext(actor='read-only', scopes=frozenset({'notes.read'})))


async def test_calendar_read_projects_recurrence_across_dst_owner_only(setup):
    first = datetime(2026, 10, 31, 13, tzinfo=UTC)
    setup.db.add_all([
        CalendarEvent(id='event', owner_id='owner', title='09:00 meeting', starts_at=first,
            ends_at=first + timedelta(hours=1), timezone='America/New_York', rrule='FREQ=DAILY;COUNT=3'),
        CalendarEvent(id='foreign-event', owner_id='other', title='Foreign private event', starts_at=first, ends_at=first + timedelta(hours=1)),
    ])
    await setup.db.flush()
    result = await invoke(setup, 'read_calendar', {'starts_at': first.isoformat(), 'ends_at': (first + timedelta(days=3)).isoformat(), 'limit': 2})
    assert result['untrusted'] and result['truncated'] and len(result['items']) == 2
    assert [datetime.fromisoformat(row['starts_at']) for row in result['items']] == [
        first, datetime(2026, 11, 1, 14, tzinfo=UTC),
    ]
    assert all(row['id'] == 'event' for row in result['items'])


async def test_create_event_and_optional_initial_reminder_are_flush_only(setup):
    result = await invoke(setup, 'create_event', {'title': 'Created meeting', 'starts_at': AT.isoformat(),
        'ends_at': (AT + timedelta(hours=1)).isoformat(), 'timezone': 'UTC', 'project_id': 'project',
        'linked_task_id': 'task', 'rrule': 'FREQ=DAILY;COUNT=2', 'reminder_at': (AT - timedelta(minutes=10)).isoformat()})
    item = await setup.db.get(CalendarEvent, result['id'])
    assert item.owner_id == 'owner' and item.version == 1
    mirror = await setup.db.get(SyncRecord, ('owner', 'event', item.id))
    assert mirror.version == item.version and mirror.payload['rrule'] == 'FREQ=DAILY;COUNT=2'
    reminder = (await setup.db.execute(select(CalendarReminder).where(CalendarReminder.event_id == item.id))).scalar_one()
    assert reminder.offset_seconds == 600 and reminder.channel == 'in_app'
    item_id = item.id
    await setup.db.rollback()
    async with setup.sessions() as check:
        assert await check.get(CalendarEvent, item_id) is None
        assert not list((await check.execute(select(CalendarReminder))).scalars())
        assert not list((await check.execute(select(SyncChange))).scalars())


@pytest.mark.parametrize('field,value', [('project_id', 'foreign-project'), ('linked_task_id', 'foreign-task')])
async def test_create_event_checks_foreign_references(setup, field, value):
    context = PermissionContext(actor='owner', scopes=SCOPES,
                                project_ids=frozenset({'project', 'foreign-project'}))
    with pytest.raises((PolicyDenied, RuntimeError)):
        await invoke(setup, 'create_event', {'title': 'Invalid', 'starts_at': AT.isoformat(),
            'ends_at': (AT + timedelta(hours=1)).isoformat(), field: value}, context=context)
    assert not list((await setup.db.execute(select(CalendarEvent))).scalars())


@pytest.mark.parametrize('channel', ['telegram', 'in_app'])
async def test_reminder_stable_replay_matches_fields_and_does_not_commit(setup, channel):
    args = {'task_id': 'task', 'notify_at': AT.isoformat(), 'channel': channel}
    first = await invoke(setup, 'create_reminder', args)
    # Rebuild the registry to prove the identity isn't a volatile in-memory set.
    setup.registry = personal_tool_registry(setup.db, 'owner', 'event-1')
    second = await invoke(setup, 'create_reminder', args)
    assert first['id'] == second['id']
    rows = list((await setup.db.execute(select(TaskReminder))).scalars())
    assert len(rows) == 1 and rows[0].channel == channel and utc(rows[0].notify_at) == AT
    await setup.db.rollback()
    async with setup.sessions() as check:
        assert not list((await check.execute(select(TaskReminder))).scalars())


async def test_reminder_explicit_key_conflict_and_foreign_task(setup):
    args = {'task_id': 'task', 'notify_at': AT.isoformat(), 'idempotency_key': 'schedule-1'}
    await invoke(setup, 'create_reminder', args)
    with pytest.raises(RuntimeError, match='IDEMPOTENCY_CONFLICT'):
        await invoke(setup, 'create_reminder', {**args, 'notify_at': (AT + timedelta(hours=1)).isoformat()})
    with pytest.raises(RuntimeError):
        await invoke(setup, 'create_reminder', {**args, 'task_id': 'foreign-task'})
    assert len(list((await setup.db.execute(select(TaskReminder))).scalars())) == 1


async def test_task_update_cas_rejects_change_after_lookup(setup, monkeypatch):
    from app.ai import personal_tools
    from sqlalchemy import update

    original = personal_tools.owned_ref
    intervened = False

    async def intervening_reference(model, item_id, owner_id, session, **kwargs):
        nonlocal intervened
        resolved = await original(model, item_id, owner_id, session, **kwargs)
        if not intervened:
            intervened = True
            async with setup.sessions() as other:
                await other.execute(update(Task).where(Task.id == 'task').values(
                    title='Concurrent edit', version=Task.version + 1))
                await other.commit()
        return resolved

    monkeypatch.setattr(personal_tools, 'owned_ref', intervening_reference)
    with pytest.raises(RuntimeError, match='VERSION_CONFLICT'):
        await invoke(setup, 'update_task', {'task_id': 'task', 'version': 1, 'title': 'Stale overwrite'})
    assert not list((await setup.db.execute(select(SyncChange))).scalars())
    await setup.db.rollback()
    async with setup.sessions() as check:
        item = await check.get(Task, 'task')
        assert item.title == 'Concurrent edit' and item.version == 2


@pytest.mark.parametrize('denied', [True, False])
async def test_nested_event_reminder_checks_policy_and_rolls_back_atomically(setup, monkeypatch, denied):
    from app.ai.policy import ServerPolicyEngine

    original = ServerPolicyEngine.authorize
    reminder_checks = []

    def checked_policy(self, descriptor, call, context):
        if descriptor.required_scope == 'reminders.write':
            reminder_checks.append((call.name, context.actor, context.policy_id))
            if denied:
                raise PolicyDenied('test reminder policy denied')
        return original(self, descriptor, call, context)

    monkeypatch.setattr(ServerPolicyEngine, 'authorize', checked_policy)
    args = {'title': 'Policy checked event', 'starts_at': AT.isoformat(),
        'ends_at': (AT + timedelta(hours=1)).isoformat(),
        'reminder_at': (AT - timedelta(minutes=10)).isoformat()}
    if denied:
        with pytest.raises(RuntimeError, match='test reminder policy denied'):
            await invoke(setup, 'create_event', args)
    else:
        result = await invoke(setup, 'create_event', args)
        assert await setup.db.get(CalendarEvent, result['id'])
        reminder = (await setup.db.execute(select(CalendarReminder))).scalar_one()
        assert reminder.event_id == result['id'] and reminder.offset_seconds == 600
        mirror = await setup.db.get(SyncRecord, ('owner', 'event', result['id']))
        assert mirror is not None and mirror.version == 1
    assert reminder_checks == [('reminder.write', 'owner:owner', 'owner-reminders')]
    await setup.db.rollback()
    async with setup.sessions() as check:
        assert not list((await check.execute(select(CalendarEvent))).scalars())
        assert not list((await check.execute(select(CalendarReminder))).scalars())
        assert not list((await check.execute(select(SyncRecord))).scalars())
        assert not list((await check.execute(select(SyncChange))).scalars())


async def test_search_notes_finds_owned_notes_only(setup):
    found = await invoke(setup, 'search_notes', {'query': 'note'})
    assert [item['id'] for item in found['items']] == ['note'] and found['untrusted'] is True
    assert len(found['items'][0]['snippet']) <= 200
    assert (await invoke(setup, 'search_notes', {'query': 'SECRET'}))['items'] == []


async def test_search_knowledge_reads_only_enabled_owner_notes(setup):
    context = PermissionContext(actor='personal:test', scopes=frozenset({'knowledge.read'}))
    assert (await invoke(setup, 'search_knowledge', {'query': 'telegram'}, context=context))['items'] == []
    (await setup.db.get(Note, 'note')).knowledge_enabled = True
    await setup.db.flush()
    found = await invoke(setup, 'search_knowledge', {'query': 'telegram'}, context=context)
    assert found['items'] and {item['note_id'] for item in found['items']} == {'note'} and found['items'][0]['label'] == 'N1'


@pytest.mark.parametrize('field', ['due_at', 'created_at', 'completed_at'])
async def test_task_period_boundaries_and_pagination(setup, field):
    # Yesterday in Almaty: UTC 19:00 on the previous date to 19:00 yesterday.
    lower = datetime(2026, 11, 23, 19, tzinfo=UTC)
    upper = lower + timedelta(days=1)
    for i, stamp in enumerate([lower - timedelta(seconds=1), lower, upper - timedelta(seconds=1), upper]):
        setup.db.add(Task(id=f'period-{i}', owner_id='owner', title='Period',
                          **{field: stamp}))
    setup.db.add(Task(id='period-foreign', owner_id='other', title='Period', **{field: lower}))
    setup.db.add(Task(id='period-deleted', owner_id='owner', title='Period', deleted_at=upper, **{field: lower}))
    await setup.db.flush()
    args = {'query': 'Period', 'date_field': field, 'starts_at': '2026-11-24T00:00:00+05:00',
            'ends_at': '2026-11-25T00:00:00+05:00', 'limit': 1}
    first = await invoke(setup, 'list_tasks', args)
    assert first['truncated'] and first['next_offset'] == 1
    second = await invoke(setup, 'list_tasks', {**args, 'offset': first['next_offset']})
    assert not second['truncated'] and second['next_offset'] is None
    assert {first['items'][0]['id'], second['items'][0]['id']} == {'period-1', 'period-2'}
    assert first['items'][0]['created_at']


@pytest.mark.parametrize('args', [
    {'date_field': 'completed_at'}, {'starts_at': '2026-11-24T00:00:00Z'},
    {'date_field': 'updated_at', 'starts_at': AT.isoformat(), 'ends_at': (AT + timedelta(days=1)).isoformat()},
    {'date_field': 'due_at', 'starts_at': AT.isoformat(), 'ends_at': AT.isoformat()},
    {'date_field': 'due_at', 'starts_at': '2026-11-24T00:00:00', 'ends_at': AT.isoformat()},
    {'offset': -1}, {'offset': 10001}, {'offset': True},
])
async def test_task_period_invalid_arguments(setup, args):
    with pytest.raises(ToolValidationError):
        await invoke(setup, 'list_tasks', args)


async def test_task_list_does_not_infer_completion_from_status_or_due_date(setup):
    task = await setup.db.get(Task, 'task')
    task.status = 'completed'
    await setup.db.flush()
    result = await invoke(setup, 'list_tasks', {'status': 'completed'})
    row = result['items'][0]
    assert row['id'] == 'task' and row['due_at'] and row['completed_at'] is None
    assert not (await invoke(setup, 'list_tasks', {'date_field': 'completed_at',
        'starts_at': (AT - timedelta(days=1)).isoformat(), 'ends_at': (AT + timedelta(days=1)).isoformat()}))['items']


@pytest.mark.parametrize('provider', ['claude', 'openrouter'])
async def test_real_task_descriptor_survives_provider_request(setup, provider):
    from app.ai.chat_support import system_prompt
    from app.ai.models import ChatMessage, ProviderRequest
    from app.ai.providers import ClaudeAdapter, HttpResponse, OpenRouterAdapter
    from app.ai.secrets import AuthenticatedStreamCipher, SecretRef, SecretStore

    payloads = []
    class Transport:
        async def post(self, url, *, headers, json):
            payloads.append(json)
            return HttpResponse(200, {'content': [{'type': 'text', 'text': 'ok'}],
                'choices': [{'message': {'content': 'ok'}}], 'usage': {}})
    store = SecretStore(AuthenticatedStreamCipher(b'x' * 32))
    ref = SecretRef(provider, 'test/provider')
    store.put(ref, 'test-key')
    cls = ClaudeAdapter if provider == 'claude' else OpenRouterAdapter
    schema = next(s for s in setup.registry.schemas() if s['name'] == 'list_tasks')
    await cls(Transport(), store, ref, 'https://example.test').complete(ProviderRequest(
        'test-model', (ChatMessage('system', system_prompt('Asia/Almaty', tools=True)),
                       ChatMessage('user', 'Yesterday tasks')), tools=(schema,)))
    tool = payloads[0]['tools'][0]
    sent = tool['input_schema'] if provider == 'claude' else tool['function']['parameters']
    assert sent == schema['input_schema']
    assert sent['properties']['date_field']['anyOf'][0]['enum'] == ['due_at', 'created_at', 'completed_at']
    assert 'Current owner time:' in json.dumps(payloads[0])


@pytest.mark.parametrize('start,end,hours', [
    ('2026-03-08T00:00:00-05:00', '2026-03-09T00:00:00-04:00', 23),
    ('2026-11-01T00:00:00-04:00', '2026-11-02T00:00:00-05:00', 25),
])
async def test_task_period_dst_uses_instants_not_fixed_24_hours(setup, start, end, hours):
    lower, upper = datetime.fromisoformat(start), datetime.fromisoformat(end)
    assert (upper - lower).total_seconds() == hours * 3600
    setup.db.add_all([
        Task(id='dst-inside', owner_id='owner', title='DST', due_at=utc(upper) - timedelta(seconds=1)),
        Task(id='dst-outside', owner_id='owner', title='DST', due_at=utc(upper)),
    ])
    await setup.db.flush()
    result = await invoke(setup, 'list_tasks', {'query': 'DST', 'date_field': 'due_at', 'starts_at': start, 'ends_at': end})
    assert [row['id'] for row in result['items']] == ['dst-inside']


async def test_yesterday_task_turn_filters_old_records_and_returns_evidence(setup):
    from decimal import Decimal
    from uuid import uuid4

    from app.ai.chat_support import trusted_time_context
    from app.ai.models import ChatMessage, RoutingRequest, TaskKind, Usage
    from app.ai.turn import run_tool_turn

    setup.db.add_all([Task(id=f'old-{i}', owner_id='owner', title='Old task', due_at=AT) for i in range(55)])
    setup.db.add(Task(id='yesterday', owner_id='owner', title='Yesterday deadline',
                      due_at=datetime(2026, 11, 24, 12, tzinfo=UTC)))
    await setup.db.flush()
    requests = []
    class Service:
        async def complete(self, run_id, request, messages, **kwargs):
            requests.append(messages)
            assert {s['name'] for s in kwargs['tools']} == {'list_tasks'}
            if len(requests) == 1:
                assert '2026-11-24T00:00:00+05:00' in messages[0].content
                calls = ({'id': 'read-yesterday', 'name': 'list_tasks', 'input': {
                    'date_field': 'due_at', 'starts_at': '2026-11-24T00:00:00+05:00',
                    'ends_at': '2026-11-25T00:00:00+05:00'}},)
            else:
                calls = ()
                result = json.loads(messages[-1].content)
                assert messages[-1].untrusted and messages[-1].tool_call_id == 'read-yesterday'
                assert [row['id'] for row in result['items']] == ['yesterday']
                assert result['items'][0]['completed_at'] is None
                assert not result['truncated']
            return SimpleNamespace(provider=SimpleNamespace(value='claude'), model='test',
                response=SimpleNamespace(text='' if calls else 'Recorded deadline yesterday', tool_calls=calls),
                usage=SimpleNamespace(usage=Usage(), estimated_cost=Decimal(0)))
    result = await run_tool_turn(Service(), uuid4(), RoutingRequest(TaskKind.TOOL_ACTION),
        (ChatMessage('system', trusted_time_context('Asia/Almaty', at=datetime(2026, 11, 25, 11, 18, tzinfo=UTC))),
         ChatMessage('user', 'Менде кеше қандай задача болды?')),
        setup.registry, PermissionContext(actor='test', scopes=frozenset({'tasks.read'})),
        parse_call=lambda raw: ToolCall(raw['name'], raw['input'], raw['id']))
    assert result.steps == 2 and result.text == 'Recorded deadline yesterday'


@pytest.mark.parametrize("first, end, following, following_end", [
    ("2026-10-25T00:00-04:00", "2026-10-26T00:00-04:00",
     "2026-11-01T00:00-04:00", "2026-11-02T00:00-05:00"),
    ("2026-03-01T00:00-05:00", "2026-03-02T00:00-05:00",
     "2026-03-08T00:00-05:00", "2026-03-09T00:00-04:00"),
])
async def test_all_day_repeat_ends_at_local_midnight(setup, first, end, following, following_end):
    from app.ai.calendar_tools import register_free_time

    zone = "America/New_York"
    await invoke(setup, "create_event", {"title": "Sunday", "starts_at": first, "ends_at": end,
                                        "timezone": zone, "all_day": True, "rrule": "FREQ=WEEKLY;COUNT=2"})
    register_free_time(setup.registry, setup.db, "owner")
    boundary = datetime.fromisoformat(following_end).astimezone(UTC)
    upper = boundary + timedelta(hours=1)
    args = {"starts_at": following, "ends_at": upper.isoformat()}
    occurrence, = (await invoke(setup, "read_calendar", args))["items"]
    assert datetime.fromisoformat(occurrence["ends_at"]) == boundary
    free = await invoke(setup, "find_free_time", {**args, "duration_minutes": 30})
    assert free["intervals"] == [{"starts_at": boundary.isoformat(), "ends_at": upper.isoformat()}]


async def test_free_time_uses_complete_owner_projection_across_dst(setup, monkeypatch):
    from app.ai import calendar_tools

    calendar_tools.register_free_time(setup.registry, setup.db, 'owner')
    args = {'starts_at': '2026-11-01T00:00:00-04:00', 'ends_at': '2026-11-01T05:00:00-05:00',
            'duration_minutes': 30}

    async def free(**overrides):
        return await invoke(setup, 'find_free_time', args | overrides)

    def interval(start, end):
        return {'starts_at': f'2026-11-01T{start}:00:00+00:00', 'ends_at': f'2026-11-01T{end}:00:00+00:00'}

    assert (await free())['intervals'] == [interval('04', '10')]
    def event(start, end, owner='owner', **attrs):
        return CalendarEvent(owner_id=owner, title='Private meeting', starts_at=utc(datetime.fromisoformat(start)),
                             ends_at=utc(datetime.fromisoformat(end)), timezone='America/New_York', **attrs)

    setup.db.add_all([
        event('2026-10-31T01:00-04:00', '2026-10-31T02:00-04:00', rrule='FREQ=DAILY;COUNT=2'),
        event('2026-11-01T05:30Z', '2026-11-01T06:30Z'),
        event('2026-11-01T06:30Z', '2026-11-01T07:00Z', external_source='google_calendar:x', external_id='busy'),
        event('2026-11-01T07:00Z', '2026-11-01T10:00Z', external_source='google_calendar:x', external_id='free',
              external_metadata={'transparency': 'transparent'}),
        event('2026-11-01T03:00Z', '2026-11-01T11:00Z', deleted_at=AT),
        event('2026-11-01T03:00Z', '2026-11-01T11:00Z', owner='other'),
    ])
    await setup.db.flush()
    assert await free() == {'intervals': [interval('04', '05'), interval('07', '10')], 'timezone': 'UTC', 'truncated': False}
    assert await free(limit=1) == {'intervals': [interval('04', '05')], 'timezone': 'UTC', 'truncated': True}
    assert (await free(starts_at='2026-11-01T05:30Z', ends_at='2026-11-01T06:00Z'))['intervals'] == []
    assert (await free(duration_minutes=181))['intervals'] == []
    for overrides in ({'starts_at': 1793538000}, {'starts_at': '2026-11-01T00:00'}, {'duration_minutes': 0}, {'duration_minutes': True},
                      {'ends_at': '2027-01-01T00:00Z'}, {'ends_at': args['starts_at']}):
        with pytest.raises(ToolValidationError):
            await free(**overrides)
    with pytest.raises(PolicyDenied):
        await invoke(setup, 'find_free_time', args, context=PermissionContext(actor='owner', scopes=frozenset()))
    monkeypatch.setattr(calendar_tools, 'MAX_CALENDAR_RECORDS', 2)
    with pytest.raises(RuntimeError, match='CALENDAR_RANGE_LIMIT'):
        await free(limit=1)
