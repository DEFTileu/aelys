"""Minimal Telegram Bot API transport. Credentials never enter application logs."""

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from types import TracebackType
from typing import Any, Self

import httpx

_ALLOWED_UPDATES = (
    "message",
    "edited_message",
    "my_chat_member",
    "guest_message",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
    "callback_query",
)


class _TelegramLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info:
            message += logging.Formatter().formatException(record.exc_info)
        message += (record.exc_text or '') + (record.stack_info or '')
        # Suppress the whole record: URLs, errors and bodies may contain secrets.
        return not re.search(r"api\.telegram\.org(?:/file)?/bot", message, re.IGNORECASE)


# HTTPX client INFO logging is avoided below; these filters also protect against
# request URLs emitted by HTTPX/httpcore diagnostics enabled by the host app.
_log_filter = _TelegramLogFilter()
for _name in ("httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks_proxy"):
    logging.getLogger(_name).addFilter(_log_filter)


def _inline_keyboard(value: Mapping[str, Any], *, allow_empty: bool = False) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {"inline_keyboard"}:
        raise ValueError("reply_markup must contain only inline_keyboard")
    rows = value["inline_keyboard"]
    if not isinstance(rows, list) or (not allow_empty and not rows) or len(rows) > 100:
        raise ValueError("inline_keyboard must contain 1 to 100 rows")
    buttons = 0
    for row in rows:
        if not isinstance(row, list) or not row or len(row) > 8:
            raise ValueError("inline keyboard rows must contain 1 to 8 buttons")
        for button in row:
            buttons += 1
            if buttons > 100:
                raise ValueError("inline keyboard has too many buttons")
            if (isinstance(button, dict) and set(button) == {"text", "url"}
                    and button["text"] == "Как я ответил" and isinstance(button["url"], str)
                    and re.fullmatch(r"https://t\.me/[A-Za-z0-9_]{1,64}\?startapp=run__[0-9a-f-]{36}", button["url"])):
                continue
            if not isinstance(button, dict) or set(button) != {"text", "callback_data"}:
                raise ValueError("buttons must contain only text and callback_data")
            label, callback = button["text"], button["callback_data"]
            if not isinstance(label, str) or not 1 <= len(label) <= 64:
                raise ValueError("button text must contain 1 to 64 characters")
            if not isinstance(callback, str):
                raise TypeError("callback_data must be a string")
            try:
                callback_size = len(callback.encode("utf-8"))
            except UnicodeEncodeError:
                callback_size = 65
            if not 1 <= callback_size <= 64:
                raise ValueError("callback_data must contain 1 to 64 UTF-8 bytes")
    return dict(value)


class TelegramError(Exception):
    """A sanitized failure; provider descriptions and request URLs are discarded."""

    def __init__(self, code: int | str, retry_after: int | None = None) -> None:
        # Only locally chosen strings or HTTP status codes should reach this class.
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Telegram request failed ({code})")

    def retry_send_at(self, instant: datetime) -> datetime | None:
        """Only an explicit flood-limit rejection establishes that no message was accepted."""
        if self.code != 429:
            return None
        try:
            return instant + timedelta(seconds=max(1, self.retry_after if self.retry_after is not None else 30))
        except OverflowError:
            return datetime.max.replace(tzinfo=instant.tzinfo)


class TelegramClient:
    def __init__(
        self, token: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_:-]+", token):
            raise ValueError("invalid Telegram token")
        self._token = token
        self._transport = transport if transport is not None else httpx.AsyncHTTPTransport(retries=0)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def _request(self, method: str, payload: dict[str, Any], *, read_timeout: float = 30.0) -> Any:
        # Going directly through the transport avoids HTTPX's INFO request log,
        # which otherwise includes the bot token in the URL. It also never follows redirects.
        request = httpx.Request(
            "POST",
            f"https://api.telegram.org/bot{self._token}/{method}",
            json=payload,
            extensions={"timeout": {"connect": 10.0, "read": read_timeout, "write": 10.0, "pool": 10.0}},
        )
        try:
            async with asyncio.timeout(read_timeout + 30.0):
                response = await self._transport.handle_async_request(request)
                try:
                    await response.aread()
                finally:
                    await response.aclose()
        except (httpx.TimeoutException, TimeoutError):
            raise TelegramError("timeout") from None
        except httpx.HTTPError:
            raise TelegramError("network_error") from None
        except Exception:  # noqa: BLE001 - custom transport errors may contain bot URLs
            raise TelegramError("network_error") from None

        status = response.status_code
        try:
            data = response.json()
        except (ValueError, UnicodeDecodeError):
            raise TelegramError(status if status >= 300 else "invalid_response") from None
        if not isinstance(data, dict):
            raise TelegramError(status if status >= 300 else "invalid_response")
        if status < 200 or status >= 300 or data.get("ok") is False:
            # Never trust arbitrary error_code values or descriptions from the provider.
            provider_code = data.get("error_code")
            code = status if status >= 300 else provider_code if type(provider_code) is int and 400 <= provider_code <= 599 else "api_error"
            retry_after = None
            params = data.get("parameters")
            if code == 429 and isinstance(params, dict):
                value = params.get("retry_after")
                if type(value) is int and value >= 0:
                    retry_after = value
            raise TelegramError(code, retry_after)
        if data.get("ok") is not True or "result" not in data:
            raise TelegramError("invalid_response")
        return data["result"]

    async def _object(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = await self._request(method, payload)
        if not isinstance(result, dict):
            raise TelegramError("invalid_response")
        return result

    async def get_me(self) -> dict[str, Any]:
        return await self._object("getMe", {})

    async def get_private_chat(self, user_id: int) -> dict[str, Any]:
        if type(user_id) is not int or user_id <= 0:
            raise TelegramError("invalid_user_id")
        return await self._object("getChat", {"chat_id": user_id})

    async def get_user_profile_photos(self, user_id: int) -> dict[str, Any]:
        if type(user_id) is not int or user_id <= 0:
            raise TelegramError('invalid_user_id')
        return await self._object('getUserProfilePhotos', {'user_id': user_id, 'limit': 1})

    async def get_file(self, file_id: str) -> dict[str, Any]:
        if not isinstance(file_id, str) or not 1 <= len(file_id) <= 512 or any(char.isspace() for char in file_id):
            raise TelegramError('invalid_file_id')
        return await self._object('getFile', {'file_id': file_id})

    async def download_file(self, file_path: str, max_bytes: int) -> bytes:
        """Read a bounded raw stream in memory, never following a download URL.

        Telegram returns relative ASCII paths. Reject encodings and URL syntax
        rather than normalizing them into an authority/path we did not approve.
        """
        if (not isinstance(file_path, str) or not 1 <= len(file_path) <= 2048
                or not re.fullmatch(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*', file_path)
                or any(segment in {'.', '..'} for segment in file_path.split('/'))):
            raise TelegramError('invalid_file_path')
        if type(max_bytes) is not int or not 1 <= max_bytes <= 20 * 1024 * 1024:
            raise ValueError('max_bytes must be between 1 and 20 MiB')
        request = httpx.Request(
            'GET', f'https://api.telegram.org/file/bot{self._token}/{file_path}',
            headers={'Accept-Encoding': 'identity'},
            extensions={'timeout': {'connect': 10.0, 'read': 30.0, 'write': 10.0, 'pool': 10.0}},
        )
        try:
            async with asyncio.timeout(60.0):
                response = await self._transport.handle_async_request(request)
                try:
                    if response.status_code != 200:
                        raise TelegramError(response.status_code)
                    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                        raise TelegramError('invalid_response')
                    length = response.headers.get('content-length')
                    if length is not None:
                        if not re.fullmatch(r'[0-9]+', length) or len(length) > 20:
                            raise TelegramError('invalid_response')
                        if int(length) > max_bytes:
                            raise TelegramError('file_too_large')
                    body = bytearray()
                    # Read the raw stream: no transparent decompression or eager
                    # aread(), including when Content-Length is absent or false.
                    if not isinstance(response.stream, httpx.AsyncByteStream):
                        raise TelegramError('invalid_response')
                    async for chunk in response.stream:
                        if len(body) + len(chunk) > max_bytes:
                            raise TelegramError('file_too_large')
                        body.extend(chunk)
                    return bytes(body)
                finally:
                    await response.aclose()
        except TelegramError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise TelegramError('timeout') from None
        except Exception:  # noqa: BLE001 - transport exceptions can contain token-bearing paths
            raise TelegramError('network_error') from None

    async def get_webhook_info(self) -> dict[str, Any]:
        return await self._object("getWebhookInfo", {})

    async def get_updates(self, offset: int, timeout: int = 20) -> list[dict[str, Any]]:
        if type(timeout) is not int or not 0 <= timeout <= 50:
            raise ValueError("timeout must be between 0 and 50 seconds")
        result = await self._request(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": list(_ALLOWED_UPDATES)},
            read_timeout=float(timeout + 10),
        )
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise TelegramError("invalid_response")
        return result

    async def get_business_connection(self, id: str) -> dict[str, Any]:
        return await self._object("getBusinessConnection", {"business_connection_id": id})

    async def send_message(
        self, chat_id: int, text: str, *, business_connection_id: str | None = None,
        reply_to_message_id: int | None = None, reply_markup: Mapping[str, Any] | None = None,
        entities: Sequence[Mapping[str, object]] = (),
        message_thread_id: int | None = None,
    ) -> dict[str, Any]:
        if not 1 <= len(text) <= 4096:
            raise ValueError("message text must contain 1 to 4096 characters")
        payload: dict[str, Any] = {
            "chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}
        }
        if entities:
            payload["entities"] = list(entities)
        if business_connection_id is not None:
            payload["business_connection_id"] = business_connection_id
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {"message_id": reply_to_message_id}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_markup is not None:
            payload["reply_markup"] = _inline_keyboard(reply_markup)
        return await self._object("sendMessage", payload)

    async def answer_callback_query(self, query_id: str, text: str | None = None) -> bool:
        if not isinstance(query_id, str) or not 1 <= len(query_id.encode("utf-8")) <= 256:
            raise ValueError("query_id must contain 1 to 256 UTF-8 bytes")
        payload: dict[str, Any] = {"callback_query_id": query_id}
        if text is not None:
            if not isinstance(text, str) or not 1 <= len(text) <= 200:
                raise ValueError("callback text must contain 1 to 200 characters")
            payload["text"] = text
        result = await self._request("answerCallbackQuery", payload)
        if type(result) is not bool:
            raise TelegramError("invalid_response")
        return result

    async def answer_guest_query(
        self,
        guest_query_id: str,
        text: str,
        *,
        result_id: str,
        title: str = "Aelys",
        entities: Sequence[Mapping[str, object]] = (),
        reply_markup: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(guest_query_id, str) or not 1 <= len(guest_query_id.encode("utf-8")) <= 256:
            raise ValueError("guest_query_id must contain 1 to 256 UTF-8 bytes")
        if not isinstance(result_id, str) or not 1 <= len(result_id.encode("utf-8")) <= 64:
            raise ValueError("result_id must contain 1 to 64 UTF-8 bytes")
        if not isinstance(text, str) or not text:
            raise ValueError("message text must contain 1 to 4096 UTF-16 code units")
        utf16_len = len(text) + sum(ord(char) > 0xFFFF for char in text)
        if not 1 <= utf16_len <= 4096:
            raise ValueError("message text must contain 1 to 4096 UTF-16 code units")
        safe_title = title.strip()[:128] if isinstance(title, str) and title.strip() else "Aelys"
        content: dict[str, Any] = {
            "message_text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if entities:
            content["entities"] = list(entities)
        result: dict[str, Any] = {
            "type": "article", "id": result_id, "title": safe_title,
            "input_message_content": content,
        }
        if reply_markup is not None:
            result["reply_markup"] = _inline_keyboard(reply_markup)
        return await self._object("answerGuestQuery", {"guest_query_id": guest_query_id, "result": result})

    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if type(chat_id) is not int or chat_id == 0 or abs(chat_id) > 2**52:
            raise ValueError("chat_id must be a bounded integer")
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        keyboard = {"inline_keyboard": []} if reply_markup is None else _inline_keyboard(reply_markup, allow_empty=True)
        return await self._object("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id, "reply_markup": keyboard,
        })

    async def edit_message_text(
        self, chat_id: int, message_id: int, text: str, *, business_connection_id: str | None = None,
        entities: Sequence[Mapping[str, object]] = (), reply_markup: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if type(chat_id) is not int or chat_id == 0 or abs(chat_id) > 2**52:
            raise ValueError("chat_id must be a bounded integer")
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("message_id must be a positive integer")
        payload = self._edit_text_payload(text, entities, reply_markup)
        payload.update(chat_id=chat_id, message_id=message_id)
        if business_connection_id is not None:
            payload["business_connection_id"] = business_connection_id
        return await self._object("editMessageText", payload)

    @staticmethod
    def _edit_text_payload(
        text: str, entities: Sequence[Mapping[str, object]], reply_markup: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(text, str) or not 1 <= len(text) + sum(ord(char) > 0xFFFF for char in text) <= 4096:
            raise ValueError("message text must contain 1 to 4096 UTF-16 code units")
        payload: dict[str, Any] = {"text": text, "link_preview_options": {"is_disabled": True}}
        if entities:
            payload["entities"] = list(entities)
        if reply_markup is not None:
            payload["reply_markup"] = _inline_keyboard(reply_markup, allow_empty=True)
        return payload

    async def edit_inline_message_text(
        self, inline_message_id: str, text: str, *, entities: Sequence[Mapping[str, object]] = (),
        reply_markup: Mapping[str, Any] | None = None,
    ) -> bool:
        if not isinstance(inline_message_id, str) or not 1 <= len(inline_message_id.encode("utf-8")) <= 256:
            raise ValueError("inline_message_id must contain 1 to 256 UTF-8 bytes")
        payload = self._edit_text_payload(text, entities, reply_markup)
        payload["inline_message_id"] = inline_message_id
        result = await self._request("editMessageText", payload)
        if type(result) is not bool:
            raise TelegramError("invalid_response")
        return result

    async def send_sticker(self, chat_id: int, file_id: str, *, business_connection_id: str,
                           reply_markup: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "sticker": file_id, "business_connection_id": business_connection_id}
        if reply_markup is not None:
            payload["reply_markup"] = _inline_keyboard(reply_markup)
        return await self._object("sendSticker", payload)

    async def send_message_draft(self, chat_id: int, draft_id: int, text: str) -> None:
        """Stream a partial reply into a private chat; it is only a preview until sendMessage."""
        if draft_id == 0 or not 1 <= len(text) <= 4096:
            raise ValueError("draft needs a non-zero id and 1 to 4096 characters")
        await self._request("sendMessageDraft", {"chat_id": chat_id, "draft_id": draft_id, "text": text}, read_timeout=5.0)

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        await self._request("sendChatAction", {"chat_id": chat_id, "action": action}, read_timeout=5.0)
