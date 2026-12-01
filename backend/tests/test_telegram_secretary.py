import json

import pytest
from app.integrations.telegram_secretary import (
    SYSTEM_PROMPT,
    validate_reply_audience,
)


@pytest.mark.parametrize(
    ("text", "owner_name"),
    [
        ("Tileuzhan, please check this.", "Tileuzhan K."),
        ("Tileuzhan!", "Tileuzhan K."),
        ("Тилеужан, проверь коммит.", "Тилеужан K."),
        (
            "Тілеужан, қарап берші.",
            "Tileuzhan 🏂 Sairanbek Middle Developer",
        ),
        (
            "Tileuzhan, please check this.",
            "Тілеужан 🏂 Sairanbek Middle Developer",
        ),
    ],
)
def test_rejects_opening_vocative_to_owner(text, owner_name):
    with pytest.raises(ValueError):
        validate_reply_audience(text, owner_name)


@pytest.mark.parametrize(
    "text",
    [
        "The file is for Tileuzhan, and I will send it here.",
        "Я говорил с Tileuzhan вчера.",
        "Я говорил с Тілеужан вчера.",
        "Здравствуйте! Я проверю это сам.",
        "Тилеужанның файлын көрдім.",
    ],
)
def test_allows_non_address_mentions_and_first_person_replies(text):
    validate_reply_audience(text, "Tileuzhan K.")


@pytest.mark.parametrize(
    "text",
    [
        "Я его секретарь, сейчас уточню.",
        "I am his secretary and will pass it on.",
        "Сообщение передам владельцу.",
        "Хабарламаңызды иесіне жеткіземін.",
    ],
)
def test_rejects_obvious_intermediary_voice(text):
    with pytest.raises(ValueError):
        validate_reply_audience(text, "Tileuzhan K.")


def test_empty_text_or_unknown_owner_name_does_not_guess_identity():
    validate_reply_audience(None, "Tileuzhan K.")
    validate_reply_audience("Hello, how can I help?", None)
    validate_reply_audience("Unknown name, I will reply.", None)


def test_prompt_output_schema_matches_telegram_decision_contract():
    schema_line = SYSTEM_PROMPT.split("OUTPUT_SCHEMA (JSON Schema):\n", 1)[1].splitlines()[0]
    schema = json.loads(schema_line)
    assert schema["properties"]["action"]["enum"] == [
        "reply",
        "no_reply",
        "handoff",
    ]
    assert schema["properties"]["text"]["type"] == ["string", "null"]
    assert schema["properties"]["owner_note"]["type"] == ["string", "null"]
    assert schema["properties"]["sticker"]["type"] == ["integer", "null"]
    assert "sticker" not in schema["required"]
    assert schema["additionalProperties"] is False
