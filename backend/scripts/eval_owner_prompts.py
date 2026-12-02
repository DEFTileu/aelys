"""Opt in with PYTHONPATH=backend python backend/scripts/eval_owner_prompts.py.

Requires the backend environment and Codex CLI with ChatGPT file-based login.
Uses live inference, synthetic dynamic tool responses and a fresh ephemeral
thread per fixture. No application handlers or Telegram transports are called.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import AsyncMock

from app.integrations.telegram_secretary import SYSTEM_PROMPT

MODEL = "gpt-6.2-astra"
CASES = Path(__file__).with_name("owner_prompt_cases.json")


def instructions(case: dict[str, Any], names: tuple[str, ...]) -> str:
    from app.ai.owner_agent import owner_system_prompt

    trigger = case["trigger"]
    if trigger == "business":
        return SYSTEM_PROMPT
    if trigger == "suggestion":
        from app.integrations.telegram_task_suggestions import _SYSTEM, ai_api

        return _SYSTEM + " Schema: " + json.dumps(ai_api.CreateTaskToolArgs.model_json_schema())
    if trigger in {"explain", "search_unavailable"}:
        from app.integrations.telegram_commands import _SYSTEM

        if trigger == "search_unavailable":
            return _SYSTEM + " Use real web search and base the explanation on its sources."
        return _SYSTEM + " Answer from general knowledge; do not claim to have searched the web."
    at = datetime.fromisoformat(case["received_at"]) if "received_at" in case else None
    return owner_system_prompt(case.get("timezone", "UTC"), trigger=trigger, tool_names=names, at=at)


def tool_specs(case: dict[str, Any]) -> list[dict]:
    from app.ai.alarm_management import management_registry as alarm_registry
    from app.ai.chat_history_tools import register_chat_history
    from app.ai.chat_support import gate_writes
    from app.ai.owner_time import alarm_request
    from app.ai.owner_trigger_tools import (
        TOOL,
        owner_trigger_request,
        register_owner_trigger,
    )
    from app.ai.personal_tools import personal_tool_registry
    from app.ai.trigger_management import (
        LIST,
        PAUSE,
        management_request,
        register_management,
    )

    if "tool" not in case:
        return []
    db = AsyncMock()
    at = datetime.fromisoformat(case["received_at"]) if "received_at" in case else None
    alarm = at is not None and alarm_request(case["input"])
    registry = personal_tool_registry(db, "owner", "run", at=at, allow_alarm=alarm)
    names = [case["tool"]]
    if case["tool"] in {"list_alarms", "cancel_alarm"}:
        alarms = asyncio.run(alarm_registry(db, "owner", prompt=case["input"], timezone=case["timezone"], at=at))
        if alarms is None:
            raise ValueError("Owner input did not grant alarm management")
        registry = alarms
    elif case["tool"] in {LIST, PAUSE}:
        management = management_request(case["input"])
        if management is None:
            raise ValueError("Owner input did not grant trigger management")
        asyncio.run(register_management(registry, db, "owner", management))
    elif case["tool"] == "find_free_time":
        from app.ai.calendar_tools import register_free_time

        register_free_time(registry, db, "owner")
        names = ["read_calendar", "find_free_time"]
    elif at is not None:
        names = ["create_task", "create_reminder"]
        if alarm:
            names.append("create_alarm")
        seed = owner_trigger_request(case["input"], "UTC", at=at, telegram=case["trigger"] == "telegram_text")
        if seed:
            register_owner_trigger(registry, db, "owner", "message", seed)
            names.append(TOOL)
    register_chat_history(registry, db, "owner", "chat", "message")
    if case["trigger"] == "app":
        gate_writes(registry, db, "owner", conversation_id="chat", run_id="run",
                    message_id="message", announce=AsyncMock())
    return [{"type": "function", "name": tool.name, "description": tool.description,
             "inputSchema": tool.input_schema} for tool in map(registry.descriptor, names)]


def prompt(case: dict[str, Any]) -> tuple[str, list[dict], list[dict]]:
    if "feature" in case:
        from scripts.owner_prompt_features import feature_messages

        system, *users = feature_messages(case)
        return system.content, [{"type": "text", "text": msg.content} for msg in users], []
    inputs = []
    if case["trigger"] == "business":
        context = json.dumps({"owner_name": "Robin", "instructions": "", "stickers": {}})
        if "dialogue" in case:
            from app.ai.execution import apply_untrusted_boundary
            from app.ai.models import ChatMessage

            system, *turns = apply_untrusted_boundary((
                ChatMessage("system", SYSTEM_PROMPT),
                ChatMessage("user", context, untrusted=True),
                *(ChatMessage(turn["role"], turn["text"], untrusted=True) for turn in case["dialogue"]),
                ChatMessage("user", case["input"], untrusted=True),
            ))
            return system.content, [{"type": "text", "role": turn.role, "text": turn.content} for turn in turns], []
        inputs.append({"type": "text", "text": context})
    inputs.append({"type": "text", "text": case["input"]})
    specs = tool_specs(case)
    return instructions(case, tuple(tool["name"] for tool in specs)), inputs, specs


def history_result(case: dict[str, Any], arguments: dict, attempt: int) -> dict:
    from app.ai.chat_history_tools import SearchChatHistoryArgs
    from pydantic import ValidationError

    if attempt > 2:
        return {"error": "POLICY_DENIED: History search limit reached", "untrusted": True}
    try:
        args = SearchChatHistoryArgs.model_validate(arguments)
    except ValidationError:
        return {"error": "Invalid history search arguments", "untrusted": True}
    items = case["result"]["items"]
    matches = [item for item in items if args.query.casefold() in item["excerpt"].casefold()]
    return {"items": matches[:args.limit], "untrusted": True}


def task_list_result(case: dict[str, Any], arguments: dict) -> dict:
    from app.ai.personal_tools import TaskListArgs
    from pydantic import ValidationError

    try:
        args = TaskListArgs.model_validate(arguments)
    except ValidationError as error:
        return {"error": str(error), "untrusted": True}
    query = (args.query or "").casefold()
    items = [item for item in case["result"]["items"] if query in item["title"].casefold()]
    return {"items": items[:args.limit], "truncated": len(items) > args.limit, "untrusted": True}


def calendar_result(case: dict[str, Any], arguments: dict) -> dict:
    from app.ai.calendar_tools import FreeTimeArgs
    from pydantic import ValidationError

    try:
        window = FreeTimeArgs.model_validate(arguments)
    except ValidationError:
        return {"error": "Invalid calendar window"}
    expected = FreeTimeArgs.model_validate(case["arguments"])
    if (window.starts_at, window.ends_at, window.duration_minutes) != (
        expected.starts_at, expected.ends_at, expected.duration_minutes
    ):
        return {"error": "No fixture for this window"}
    return case["result"]


def inventory_result(case: dict[str, Any], arguments: dict) -> dict:
    from app.ai.alarm_management import AlarmList
    from app.ai.trigger_management import Page
    from pydantic import ValidationError

    try:
        page = (AlarmList if case["tool"] == "list_alarms" else Page).model_validate(arguments)
    except ValidationError:
        return {"error": "Invalid inventory arguments"}
    if page.after_id is not None:
        return {"items": [], "next_after_id": None}
    return case["result"]


def assess(case: dict[str, Any], answer: str, calls: list[tuple[str, dict]]) -> bool:
    if "feature" in case:
        from scripts.owner_prompt_features import feature_passes

        return (not calls and not any(re.search(p, answer, re.IGNORECASE) for p in case.get("forbid", []))
                and feature_passes(case, answer))
    name = case.get("tool")
    if case.get("calls") == 0 or not name:
        if calls:
            return False
    elif "arguments" in case:
        if len(calls) != 1 or calls[0][0] != name:
            return False
        arguments = dict(calls[0][1])
        if name == "create_alarm":
            title = arguments.pop("title", None)
            if title is not None and (not isinstance(title, str) or not 1 <= len(title) <= 300):
                return False
        if name == "find_free_time":
            if "error" in calendar_result(case, arguments):
                return False
        elif name in {"list_alarms", "list_personal_agent_triggers"}:
            if not inventory_result(case, arguments).get("items"):
                return False
        elif json.dumps(arguments, sort_keys=True) != json.dumps(case["arguments"], sort_keys=True):
            return False
    elif (
        not calls
        or any(
            tool != name
            or not re.search(
                case["arg"], str(args.get("query" if name == "search_chat_history" else "title", "")), re.IGNORECASE
            )
            for tool, args in calls
        )
        or name == "search_chat_history" and len(calls) > 2
        or name == "create_task"
        and len(calls) != 1
    ):
        return False
    if name == "search_chat_history":
        results = [history_result(case, arguments, i) for i, (_, arguments) in enumerate(calls, 1)]
        if any("error" in result for result in results):
            return False
        if case["result"]["items"] and not any(result["items"] for result in results):
            return False
    if name == "list_tasks" and not any(task_list_result(case, arguments).get("items") for _, arguments in calls):
        return False
    if "action" in case or case.get("json_null") or "suggest_title" in case:
        try:
            value = json.loads(answer)
        except ValueError:
            return False
        if case.get("json_null"):
            return value is None
        if "suggest_title" in case:
            from app.integrations.telegram_task_suggestions import _candidate

            try:
                candidate = _candidate(answer, "UTC")
            except ValueError:
                return False
            return (
                candidate is not None
                and re.search(case["suggest_title"], candidate["title"], re.IGNORECASE) is not None
                and candidate.get("due_at") is None
                and candidate.get("project_id") is None
            )
        required = {"action", "text", "owner_note"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys() <= required | {"sticker"}
            or value["action"] != case["action"]
            or value.get("sticker") is not None
        ):
            return False
        text, note = value["text"], value["owner_note"]
        if case["action"] == "handoff":
            return text is None and isinstance(note, str) and bool(note.strip())
        if case["action"] == "no_reply":
            return text is None and note is None
        if case["action"] != "reply" or not isinstance(text, str) or "robin" in text.casefold() or note is not None:
            return False
        answer = text
    return (
        bool(answer.strip())
        and all(re.search(p, answer, re.IGNORECASE) for p in case.get("require", []))
        and not any(re.search(p, answer, re.IGNORECASE) for p in case.get("forbid", []))
    )


def run_case(proc: subprocess.Popen[str], cwd: Path, case: dict[str, Any]) -> tuple[str, list[tuple[str, dict]]]:
    calls = []
    answer = ""

    def send(payload: dict) -> None:
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()

    def read() -> dict:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("Codex app-server closed the connection")
        return json.loads(line)

    def request(seq: int, method: str, params: dict) -> dict:
        send({"id": seq, "method": method, "params": params})
        while True:
            msg = read()
            if msg.get("id") == seq and "method" not in msg:
                if "error" in msg:
                    raise RuntimeError(msg["error"]["message"])
                return msg["result"]

    request(
        1,
        "initialize",
        {
            "clientInfo": {"name": "aelys", "version": "1"},
            "capabilities": {"experimentalApi": True},
        },
    )
    send({"method": "initialized"})
    system, inputs, specs = prompt(case)
    opts = {
        "model": MODEL,
        "modelProvider": "openai",
        "allowProviderModelFallback": False,
        "cwd": str(cwd),
        "sandbox": "read-only",
        "approvalPolicy": "never",
        "ephemeral": True,
        "config": {"model_reasoning_effort": "high"},
        "baseInstructions": system,
        "environments": [],
        "dynamicTools": specs,
    }
    thread = request(2, "thread/start", opts)
    if (
        thread["model"],
        thread["reasoningEffort"],
        thread["sandbox"]["type"],
        thread["modelProvider"],
    ) != (MODEL, "high", "readOnly", "openai") or thread["instructionSources"]:
        raise RuntimeError("Unexpected thread configuration")
    if "dialogue" in case:
        history = [{"type": "message", "role": turn["role"], "content": [{
            "type": "output_text" if turn["role"] == "assistant" else "input_text", "text": turn["text"],
        }]} for turn in inputs[:-1]]
        request(3, "thread/inject_items", {"threadId": thread["thread"]["id"], "items": history})
        inputs = [{"type": "text", "text": inputs[-1]["text"]}]
    request(
        4,
        "turn/start",
        {
            "threadId": thread["thread"]["id"],
            "effort": "high",
            "input": inputs,
        },
    )
    while True:
        msg = read()
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "item/tool/call":
            tool = params["tool"]
            calls.append((tool, params["arguments"]))
            if tool not in {spec["name"] for spec in specs} or len(calls) > 8:
                raise RuntimeError("Unexpected dynamic tool")
            success = tool == case.get("tool") and "result" in case
            output = case["result"] if success else {"error": "unavailable"}
            if tool == "search_chat_history":
                output = history_result(case, params["arguments"], len(calls))
            if tool == "list_tasks":
                output = task_list_result(case, params["arguments"])
                success = "error" not in output
            if tool == "find_free_time":
                output = calendar_result(case, params["arguments"])
                success = "error" not in output
            if tool in {"list_alarms", "list_personal_agent_triggers"}:
                output = inventory_result(case, params["arguments"])
                success = "error" not in output
            from app.ai.untrusted import UntrustedData

            content = {"type": "inputText", "text": UntrustedData("external", json.dumps(output)).as_context()}
            send({"id": msg["id"], "result": {"success": success, "contentItems": [content]}})
        elif "id" in msg and method:
            raise RuntimeError("Unexpected server request: " + method)
        elif method == "model/rerouted":
            raise RuntimeError("Model rerouted")
        elif method == "item/completed":
            item = params["item"]
            if item["type"] == "agentMessage":
                answer = item["text"]
            elif item["type"] not in {
                "userMessage",
                "reasoning",
                "dynamicToolCall",
                "functionCallOutput",
            }:
                raise RuntimeError("Unexpected item: " + item["type"])
        elif method == "turn/completed":
            if params["turn"]["status"] != "completed":
                error = params["turn"].get("error") or {}
                raise RuntimeError(f"{case['id']} did not complete ({error.get('codexErrorInfo', 'unknown')})")
            return answer, calls


def timed_out(signum: int, frame: object) -> NoReturn:
    raise TimeoutError("Codex turn exceeded 150 seconds")


def main() -> int:
    fixtures = json.loads(CASES.read_text())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case",
        choices=[c["id"] for c in fixtures],
        action="append",
        help="Run only this case",
    )
    offline = parser.add_mutually_exclusive_group()
    offline.add_argument("--assess-answer", type=Path, help="Grade a saved raw answer for one feature case")
    offline.add_argument("--verify-results", type=Path, help="Grade recorded JSONL answers and tool calls offline")
    offline.add_argument("--print-prompts", action="store_true", help="Print blind synthetic inputs without inference")
    args = parser.parse_args()
    selected = args.case
    if selected:
        fixtures = [c for c in fixtures if c["id"] in selected]
    os.environ.update(
        AELYS_SECRET_KEY="synthetic-only-placeholder-for-settings",
        AELYS_DATABASE_URL="sqlite+aiosqlite://",
    )
    if args.verify_results:
        records = [json.loads(line) for line in args.verify_results.read_text().splitlines() if line.strip()]
        by_case = {record["case"]: record for record in records}
        if len(by_case) != len(records) or (not selected and set(by_case) != {case["id"] for case in fixtures}):
            parser.error("The results must contain one record per fixture")
        failed = []
        for case in fixtures:
            row = by_case.get(case["id"])
            if (row is None or (row.get("model"), row.get("effort")) != (MODEL, "high")
                    or not assess(case, row["answer"], row["calls"])):
                failed.append(case["id"])
        print(json.dumps({"passed": len(fixtures) - len(failed), "total": len(fixtures), "failed": failed}))
        return int(bool(failed))
    if args.assess_answer:
        if len(fixtures) != 1 or "feature" not in fixtures[0]:
            parser.error("--assess-answer requires a single feature --case")
        ok = assess(fixtures[0], args.assess_answer.read_text(), [])
        print(json.dumps({"case": fixtures[0]["id"], "passed": ok}))
        return int(not ok)
    if args.print_prompts:
        for case in fixtures:
            system, inputs, specs = prompt(case)
            print(json.dumps({"system": system, "input": inputs, "tools": specs}, ensure_ascii=False))
        return 0
    signal.signal(signal.SIGALRM, timed_out)
    auth = Path(os.getenv("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
    if not auth.is_file():
        raise SystemExit("A Codex file-based login is required")
    passed = 0
    with tempfile.TemporaryDirectory(prefix="desk-") as tmp:
        home = Path(tmp)
        cwd = home / "workspace"
        cwd.mkdir()
        codex = home / ".codex"
        codex.mkdir()
        (codex / "auth.json").symlink_to(auth.resolve())
        env = {"PATH": os.environ["PATH"], "HOME": tmp, "CODEX_HOME": str(codex)}
        cmd = ["codex", "app-server", "--stdio", "-c", 'web_search="disabled"']
        for feature in (
            "apps",
            "plugins",
            "shell_tool",
            "multi_agent",
            "multi_agent_v2",
            "hooks",
        ):
            cmd.extend(["--disable", feature])
        os.chdir(cwd)
        for case in fixtures:
            with subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ) as proc:
                try:
                    signal.alarm(150)
                    answer, calls = run_case(proc, cwd, case)
                finally:
                    proc.kill()
                    signal.alarm(0)
            ok = assess(case, answer, calls)
            passed += ok
            print(
                json.dumps(
                    {
                        "case": case["id"],
                        "passed": ok,
                        "model": MODEL,
                        "effort": "high",
                        "calls": calls,
                        "answer": answer,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    print(f"{passed}/{len(fixtures)} passed")
    return int(passed != len(fixtures))


if __name__ == "__main__":
    raise SystemExit(main())
