from __future__ import annotations

import argparse
import asyncio
import os

from app.ai.crypto import decrypt_secret, encrypt_secret
from app.core.db import SessionLocal
from app.core.models import AIProviderSecret, GmailCredential, GmailOAuthState
from app.domains.google_calendar_models import (
    GoogleCalendarConnection,
    GoogleCalendarCredential,
    GoogleCalendarOAuthState,
)
from sqlalchemy import select, text


async def rotate() -> int:
    old_key = os.environ.get("AELYS_PROVIDER_ENCRYPTION_KEY_OLD")
    new_key = os.environ.get("AELYS_PROVIDER_ENCRYPTION_KEY")
    if not old_key or len(old_key) < 32 or not new_key or len(new_key) < 32:
        raise SystemExit("set AELYS_PROVIDER_ENCRYPTION_KEY_OLD and new AELYS_PROVIDER_ENCRYPTION_KEY")
    if old_key == new_key:
        raise SystemExit("old and new provider encryption keys must differ")
    async with SessionLocal() as db:
        rows = list((await db.execute(select(AIProviderSecret))).scalars())
        for row in rows:
            plaintext = decrypt_secret(row.encrypted_value, old_key)
            row.encrypted_value = encrypt_secret(plaintext, new_key)
            row.key_version += 1
        gmail = list((await db.execute(select(GmailCredential))).scalars())
        for credential in gmail:
            credential.encrypted_tokens = encrypt_secret(decrypt_secret(credential.encrypted_tokens, old_key), new_key)
        oauth = list((await db.execute(select(GmailOAuthState))).scalars())
        for state in oauth:
            state.encrypted_verifier = encrypt_secret(decrypt_secret(state.encrypted_verifier, old_key), new_key)
        calendar_credentials = list((await db.execute(select(GoogleCalendarCredential))).scalars())
        for credential in calendar_credentials:
            credential.encrypted_tokens = encrypt_secret(decrypt_secret(credential.encrypted_tokens, old_key), new_key)
        calendar_states = list((await db.execute(select(GoogleCalendarOAuthState))).scalars())
        for state in calendar_states:
            state.encrypted_verifier = encrypt_secret(decrypt_secret(state.encrypted_verifier, old_key), new_key)
        calendar_sync = list((await db.execute(select(GoogleCalendarConnection).where(GoogleCalendarConnection.encrypted_sync_token.is_not(None)))).scalars())
        for connection in calendar_sync:
            connection.encrypted_sync_token = encrypt_secret(decrypt_secret(connection.encrypted_sync_token, old_key), new_key)
        # Raw SQL bypasses EncryptedText, which would try the configured new key
        # while the database still contains ciphertext encrypted with the old key.
        integrations = (await db.execute(text(
            "SELECT id, encrypted_token, encrypted_serper_api_key, instructions, status_text, owner_name "
            "FROM telegram_integrations"
        ))).mappings().all()
        for integration in integrations:
            serper_key = integration["encrypted_serper_api_key"]
            await db.execute(text(
                "UPDATE telegram_integrations SET encrypted_token = :token, encrypted_serper_api_key = :serper_key, "
                "instructions = :instructions, status_text = :status_text, "
                "owner_name = :owner_name WHERE id = :id"
            ), {
                "id": integration["id"],
                "token": (encrypt_secret(decrypt_secret(integration["encrypted_token"], old_key), new_key)
                          if integration["encrypted_token"] is not None else None),
                "serper_key": encrypt_secret(decrypt_secret(serper_key, old_key), new_key) if serper_key is not None else None,
                "instructions": encrypt_secret(decrypt_secret(integration["instructions"], old_key), new_key),
                "status_text": (encrypt_secret(decrypt_secret(integration["status_text"], old_key), new_key)
                                if integration["status_text"] is not None else None),
                "owner_name": (encrypt_secret(decrypt_secret(integration["owner_name"], old_key), new_key)
                               if integration["owner_name"] is not None else None),
            })
        messages = (await db.execute(text(
            "SELECT id, chat_title, text, draft_text, owner_note, media_metadata FROM telegram_business_messages"
        ))).mappings().all()
        for message in messages:
            await db.execute(text(
                "UPDATE telegram_business_messages SET chat_title = :chat_title, "
                "text = :message_text, draft_text = :draft_text, owner_note = :owner_note, media_metadata = :media WHERE id = :id"
            ), {
                "id": message["id"],
                "media": encrypt_secret(decrypt_secret(message["media_metadata"], old_key), new_key) if message["media_metadata"] is not None else None,
                "owner_note": (encrypt_secret(decrypt_secret(message["owner_note"], old_key), new_key)
                               if message["owner_note"] is not None else None),
                "chat_title": encrypt_secret(decrypt_secret(message["chat_title"], old_key), new_key),
                "message_text": encrypt_secret(decrypt_secret(message["text"], old_key), new_key),
                "draft_text": (encrypt_secret(decrypt_secret(message["draft_text"], old_key), new_key)
                               if message["draft_text"] is not None else None),
            })
        jobs = (await db.execute(text("SELECT id, text, quote, media_metadata FROM telegram_personal_jobs"))).mappings().all()
        for job in jobs:
            await db.execute(text("UPDATE telegram_personal_jobs SET text=:body, quote=:quote, media_metadata=:media WHERE id=:id"), {
                'id': job['id'], 'body': encrypt_secret(decrypt_secret(job['text'], old_key), new_key),
                'quote': encrypt_secret(decrypt_secret(job['quote'], old_key), new_key) if job['quote'] is not None else None,
                'media': encrypt_secret(decrypt_secret(job['media_metadata'], old_key), new_key) if job['media_metadata'] is not None else None,
            })
        commands = (await db.execute(text(
            "SELECT id, query, quote, answer FROM telegram_business_commands"
        ))).mappings().all()
        for command in commands:
            await db.execute(text(
                "UPDATE telegram_business_commands SET query = :query, quote = :quote, answer = :answer WHERE id = :id"
            ), {
                "id": command["id"],
                "query": encrypt_secret(decrypt_secret(command["query"], old_key), new_key),
                "quote": (encrypt_secret(decrypt_secret(command["quote"], old_key), new_key)
                          if command["quote"] is not None else None),
                "answer": (encrypt_secret(decrypt_secret(command["answer"], old_key), new_key)
                           if command["answer"] is not None else None),
            })
        # Memory uses EncryptedText too. Never instantiate its ORM model under
        # the new configured key before old ciphertext has been re-encrypted.
        facts = (await db.execute(text("SELECT id, text FROM owner_memory_facts"))).mappings().all()
        for fact in facts:
            await db.execute(text("UPDATE owner_memory_facts SET text=:body WHERE id=:id"), {
                'id': fact['id'], 'body': encrypt_secret(decrypt_secret(fact['text'], old_key), new_key),
            })
        group_messages = (await db.execute(text(
            "SELECT group_id, message_id, sender_name, body, media_metadata FROM telegram_group_messages "
            "ORDER BY group_id, message_id"
        ))).mappings().all()
        for message in group_messages:
            media = message["media_metadata"]
            await db.execute(text(
                "UPDATE telegram_group_messages SET sender_name = :sender_name, "
                "body = :body, media_metadata = :media "
                "WHERE group_id = :group_id AND message_id = :message_id"
            ), {
                "group_id": message["group_id"],
                "message_id": message["message_id"],
                "sender_name": encrypt_secret(decrypt_secret(message["sender_name"], old_key), new_key),
                "body": encrypt_secret(decrypt_secret(message["body"], old_key), new_key),
                "media": encrypt_secret(decrypt_secret(media, old_key), new_key) if media is not None else None,
            })
        await db.commit()
    return sum(map(len, (
        calendar_credentials, calendar_states, calendar_sync, facts, jobs, rows, gmail, oauth,
        integrations, messages, commands, group_messages,
    )))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Re-encrypt Aelys provider, Gmail, Telegram and memory data with a new key")
    parser.parse_args()
    print(f"rotated {asyncio.run(rotate())} encrypted records")
