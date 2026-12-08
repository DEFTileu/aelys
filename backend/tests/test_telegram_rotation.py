from datetime import UTC, datetime

import pytest
from app.ai.crypto import decrypt_secret, encrypt_secret
from app.core.config import get_settings
from app.core.db import Base
from app.core.models import (
    AIConversation,
    AIProviderSecret,
    GmailCredential,
    GmailOAuthState,
    User,
)
from app.integrations.telegram_models import (
    TelegramBusinessConnection,
    TelegramBusinessMessage,
    TelegramGroup,
    TelegramGroupMessage,
    TelegramIntegration,
)
from cryptography.exceptions import InvalidTag
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from scripts import rotate_provider_secrets

OLD_KEY = "old-test-provider-key-0123456789abcdef"
NEW_KEY = "new-test-provider-key-0123456789abcdef"
GROUP_PHOTO = '{"v":1,"kind":"photo","file_id":"private-group-photo","width":40,"height":30,"file_size":32}'


@pytest.fixture
async def rotation_db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'rotation.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(rotate_provider_secrets, "SessionLocal", sessions)
    monkeypatch.setenv("AELYS_PROVIDER_ENCRYPTION_KEY_OLD", OLD_KEY)
    monkeypatch.setenv("AELYS_PROVIDER_ENCRYPTION_KEY", OLD_KEY)
    get_settings.cache_clear()
    now = datetime.now(UTC)
    async with sessions() as db:
        db.add_all([User(id="user"), User(id="user-2")])
        db.add(AIProviderSecret(provider_id="provider", owner_id="user", key_version=1,
                                encrypted_value=encrypt_secret("provider secret", OLD_KEY)))
        db.add(GmailCredential(account_id="account", encrypted_tokens=encrypt_secret("gmail token", OLD_KEY)))
        db.add(GmailOAuthState(state_hash="state", owner_id="user", session_id="session",
                               encrypted_verifier=encrypt_secret("oauth verifier", OLD_KEY), expires_at=now))
        db.add(TelegramIntegration(id="integration", owner_id="user", bot_id=1, bot_username="bot",
                                   bot_name="Bot", business_capable=True, instructions="private instruction", status_text="private status",
                                   encrypted_token=encrypt_secret("telegram token", OLD_KEY),
                                   encrypted_serper_api_key=encrypt_secret("serper test value", OLD_KEY)))
        db.add(TelegramIntegration(id="no-token", owner_id="user-2", bot_id=2, bot_username="bot2",
                                   bot_name="Bot 2", business_capable=False, instructions="", encrypted_token=None))
        db.add(TelegramBusinessConnection(id="connection", integration_id="integration", owner_id="user",
                                          telegram_user_id=1, user_chat_id=2, enabled=True,
                                          connected_at=now, updated_at=now))
        db.add(TelegramBusinessMessage(id="message", owner_id="user", integration_id="integration",
                                       business_connection_id="connection", chat_id=2, telegram_message_id=3,
                                       sent_at=now, chat_title="private title", text="private message",
                                       draft_text="private draft", owner_note="private owner note"))
        db.add(TelegramBusinessMessage(id="empty-draft", owner_id="user", integration_id="integration",
                                       business_connection_id="connection", chat_id=2, telegram_message_id=4,
                                       sent_at=now, chat_title="", text="", draft_text=None))
        db.add_all([
            AIConversation(id="group-conversation", owner_id="user"),
            TelegramGroup(id="group-a", integration_id="integration", chat_id=-1001, conversation_id="group-conversation"),
            TelegramGroup(id="group-b", integration_id="integration", chat_id=-1002, conversation_id="group-conversation"),
        ])
        await db.flush()
        await db.execute(text(
            "INSERT INTO telegram_group_messages "
            "(group_id, message_id, thread_id, sender_name, body, sent_at, reply_state, media_kind, media_metadata) "
            "VALUES (:group, 7, 0, :sender, :body, :sent_at, 'none', :kind, :media)"
        ), [
            {"group": "group-a", "sender": encrypt_secret("Photo sender", OLD_KEY),
             "body": encrypt_secret("Photo caption", OLD_KEY), "sent_at": now.isoformat(),
             "kind": "photo", "media": encrypt_secret(GROUP_PHOTO, OLD_KEY)},
            {"group": "group-b", "sender": encrypt_secret("Text sender", OLD_KEY),
             "body": encrypt_secret("Text only", OLD_KEY), "sent_at": now.isoformat(), "kind": None, "media": None},
        ])
        await db.commit()
    monkeypatch.setenv("AELYS_PROVIDER_ENCRYPTION_KEY", NEW_KEY)
    get_settings.cache_clear()
    yield sessions
    await engine.dispose()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_rotates_all_encrypted_records_with_new_configured_key(rotation_db):
    assert await rotate_provider_secrets.rotate() == 9
    async with rotation_db() as db:
        integration = (await db.execute(text(
            "SELECT encrypted_token, encrypted_serper_api_key, instructions, status_text "
            "FROM telegram_integrations WHERE id = 'integration'"))).mappings().one()
        message = (await db.execute(text(
            "SELECT chat_title, text, draft_text, owner_note FROM telegram_business_messages WHERE id = 'message'"))).mappings().one()
        expected = {"encrypted_token": "telegram token", "encrypted_serper_api_key": "serper test value", "instructions": "private instruction",
                    "chat_title": "private title", "text": "private message", "draft_text": "private draft", "status_text": "private status", "owner_note": "private owner note"}
        for row in (integration, message):
            for field, ciphertext in row.items():
                assert decrypt_secret(ciphertext, NEW_KEY) == expected[field]
                with pytest.raises(InvalidTag):
                    decrypt_secret(ciphertext, OLD_KEY)
        assert (await db.execute(text(
            "SELECT encrypted_token, encrypted_serper_api_key FROM telegram_integrations WHERE id = 'no-token'"
        ))).one() == (None, None)
        assert (await db.execute(text("SELECT draft_text FROM telegram_business_messages WHERE id = 'empty-draft'"))).scalar_one() is None
        model = await db.get(TelegramBusinessMessage, "message")
        assert (model.chat_title, model.text, model.draft_text) == ("private title", "private message", "private draft")
        assert (await db.get(TelegramIntegration, "integration")).instructions == "private instruction"
        provider = (await db.execute(select(AIProviderSecret))).scalar_one()
        assert provider.key_version == 2
        for ciphertext, expected_text in [(provider.encrypted_value, "provider secret"),
                ((await db.get(GmailCredential, "account")).encrypted_tokens, "gmail token"),
                ((await db.get(GmailOAuthState, "state")).encrypted_verifier, "oauth verifier")]:
            assert decrypt_secret(ciphertext, NEW_KEY) == expected_text
            with pytest.raises(InvalidTag):
                decrypt_secret(ciphertext, OLD_KEY)


@pytest.mark.asyncio
async def test_failure_rolls_back_all_rotations(rotation_db):
    query = text(
        "SELECT encrypted_token, encrypted_serper_api_key, instructions, status_text "
        "FROM telegram_integrations WHERE id = 'integration'"
    )
    async with rotation_db() as db:
        await db.execute(text("UPDATE telegram_business_messages SET text = :bad WHERE id = 'message'"),
                         {"bad": encrypt_secret("wrong key", NEW_KEY)})
        await db.commit()
        before = (await db.execute(query)).one()
    with pytest.raises(InvalidTag):
        await rotate_provider_secrets.rotate()
    async with rotation_db() as db:
        after = (await db.execute(query)).one()
        assert before == after
        provider = (await db.execute(select(AIProviderSecret))).scalar_one()
        assert provider.key_version == 1
        assert decrypt_secret(provider.encrypted_value, OLD_KEY) == "provider secret"
        assert decrypt_secret((await db.get(GmailCredential, "account")).encrypted_tokens, OLD_KEY) == "gmail token"
        assert decrypt_secret((await db.get(GmailOAuthState, "state")).encrypted_verifier, OLD_KEY) == "oauth verifier"


async def test_rotates_pending_personal_text_and_quote(rotation_db):
    async with rotation_db() as db:
        await db.execute(text('INSERT INTO telegram_personal_jobs '
            '(id,owner_id,integration_id,telegram_update_id,text,quote,media_metadata,state,version,created_at,updated_at,recovery_notice_sent) '
            'VALUES (:id,:owner,:integration,1,:body,:quote,:media,:state,1,:at,:at,false)'),
            {'id':'pending','owner':'user','integration':'integration','body':encrypt_secret('private owner request',OLD_KEY),
             'quote':encrypt_secret('untrusted quote',OLD_KEY),'media':encrypt_secret('{"file_id":"private-file"}',OLD_KEY),'state':'queued','at':datetime.now(UTC).isoformat()})
        await db.commit()
    assert await rotate_provider_secrets.rotate()==10
    from app.integrations.telegram_models import TelegramPersonalJob
    async with rotation_db() as db:
        job=await db.get(TelegramPersonalJob,'pending')
        assert (job.text,job.quote)==('private owner request','untrusted quote')
        assert job.media_metadata=='{"file_id":"private-file"}'
        raw=(await db.execute(text("SELECT text,quote,media_metadata FROM telegram_personal_jobs WHERE id='pending'"))).one()
        for value in raw:
            with pytest.raises(InvalidTag):decrypt_secret(value,OLD_KEY)


async def test_rotates_separate_google_tokens_sync_cursor_and_pending_state(rotation_db):
    from app.domains.google_calendar_models import (
        GoogleCalendarConnection,
        GoogleCalendarCredential,
        GoogleCalendarOAuthState,
    )
    async with rotation_db() as db:
        db.add(GoogleCalendarConnection(id='calendar',owner_id='user',encrypted_sync_token=encrypt_secret('sync-token',OLD_KEY)))
        await db.flush()
        db.add(GoogleCalendarCredential(connection_id='calendar',encrypted_tokens=encrypt_secret('calendar-tokens',OLD_KEY)))
        db.add(GoogleCalendarOAuthState(state_hash='calendar-state',owner_id='user',session_id='session',encrypted_verifier=encrypt_secret('calendar-verifier',OLD_KEY),expires_at=datetime.now(UTC)))
        await db.commit()
    assert await rotate_provider_secrets.rotate()==12
    async with rotation_db() as db:
        connection=await db.get(GoogleCalendarConnection,'calendar')
        credential=await db.get(GoogleCalendarCredential,'calendar')
        state=await db.get(GoogleCalendarOAuthState,'calendar-state')
        for encrypted,plain in [(connection.encrypted_sync_token,'sync-token'),(credential.encrypted_tokens,'calendar-tokens'),(state.encrypted_verifier,'calendar-verifier')]:
            assert decrypt_secret(encrypted,NEW_KEY)==plain
            with pytest.raises(InvalidTag):decrypt_secret(encrypted,OLD_KEY)


async def test_rotates_business_media_metadata_without_storing_file_bytes(rotation_db):
    body='{"kind":"voice","file_id":"private-business-file","file_size":32}'
    async with rotation_db() as db:
        await db.execute(text('UPDATE telegram_business_messages SET media_metadata=:body WHERE id=:id'),
            {'body':encrypt_secret(body,OLD_KEY),'id':'message'})
        await db.commit()
    assert await rotate_provider_secrets.rotate()==9
    async with rotation_db() as db:
        raw=(await db.execute(text("SELECT media_metadata FROM telegram_business_messages WHERE id='message'"))).scalar_one()
        assert decrypt_secret(raw,NEW_KEY)==body
        with pytest.raises(InvalidTag):decrypt_secret(raw,OLD_KEY)


async def test_rotates_group_messages_by_composite_key_and_preserves_null(rotation_db):
    assert await rotate_provider_secrets.rotate() == 9
    async with rotation_db() as db:
        rows = (await db.execute(text(
            "SELECT sender_name, body, media_metadata FROM telegram_group_messages ORDER BY group_id"
        ))).all()
        for row, expected in zip(rows, [
            ("Photo sender", "Photo caption", GROUP_PHOTO), ("Text sender", "Text only", None),
        ], strict=True):
            for ciphertext, plaintext in zip(row, expected, strict=True):
                if plaintext is None:
                    assert ciphertext is None
                else:
                    assert decrypt_secret(ciphertext, NEW_KEY) == plaintext
                    with pytest.raises(InvalidTag):
                        decrypt_secret(ciphertext, OLD_KEY)
        archived = await db.get(TelegramGroupMessage, ("group-a", 7))
        assert (archived.media_kind, archived.media_metadata, archived.content_revision) == ("photo", GROUP_PHOTO, 1)


async def test_bad_group_photo_ciphertext_rolls_back_all_rotations(rotation_db):
    query = text("SELECT sender_name, body, media_metadata FROM telegram_group_messages ORDER BY group_id")
    async with rotation_db() as db:
        await db.execute(text("UPDATE telegram_group_messages SET media_metadata = :bad WHERE group_id = 'group-b'"),
                         {"bad": encrypt_secret("wrong key", NEW_KEY)})
        await db.commit()
        before = (await db.execute(query)).all()
    with pytest.raises(InvalidTag):
        await rotate_provider_secrets.rotate()
    async with rotation_db() as db:
        assert (await db.execute(query)).all() == before
        provider = (await db.execute(select(AIProviderSecret))).scalar_one()
        assert provider.key_version == 1
        assert decrypt_secret(provider.encrypted_value, OLD_KEY) == "provider secret"
