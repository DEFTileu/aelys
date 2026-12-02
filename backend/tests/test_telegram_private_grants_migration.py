import sqlalchemy as sa
from app.core.models import AIConversation, User
from app.integrations.telegram_models import TelegramIntegration, TelegramPersonalJob
from sqlalchemy.orm import Session
from test_clean_migrations import run_alembic


def test_legacy_defaults_apply_only_to_unconfigured_private_conversations(tmp_path):
    filename = tmp_path / 'private.db'
    url = f'sqlite+aiosqlite:///{filename}'
    run_alembic(url, 'upgrade', 'head')
    run_alembic(url, 'downgrade', '0061_chat_recall')
    engine = sa.create_engine(f'sqlite:///{filename}')
    try:
        with Session(engine) as db:
            db.add(User(id='owner'))
            db.flush()
            for name, scope in [('legacy', {}), ('revoked', {'scopes': []}), ('ordinary', {})]:
                db.add(AIConversation(id=name, owner_id='owner', title='Telegram assistant', tool_scope_json=scope))
            db.flush()
            db.add(TelegramIntegration(id='integration', owner_id='owner', bot_id=1, bot_username='test_bot',
                                       bot_name='Test', business_capable=True, personal_conversation_id='legacy'))
            db.flush()
            db.execute(sa.text("""INSERT INTO telegram_personal_jobs
                (id, owner_id, integration_id, telegram_update_id, text, state, version, created_at, updated_at, conversation_id)
                VALUES ('job', 'owner', 'integration', 1, 'synthetic', 'queued', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'revoked')"""))
            db.commit()
        run_alembic(url, 'upgrade', '0062_telegram_job_recipient')
        with Session(engine) as db:
            assert set(db.get(AIConversation, 'legacy').tool_scope_json['scopes']) == {
                'tasks.read', 'calendar.read', 'notes.read', 'chat_history.read', 'web.search'}
            assert db.get(AIConversation, 'revoked').tool_scope_json == {'scopes': []}
            assert db.get(AIConversation, 'ordinary').tool_scope_json == {}
            assert db.scalar(sa.select(TelegramPersonalJob.recipient_telegram_id)) is None
    finally:
        engine.dispose()
