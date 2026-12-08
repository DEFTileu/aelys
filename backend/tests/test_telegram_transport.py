import json
import logging
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from app.integrations.telegram_transport import TelegramClient, TelegramError

TOKEN = "12345:secret_token"


async def test_send_photo_payload():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    entities = [
        {"type": "bold", "offset": 1, "length": 2},
        {"type": "text_link", "offset": 3, "length": 1, "url": "https://example.com"},
    ]
    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        assert await client.send_photo(
            -100123, "photo_ID-1", caption="A😀B", caption_entities=entities,
            reply_to_message_id=99, message_thread_id=22,
        ) == {"message_id": 42}
        await client.send_photo(2**52, "b")
        await client.send_photo(1, "c", caption="😀" * 512)

    request = requests[0]
    assert (request.method, request.url.host, request.url.path) == (
        "POST", "api.telegram.org", f"/bot{TOKEN}/sendPhoto",
    )
    assert json.loads(request.content) == {
        "chat_id": -100123, "photo": "photo_ID-1", "caption": "A😀B", "caption_entities": entities,
        "reply_parameters": {"message_id": 99}, "message_thread_id": 22,
    }
    assert json.loads(requests[1].content) == {"chat_id": 2**52, "photo": "b"}
    assert json.loads(requests[2].content)["caption"] == "😀" * 512


@pytest.mark.parametrize("photo", [
    "http://example.com/a", "https://example.com/a", "attach://a", "a b", "a\n",
    "a/b", "a\\b", "", "a" * 513, "фото", None,
])
async def test_send_photo_requires_telegram_file_id(photo):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        with pytest.raises(ValueError, match="Telegram file ID"):
            await client.send_photo(1, photo)


@pytest.mark.parametrize(("field", "value"), [
    ("chat_id", True), ("chat_id", 0), ("chat_id", -(2**52 + 1)), ("chat_id", "1"),
    ("reply_to_message_id", True), ("reply_to_message_id", -1), ("reply_to_message_id", 2**52 + 1),
    ("message_thread_id", True), ("message_thread_id", 0), ("message_thread_id", 2**52 + 1),
    ("caption", ""), ("caption", 1), ("caption", "😀" * 513), ("caption", "\ud800"),
    ("caption_entities", [{"type": "bold", "offset": 0, "length": 1}]),
])
@pytest.mark.parametrize("method", ["send_photo", "send_photo_bytes"])
async def test_send_photo_rejects_invalid_ids_and_caption(field, value, method):
    photo = {"photo": "file_id"} if method == "send_photo" else {"data": b"photo", "mime_type": "image/png"}
    payload = {"chat_id": 1, **photo, field: value}
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        with pytest.raises(ValueError):
            await getattr(client, method)(**payload)


@pytest.mark.parametrize("entity", [
    None, {}, {"type": 1, "offset": 0, "length": 1},
    {"type": "bold", "offset": True, "length": 1},
    {"type": "bold", "offset": 0, "length": True},
    {"type": "bold", "offset": -1, "length": 1},
    {"type": "bold", "offset": 0, "length": 0},
    {"type": "bold", "offset": 0, "length": 5},
    {"type": "bold", "offset": 0, "length": 2},
    {"type": "bold", "offset": 2, "length": 1},
])
@pytest.mark.parametrize("method", ["send_photo", "send_photo_bytes"])
async def test_send_photo_requires_valid_utf16_entity_boundaries(entity, method):
    photo = {"photo": "file_id"} if method == "send_photo" else {"data": b"photo", "mime_type": "image/png"}
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        with pytest.raises(ValueError, match="invalid caption entity"):
            await getattr(client, method)(1, **photo, caption="A😀B", caption_entities=[entity])


@pytest.mark.parametrize(("status", "code"), [(302, 302), (400, 400)])
async def test_send_photo_sanitizes_errors_and_sends_once(status, code, caplog):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            status,
            headers={"Location": "https://example.com/redirect"},
            json={"ok": False, "description": f"private-photo {request.url}"},
        )

    with caplog.at_level(logging.DEBUG):
        async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
            with pytest.raises(TelegramError) as error:
                await client.send_photo(1, "private-photo")
    assert error.value.code == code
    assert len(seen) == 1
    assert TOKEN not in str(error.value) + caplog.text
    assert "private-photo" not in str(error.value) + caplog.text


@pytest.mark.parametrize(("mime_type", "extension", "data"), [
    ("image/jpeg", "jpg", b"\xff"),
    ("image/png", "png", b"x" * (4 * 1024 * 1024)),
    ("image/gif", "gif", b"GIF89a"),
    ("image/webp", "webp", b"RIFF"),
])
async def test_send_photo_bytes_multipart(mime_type, extension, data):
    requests = []
    entities = [{"type": "bold", "offset": 1, "length": 2}]

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        assert await client.send_photo_bytes(
            -100123, data, mime_type, caption="A😀B", caption_entities=entities,
            reply_to_message_id=99, message_thread_id=22,
        ) == {"message_id": 42}
        await client.send_photo_bytes(1, data, mime_type)

    for request in requests:
        assert request.method == "POST"
        assert str(request.url) == f"https://api.telegram.org/bot{TOKEN}/sendPhoto"
        assert request.extensions["timeout"]["read"] == 30.0
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {requests[0].headers['content-type']}\r\n\r\n".encode() + requests[0].content
    )
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    photo = parts.pop("photo")
    assert (photo.get_filename(), photo.get_content_type(), photo.get_payload(decode=True)) == (
        f"photo.{extension}", mime_type, data,
    )
    fields = {name: part.get_payload(decode=True).decode() for name, part in parts.items()}
    assert fields.pop("chat_id") == "-100123"
    assert fields.pop("caption") == "A😀B"
    assert fields.pop("message_thread_id") == "22"
    assert {name: json.loads(value) for name, value in fields.items()} == {
        "reply_parameters": {"message_id": 99}, "caption_entities": entities,
    }
    for optional in ("caption", "caption_entities", "message_thread_id", "reply_parameters"):
        assert f'name="{optional}"'.encode() not in requests[1].content


@pytest.mark.parametrize(("data", "mime_type"), [
    (b"", "image/png"),
    (b"x" * (4 * 1024 * 1024 + 1), "image/png"),
    (bytearray(b"x"), "image/png"),
    ("x", "image/png"),
    (b"x", "image/svg+xml"),
    (b"x", "image/png\r\nContent-Type: text/html"),
    (b"x", []),
])
async def test_send_photo_bytes_rejects_invalid_data_and_mime(data, mime_type):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        with pytest.raises(ValueError):
            await client.send_photo_bytes(1, data, mime_type)


@pytest.mark.parametrize("failure", [302, 429, "network_error", "timeout", "invalid_response"])
async def test_send_photo_bytes_sanitizes_errors_without_retry(failure, caplog):
    seen = []

    def handler(request):
        seen.append(request)
        if failure == "network_error":
            raise httpx.ConnectError(str(request.url), request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout(str(request.url), request=request)
        if failure == "invalid_response":
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(
            failure, headers={"Location": "https://example.com/redirect"},
            json={"ok": False, "description": str(request.url), "parameters": {"retry_after": 3}},
        )

    with caplog.at_level(logging.DEBUG):
        async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
            with pytest.raises(TelegramError) as error:
                await client.send_photo_bytes(1, b"photo", "image/png")
    assert error.value.code == failure
    assert error.value.retry_after == (3 if failure == 429 else None)
    assert len(seen) == 1
    assert TOKEN not in str(error.value) + caplog.text


@pytest.mark.parametrize("result", [True, False, 1, None, {}])
async def test_delete_message_requires_boolean_result(result):
    def handler(request):
        assert request.url.path.endswith("/deleteMessage")
        assert json.loads(request.content) == {"chat_id": -100123, "message_id": 2**52}
        return httpx.Response(200, json={"ok": True, "result": result})

    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        if type(result) is bool:
            assert await client.delete_message(-100123, 2**52) is result
        else:
            with pytest.raises(TelegramError, match="invalid_response"):
                await client.delete_message(-100123, 2**52)


@pytest.mark.parametrize("invalid_id", [0, True, "1", 2**52 + 1])
async def test_delete_message_and_chat_action_validate_ids(invalid_id):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda request: pytest.fail("unexpected request"))) as client:
        with pytest.raises(ValueError, match="chat_id"):
            await client.delete_message(invalid_id, 1)
        with pytest.raises(ValueError, match="message_id"):
            await client.delete_message(1, invalid_id)
        with pytest.raises(ValueError, match="chat_id"):
            await client.send_chat_action(invalid_id)
        with pytest.raises(ValueError, match="message_thread_id"):
            await client.send_chat_action(1, message_thread_id=invalid_id)


async def test_send_chat_action_accepts_topic_and_positional_action():
    bodies = []

    def handler(request):
        assert request.url.path.endswith("/sendChatAction")
        assert request.extensions["timeout"]["read"] == 5.0
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        await client.send_chat_action(-100123, "upload_photo", message_thread_id=22)
        await client.send_chat_action(-100123, "typing")
        await client.send_chat_action(-100123)
    assert bodies == [
        {"chat_id": -100123, "action": "upload_photo", "message_thread_id": 22},
        {"chat_id": -100123, "action": "typing"},
        {"chat_id": -100123, "action": "typing"},
    ]


@pytest.mark.asyncio
async def test_methods_and_payloads(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        method = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"ok": True, "result": [] if method == "getUpdates" else {"id": 1}})

    with caplog.at_level(logging.DEBUG):
        async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
            assert await client.get_me() == {"id": 1}
            assert await client.get_webhook_info() == {"id": 1}
            assert await client.get_updates(42) == []
            assert await client.get_business_connection("bc") == {"id": 1}
            assert await client.send_message(7, "hello", business_connection_id="bc", reply_to_message_id=9) == {"id": 1}
            assert await client.get_private_chat(123) == {"id": 1}
    assert [r.url.path for r in requests] == [f"/bot{TOKEN}/{name}" for name in ("getMe", "getWebhookInfo", "getUpdates", "getBusinessConnection", "sendMessage", "getChat")]
    assert all(r.method == "POST" and r.url.host == "api.telegram.org" and r.url.scheme == "https" for r in requests)
    bodies = [json.loads(r.content) for r in requests]
    assert bodies[:2] == [{}, {}]
    assert bodies[2] == {"offset": 42, "timeout": 20, "allowed_updates": ["message", "edited_message", "my_chat_member", "guest_message", "business_connection", "business_message", "edited_business_message", "deleted_business_messages", "callback_query"]}
    assert bodies[3] == {"business_connection_id": "bc"}
    assert bodies[4] == {"chat_id": 7, "text": "hello", "business_connection_id": "bc", "reply_parameters": {"message_id": 9}, "link_preview_options": {"is_disabled": True}}
    assert bodies[5] == {"chat_id": 123}
    assert TOKEN not in caplog.text
    assert "hello" not in caplog.text


@pytest.mark.asyncio
async def test_answer_guest_query_payload_and_validation(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"inline_message_id": "guest-msg-1"}})

    entities = [{"type": "text_link", "offset": 7, "length": 13, "url": "https://t.me/aelys_ibot?startapp=run__1"}]
    with caplog.at_level(logging.DEBUG):
        async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
            result = await client.answer_guest_query(
                "gq-123",
                "Ответ\n\nКак я ответил",
                result_id="run-1",
                entities=entities,
            )
            with pytest.raises(ValueError):
                await client.answer_guest_query("", "hi", result_id="run-1")
            with pytest.raises(ValueError):
                await client.answer_guest_query("gq-123", "😀" * 2049, result_id="run-1")

    assert result == {"inline_message_id": "guest-msg-1"}
    assert len(requests) == 1
    assert requests[0].url.path == f"/bot{TOKEN}/answerGuestQuery"
    assert json.loads(requests[0].content) == {
        "guest_query_id": "gq-123",
        "result": {
            "type": "article",
            "id": "run-1",
            "title": "Aelys",
            "input_message_content": {
                "message_text": "Ответ\n\nКак я ответил",
                "link_preview_options": {"is_disabled": True},
                "entities": entities,
            },
        },
    }
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_edit_message_text_sends_plain_business_message_edit_payload():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 17}})

    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        result = await client.edit_message_text(
            -100123, 17, "Updated https://example.com", business_connection_id="business-7"
        )

    assert result == {"message_id": 17}
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == f"/bot{TOKEN}/editMessageText"
    assert json.loads(requests[0].content) == {
        "chat_id": -100123,
        "message_id": 17,
        "text": "Updated https://example.com",
        "business_connection_id": "business-7",
        "link_preview_options": {"is_disabled": True},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("message_id", [0, -1, True, 1.5])
async def test_edit_message_text_rejects_invalid_message_ids(message_id):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: pytest.fail("request must not be sent"))) as client:
        with pytest.raises(ValueError):
            await client.edit_message_text(7, message_id, "edit", business_connection_id="bc")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "x" * 4097])
async def test_edit_message_text_rejects_text_outside_telegram_bounds(text):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: pytest.fail("request must not be sent"))) as client:
        with pytest.raises(ValueError):
            await client.edit_message_text(7, 1, text, business_connection_id="bc")


@pytest.mark.asyncio
async def test_edit_message_text_accepts_text_at_both_length_bounds():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        await client.edit_message_text(7, 1, "x", business_connection_id="bc")
        await client.edit_message_text(7, 1, "x" * 4096, business_connection_id="bc")

    assert [len(request["text"]) for request in requests] == [1, 4096]


@pytest.mark.asyncio
async def test_edit_message_text_keeps_timeout_and_invalid_response_errors_sanitized():
    def timeout(request):
        raise httpx.ReadTimeout(f"failure {TOKEN}", request=request)

    async with TelegramClient(TOKEN, httpx.MockTransport(timeout)) as client:
        with pytest.raises(TelegramError) as exc:
            await client.edit_message_text(7, 1, "edit", business_connection_id="bc")
    assert exc.value.code == "timeout"
    assert TOKEN not in str(exc.value)
    assert exc.value.__suppress_context__

    async with TelegramClient(
        TOKEN,
        httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True, "result": []})),
    ) as client:
        with pytest.raises(TelegramError) as exc:
            await client.edit_message_text(7, 1, "edit", business_connection_id="bc")
    assert exc.value.code == "invalid_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,code", [
    (200, b"not-json", "invalid_response"),
    (200, b"[]", "invalid_response"),
    (200, b'{"ok":true,"result":null}', "invalid_response"),
    (200, b'{"ok":false,"description":"12345:secret_token"}', "api_error"),
    (500, b"12345:secret_token", 500),
    (302, b"redirect", 302),
])
async def test_sanitized_invalid_responses(status, body, code):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: httpx.Response(status, content=body, headers={"location": "https://example.com"}))) as client:
        with pytest.raises(TelegramError) as exc:
            await client.get_me()
    assert exc.value.code == code
    assert TOKEN not in str(exc.value)
    assert "secret" not in repr(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 429])
async def test_rate_limit_and_transport_exception_redaction(status):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: httpx.Response(status, json={"ok": False, "error_code": 429, "description": TOKEN, "parameters": {"retry_after": 8}}))) as client:
        with pytest.raises(TelegramError) as exc:
            await client.get_me()
        assert (exc.value.code, exc.value.retry_after) == (429, 8)
        assert TOKEN not in str(exc.value)

    def timeout(request):
        raise httpx.ReadTimeout(f"failure {TOKEN}", request=request)

    async with TelegramClient(TOKEN, httpx.MockTransport(timeout)) as client:
        with pytest.raises(TelegramError) as exc:
            await client.get_me()
        assert exc.value.code == "timeout"
        assert TOKEN not in str(exc.value)
        assert exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_invalid_update_shapes_and_text_limits():
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True, "result": [1]}))) as client:
        with pytest.raises(TelegramError, match="invalid_response"):
            await client.get_updates(1)
        with pytest.raises(ValueError):
            await client.get_updates(1, timeout=51)
        with pytest.raises(ValueError):
            await client.send_message(1, "x" * 4097)
        with pytest.raises(ValueError):
            await client.send_message(1, "")


def test_httpx_log_filter_suppresses_only_telegram_urls(caplog):
    logger = logging.getLogger("httpx")
    with caplog.at_level(logging.INFO):
        logger.info("HTTP Request: %s", f"https://api.telegram.org/bot{TOKEN}/getMe")
        logger.info("HTTP Request: %s", "https://example.com/resource")
    assert TOKEN not in caplog.text
    assert "example.com/resource" in caplog.text


def test_token_cannot_change_url():
    with pytest.raises(ValueError, match="invalid Telegram token"):
        TelegramClient("secret/../../elsewhere")


@pytest.mark.asyncio
async def test_unexpected_transport_error_is_sanitized():
    def fail(request):
        raise RuntimeError(f"unexpected {TOKEN}")

    async with TelegramClient(TOKEN, httpx.MockTransport(fail)) as client:
        with pytest.raises(TelegramError) as exc:
            await client.get_me()
    assert exc.value.code == "network_error"
    assert TOKEN not in str(exc.value)
    assert exc.value.__suppress_context__


@pytest.mark.asyncio
async def test_private_suggestion_keyboard_and_callback_methods_payloads():
    requests = []

    def handler(request):
        method = request.url.path.rsplit('/', 1)[-1]
        requests.append((method, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": True if method == "answerCallbackQuery" else {"message_id": 7}})

    keyboard = {"inline_keyboard": [[
        {"text": "Create", "callback_data": "ats:a:123"},
        {"text": "Reject", "callback_data": "ats:r:123"},
    ]]}
    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        await client.send_message(111, "Proposal", reply_markup=keyboard)
        await client.answer_callback_query("query-1", "Created task 7")
        await client.edit_message_reply_markup(111, 7, {"inline_keyboard": []})

    assert requests == [
        ("sendMessage", {"chat_id": 111, "text": "Proposal", "link_preview_options": {"is_disabled": True}, "reply_markup": keyboard}),
        ("answerCallbackQuery", {"callback_query_id": "query-1", "text": "Created task 7"}),
        ("editMessageReplyMarkup", {"chat_id": 111, "message_id": 7, "reply_markup": {"inline_keyboard": []}}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("keyboard", [
    {"inline_keyboard": [[{"text": "x", "callback_data": "x" * 65}]]},
    {"inline_keyboard": [[{"text": "x", "url": "https://example.com"}]]},
    {"inline_keyboard": []},
    {"inline_keyboard": [[{"text": "", "callback_data": "x"}]]},
])
async def test_send_message_rejects_unsafe_or_invalid_inline_keyboard(keyboard):
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: pytest.fail("request must not be sent"))) as client:
        with pytest.raises(ValueError):
            await client.send_message(111, "Proposal", reply_markup=keyboard)


@pytest.mark.asyncio
async def test_callback_methods_reject_values_outside_telegram_bounds():
    async with TelegramClient(TOKEN, httpx.MockTransport(lambda _: pytest.fail("request must not be sent"))) as client:
        with pytest.raises(ValueError):
            await client.answer_callback_query("q", "x" * 201)
        with pytest.raises(ValueError):
            await client.answer_callback_query("" * 257, "ok")
        with pytest.raises(ValueError):
            await client.edit_message_reply_markup(111, True, {"inline_keyboard": []})


@pytest.mark.asyncio
async def test_progress_markup_and_final_edits():
    requests = []
    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json={"ok": True, "result": True if "inline_message_id" in body else {"message_id": 9}})

    keyboard = {"inline_keyboard": [[{"text": "Остановить", "callback_data": "turn:stop:1"}]]}
    entities = [{"type": "bold", "offset": 0, "length": 5}]
    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        await client.answer_guest_query("q", "Думаю", result_id="r", reply_markup=keyboard)
        await client.edit_message_text(7, 9, "Ответ", entities=entities, reply_markup={"inline_keyboard": []})
        assert await client.edit_inline_message_text("inline-1", "Ответ", entities=entities, reply_markup={"inline_keyboard": []}) is True
    assert requests[0]["result"]["reply_markup"] == keyboard
    assert "business_connection_id" not in requests[1]
    assert requests[1]["entities"] == entities
    assert requests[1]["reply_markup"] == {"inline_keyboard": []}
    assert requests[2]["inline_message_id"] == "inline-1"
    assert "chat_id" not in requests[2]
    assert requests[2]["entities"] == entities
    assert requests[2]["reply_markup"] == {"inline_keyboard": []}


@pytest.mark.asyncio
async def test_progress_edits_reject_oversize_utf16_and_empty_inline_id():
    async with TelegramClient(TOKEN) as client:
        with pytest.raises(ValueError):
            await client.edit_message_text(7, 9, "😀" * 2049)
        with pytest.raises(ValueError):
            await client.edit_inline_message_text("inline", "😀" * 2049)
        with pytest.raises(ValueError):
            await client.edit_inline_message_text("", "Ответ")


async def test_business_answer_buttons_reach_telegram_on_text_edits_and_stickers():
    from app.integrations.telegram_answer_format import answer_trace_url, trace_keyboard

    requests = []
    def handler(request):
        requests.append((request.url.path.split("/")[-1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 8}})

    url = answer_trace_url("owner_bot", "6a202432-b3c8-4670-8a56-a257d6b92120")
    markup = trace_keyboard(url)
    async with TelegramClient(TOKEN, httpx.MockTransport(handler)) as client:
        await client.send_message(7, "😃", business_connection_id="bc", reply_markup=markup)
        await client.edit_message_text(7, 8, "/ask\n\n😃", business_connection_id="bc", reply_markup=markup)
        await client.send_sticker(7, "file", business_connection_id="bc", reply_markup=markup)
    assert [method for method, _ in requests] == ["sendMessage", "editMessageText", "sendSticker"]
    assert all(body["reply_markup"] == {"inline_keyboard": [[{"text": "Как я ответил", "url": url}]]}
               and body["business_connection_id"] == "bc" for _, body in requests)
