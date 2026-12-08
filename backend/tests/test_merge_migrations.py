"""Verify fresh and existing SQLite databases cross the migration merge."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]
MERGE = "0028_merge_personal_desktop"
_config = Config(str(ROOT / "alembic.ini"))
_config.set_main_option("script_location", str(ROOT / "alembic"))
HEAD = ScriptDirectory.from_config(_config).get_current_head()
PERSONAL = "0025_telegram_personal"
DESKTOP = "0027_note_pinned_mail_read"


def alembic(database: Path, *args: str) -> None:
    env = os.environ | {
        "AELYS_DATABASE_URL": f"sqlite+aiosqlite:///{database}",
        "AELYS_SECRET_KEY": "migration-test-key-" * 3,
        "PYTHONPATH": str(ROOT),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                   check=True, capture_output=True, text=True)


def columns(engine: sa.Engine, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(engine).get_columns(table)}


def test_fresh_database_has_one_head_and_no_schema_drift(tmp_path: Path) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    assert ScriptDirectory.from_config(config).get_heads() == [HEAD]
    assert set(ScriptDirectory.from_config(config).get_revision(MERGE).down_revision) == {PERSONAL, DESKTOP}
    database = tmp_path / "fresh.db"
    alembic(database, "upgrade", "head")
    alembic(database, "check")
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == [HEAD]
    finally:
        engine.dispose()


def test_telegram_group_media_round_trip_preserves_existing_message(tmp_path: Path) -> None:
    from app.ai.crypto import encrypt_secret
    from app.core.models import AIConversation, User
    from app.integrations.telegram_models import TelegramGroup, TelegramIntegration

    previous = "0070_telegram_trace_origin"
    revision = "0071_telegram_group_media"
    table = "telegram_group_messages"
    added = {"media_kind", "media_metadata", "content_revision", "sender_telegram_id", "prompt_message_id"}
    database = tmp_path / "telegram.db"
    alembic(database, "upgrade", previous)
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        legacy_body = encrypt_secret("retained message")
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
            # Revision 0001 bootstraps some tables from live metadata. Recreate
            # the pre-0071 integration schema found on deployed databases.
            integration_columns = sa.inspect(connection).get_columns("telegram_integrations")
            if any(column["name"] == "encrypted_serper_api_key" for column in integration_columns):
                connection.exec_driver_sql("ALTER TABLE telegram_integrations DROP COLUMN encrypted_serper_api_key")
            connection.execute(User.__table__.insert().values(id="owner"))
            connection.execute(AIConversation.__table__.insert().values(id="conversation", owner_id="owner"))
            connection.execute(TelegramIntegration.__table__.insert().values(
                id="integration", owner_id="owner", bot_id=123, bot_username="bot",
                bot_name="Bot", business_capable=False,
            ))
            connection.execute(TelegramGroup.__table__.insert().values(
                id="group", integration_id="integration", chat_id=-100123, conversation_id="conversation",
            ))
            connection.execute(
                sa.text(
                    "INSERT INTO telegram_group_messages"
                    " (group_id, message_id, thread_id, sender_name, body, sent_at, reply_state)"
                    " VALUES ('group', 42, 10, :sender, :body, :sent_at, 'queued')"
                ),
                {"sender": encrypt_secret("retained sender"), "body": legacy_body, "sent_at": "2026-12-05 00:00:00"},
            )
            original = connection.execute(sa.text(
                "SELECT group_id, message_id, thread_id, sender_name, body, sent_at, reply_state"
                " FROM telegram_group_messages"
            )).one()

        for _ in range(2):
            alembic(database, "upgrade", revision)
            assert added <= columns(engine, table)
            assert "encrypted_serper_api_key" in columns(engine, "telegram_integrations")
            with engine.begin() as connection:
                assert connection.execute(sa.text(
                    "SELECT encrypted_serper_api_key FROM telegram_integrations WHERE id = 'integration'"
                )).one() == (None,)
                connection.execute(sa.text(
                    "UPDATE telegram_integrations SET encrypted_serper_api_key = :key WHERE id = 'integration'"
                ), {"key": encrypt_secret("migration test value")})
                assert connection.execute(sa.text(
                    "SELECT media_kind, media_metadata, content_revision, sender_telegram_id, prompt_message_id"
                    " FROM telegram_group_messages"
                )).one() == (None, None, 1, None, None)
                connection.execute(sa.text(
                    "UPDATE telegram_group_messages SET media_kind = 'photo', media_metadata = :metadata,"
                    " content_revision = 2, sender_telegram_id = 1099511627776, prompt_message_id = 1099511627777"
                ), {"metadata": encrypt_secret("metadata")})
            alembic(database, "downgrade", previous)
            assert not added & columns(engine, table)
            assert "encrypted_serper_api_key" not in columns(engine, "telegram_integrations")
            with engine.connect() as connection:
                assert connection.execute(sa.text(
                    "SELECT group_id, message_id, thread_id, sender_name, body, sent_at, reply_state"
                    " FROM telegram_group_messages"
                )).one() == original
                assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        alembic(database, "upgrade", "head")
        alembic(database, "check")
    finally:
        engine.dispose()


@pytest.mark.parametrize("branch", [PERSONAL, DESKTOP])
def test_upgrade_from_each_branch_preserves_existing_data(tmp_path: Path, branch: str) -> None:
    database = tmp_path / "branch.db"
    alembic(database, "upgrade", "head")
    # 0001 creates current metadata, so rewind the actual migrations to obtain
    # historical branch schemas instead of stamping a fresh current schema.
    alembic(database, "downgrade", "0024_device_pairing")
    alembic(database, "upgrade", branch)
    engine = sa.create_engine(f"sqlite:///{database}", poolclass=sa.pool.NullPool)
    try:
        telegram_columns = columns(engine, "telegram_integrations")
        focus_columns = columns(engine, "focus_sessions")
        if branch == PERSONAL:
            assert "timezone" in telegram_columns
            assert "paused_seconds" not in focus_columns
            assert "pinned" not in columns(engine, "notes")
        else:
            assert "timezone" not in telegram_columns
            assert "paused_seconds" in focus_columns
            assert "pinned" in columns(engine, "notes")
        with engine.begin() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == [branch]
            connection.execute(sa.text("INSERT INTO users (id, created_at, settings_json) VALUES ('owner', CURRENT_TIMESTAMP, '{}')"))
            connection.execute(sa.text("""INSERT INTO telegram_integrations
                (id, owner_id, bot_id, bot_username, bot_name, business_capable, enabled, auto_reply,
                 instructions, last_update_id, version, created_at, updated_at)
                VALUES ('integration', 'owner', 1, 'bot', 'Bot', 1, 1, 0,
                        'encrypted-instructions', 42, 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"""))
            connection.execute(sa.text("""INSERT INTO focus_sessions
                (id, owner_id, version, created_at, updated_at, started_at, elapsed_seconds, mode, status)
                VALUES ('focus', 'owner', 4, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                        '2026-10-31 12:00:00', 125, 'pomodoro', 'active')"""))
            if branch == PERSONAL:
                connection.execute(sa.text("UPDATE telegram_integrations SET timezone='Asia/Almaty', digest_time='09:15', reply_delay_seconds=37"))
            else:
                connection.execute(sa.text("UPDATE focus_sessions SET status='paused', paused_at='2026-10-31 12:05:00', paused_seconds=25"))
        alembic(database, "upgrade", "head")
        alembic(database, "check")
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == [HEAD]
            telegram = connection.execute(sa.text("SELECT instructions, last_update_id, version, timezone, digest_time, reply_delay_seconds FROM telegram_integrations WHERE id='integration'")).one()
            focus = connection.execute(sa.text("SELECT version, started_at, elapsed_seconds, status, paused_at, paused_seconds FROM focus_sessions WHERE id='focus'")).one()
            expected_telegram = ("Asia/Almaty", "09:15", 37) if branch == PERSONAL else ("UTC", None, 90)
            expected_focus = ("active", None, 0) if branch == PERSONAL else ("paused", "2026-10-31 12:05:00", 25)
            assert tuple(telegram) == ("encrypted-instructions", 42, 3, *expected_telegram)
            assert tuple(focus) == (4, "2026-10-31 12:00:00", 125, *expected_focus)
        assert "pinned" in columns(engine, "notes")
        assert "is_read" in columns(engine, "mail_messages")
        assert "events" in columns(engine, "agent_session_index")
    finally:
        engine.dispose()


@pytest.mark.parametrize(("branch", "existing_table", "missing_table"), [
    ("0067_telegram_groups", "telegram_groups", "owner_alarms"),
    ("0064_agent_delivery", "owner_alarms", "telegram_groups"),
])
def test_personal_agent_merge_preserves_both_upgrade_paths(tmp_path, branch, existing_table, missing_table):
    database = tmp_path / "agent-merge.db"
    alembic(database, "upgrade", "head")
    alembic(database, "downgrade", "0060_companion_weather")
    alembic(database, "upgrade", branch)
    engine = sa.create_engine(f"sqlite:///{database}", poolclass=sa.pool.NullPool)
    try:
        assert sa.inspect(engine).has_table(existing_table)
        assert not sa.inspect(engine).has_table(missing_table)
        with engine.begin() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == branch
            connection.execute(sa.text("INSERT INTO users (id, created_at, settings_json) "
                                       "VALUES ('existing-owner', CURRENT_TIMESTAMP, '{}')"))
        alembic(database, "upgrade", "head")
        alembic(database, "check")
        assert sa.inspect(engine).has_table(existing_table)
        assert sa.inspect(engine).has_table(missing_table)
        with engine.connect() as connection:
            assert connection.scalars(sa.text("SELECT version_num FROM alembic_version")).all() == [HEAD]
            assert connection.scalar(sa.text("SELECT id FROM users WHERE id='existing-owner'")) == "existing-owner"
    finally:
        engine.dispose()
