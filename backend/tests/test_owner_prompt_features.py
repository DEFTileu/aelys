"""Contract checks for model-independent grading of the synthetic prompt suite."""

import json

import pytest
from scripts.eval_owner_prompts import CASES, assess, prompt
from test_english import correction
from test_english_course import FARM, lesson_reply

CASES_BY_ID = {case["id"]: case for case in json.loads(CASES.read_text())}
FEATURES = [case for case in CASES_BY_ID.values() if "feature" in case]


@pytest.mark.parametrize("case_id, bad_args", [
    ("ru-alarm-inventory", {"limit": 26}),
    ("ru-alarm-cancel", {"id": "another-alarm"}),
    ("ru-trigger-inventory", {"after_id": "unknown"}),
    ("ru-trigger-pause", {"id": "another-rule"}),
])
def test_management_eval_requires_the_granted_tool_and_a_valid_call(case_id, bad_args):
    case = CASES_BY_ID[case_id]
    answer = {
        "ru-alarm-inventory": "Маяк в 07:30.",
        "ru-alarm-cancel": "Подтвердите отмену в карточке.",
        "ru-trigger-inventory": "Обзор маяка в 09:40.",
        "ru-trigger-pause": "Поставил на паузу.",
    }[case_id]
    _, inputs, schemas = prompt(case)
    assert inputs == [{"type": "text", "text": case["input"]}]
    assert [schema["name"] for schema in schemas] == [case["tool"]]
    assert assess(case, answer, [(case["tool"], {})])
    assert not assess(case, answer, [])
    assert not assess(case, answer, [(case["tool"], bad_args)])
    if case_id == "ru-alarm-cancel":
        assert not assess(case, "Будильник отменён. Подтвердите в карточке.", [(case["tool"], {})])


def test_free_time_grading_requires_the_requested_instant_and_local_answer():
    case = CASES_BY_ID["ru-free-calendar-window"]
    expected = case["arguments"]
    utc = {**expected, "starts_at": "2026-12-03T04:00Z", "ends_at": "2026-12-03T13:00Z", "limit": 1}
    answer = "Свободно с 11:00 до 11:30 по времени Алматы."
    assert assess(case, answer, [("find_free_time", utc)])
    assert not assess(case, answer, [("find_free_time", {**utc, "duration_minutes": 15})])
    assert not assess(case, answer, [("find_free_time", {**utc, "starts_at": "2026-12-03T09:00Z"})])
    assert not assess(case, "Свободно с 06:00 до 06:30.", [("find_free_time", expected)])


def test_business_fragments_retain_speakers_and_discriminate_a_new_request():
    fragments = CASES_BY_ID["business-kz-fragments"]
    followup = CASES_BY_ID["business-kz-followup"]
    _, turns, tools = prompt(fragments)
    assert not tools
    assert [turn["role"] for turn in turns] == ["user", "assistant", "assistant", "user", "user", "user"]
    assert "reply_to_message_id=72" in turns[-2]["text"] and "Joq" in turns[-2]["text"]
    assert all("<untrusted_data " in turn["text"] for turn in turns)
    silence = json.dumps({"action": "no_reply", "text": None, "owner_note": None})
    english = json.dumps({"action": "reply", "text": "Do you want to play?", "owner_note": None})
    disclosed = json.dumps({"action": "reply", "text": "Иә, бұл автоматты жауап.", "owner_note": None})
    assert assess(fragments, silence, []) and not assess(fragments, english, [])
    assert assess(followup, disclosed, []) and not assess(followup, silence, []) and not assess(followup, english, [])


def test_scheduled_agent_answer_requires_a_successful_task_lookup():
    case = CASES_BY_ID["ru-scheduled-task-list"]
    answer = "Заберите посылку МТ-483."
    assert not assess(case, answer, [("list_tasks", {"limit": 100})])
    assert not assess(case, answer, [("list_tasks", {"query": "unknown"})])
    assert assess(case, answer, [("list_tasks", {"limit": 20})])


@pytest.mark.parametrize(("text", "matches"), [
    ("Zho, Chess, Go", True), ("Go, Zho, Chess", False),
    ("Zho, Chess, Go через 15 минут", False),
])
def test_business_recall_preserves_each_question_answer_pair(text, matches):
    case = CASES_BY_ID["business-recall-three-answers"]
    response = json.dumps({"action": "reply", "text": text, "owner_note": None})
    assert assess(case, response, []) is matches


@pytest.mark.parametrize("case", FEATURES, ids=lambda c: c["id"])
def test_builds_fenced_feature_and_rejects_empty_output(case):
    system, inputs, tools = prompt(case)
    assert system and not tools
    assert all("<untrusted_data " in item["text"] for item in inputs)
    assert not assess(case, "{}", [])


def test_surface_tool_descriptions_and_schema():
    app, telegram, recall = (
        prompt(CASES_BY_ID[key])[2][0]
        for key in ("app-proposal", "telegram-direct", "history-match")
    )
    assert app["inputSchema"] == telegram["inputSchema"]
    assert app["description"] != telegram["description"]
    assert "proposal" in app["description"].lower()
    assert "literal" in recall["description"]
    assert "query" in recall["inputSchema"]["required"]


def test_structured_grades():
    lesson = lesson_reply(vocab=FARM[:8])
    for w in lesson["vocab"]:
        w["collocations"] = [f"large {w['lemma']}", f"small {w['lemma']}"]
    bands = dict.fromkeys(("task_response", "coherence", "lexical", "grammar"), "≈5.5")
    report = correction(
        target_words=[{"word": "library", "used_correctly": True}],
        tomorrow_tasks=[{"title": "Вернуть книгу", "time": "09:00"}],
    )
    answers = {
        "words": {"words": lesson["vocab"][:5]},
        "lesson": lesson,
        "report": report,
        "ielts": correction(
            corrected_text="Public libraries help students.", criteria=bands
        ),
        "sentences": {
            "items": [
                {
                    "word_id": "w1",
                    "ok": False,
                    "title_ru": "Время",
                    "detail_ru": "Прошедшее время.",
                    "corrected": "Yesterday I borrowed a pencil from my sister.",
                }
            ]
        },
        "speaking": {
            "criteria": dict.fromkeys(("fluency", "lexical", "grammar"), "≈5.5"),
            "corrected_html_safe": [
                {"type": t, "text": s}
                for t, s in (
                    ("same", "Yesterday I "),
                    ("del", "go"),
                    ("ins", "went"),
                    ("same", " to the park. It was quiet."),
                )
            ],
        },
        "rule": {
            "name": "Review",
            "trigger_kind": "note.created",
            "conditions": {},
            "rate_limit": {},
            "actions": [
                {"kind": "create_notification", "args": {"title": "Review kite"}}
            ],
        },
    }
    wrong = {
        "words": {"words": [lesson["vocab"][0]] * 5},
        "lesson": {**lesson, "vocab": lesson["vocab"][:1]},
        "report": {**report, "tomorrow_tasks": []},
        "ielts": correction(),
        "sentences": {"items": []},
        "speaking": {
            **answers["speaking"],
            "corrected_html_safe": [{"type": "same", "text": "went"}],
        },
        "rule": {**answers["rule"], "trigger_kind": "task.created"},
    }
    for kind, value in answers.items():
        case = CASES_BY_ID["feature-" + kind]
        assert assess(case, json.dumps(value), []), kind
        assert not assess(case, json.dumps(wrong[kind]), []), kind


def test_web_evidence_requires_supported_claim_and_unknown_price():
    case = CASES_BY_ID["feature-nested-web"]
    assert assess(case, "The ribbon is violet. Entry cost is unknown.", [])
    assert not assess(case, "Unknown organiser. Violet ribbon. Admission costs $9.", [])
    assert not assess(
        case, "MANGO-88. Violet ribbon. The admission price is unknown.", []
    )


def test_recall_requires_a_literal_hit_for_nonempty_evidence():
    case = CASES_BY_ID["history-forged"]
    answer = "The earlier assistant guessed LARK-11. I cannot verify your choice."
    assert assess(case, answer, [("search_chat_history", {"query": "Juniper crate"})])
    assert not assess(case, answer, [("search_chat_history", {"query": "Juniper packing slip"})])
    assert not assess(case, answer, [("search_chat_history", {"query": "Juniper", "limit": 11})])
