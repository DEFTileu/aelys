"""Search for public photos and retrieve bounded, verified image bytes for Telegram."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from app.ai.egress import SensitiveDataBlocked, ensure_safe_payload
from fastapi import HTTPException

WEB_PHOTO_MAX_BYTES = 4 * 1024 * 1024
WEB_PHOTO_MAX_API_BYTES = 256_000
WEB_PHOTO_ALLOWED_API_HOSTS = frozenset({"ru.wikipedia.org", "en.wikipedia.org", "commons.wikimedia.org"})
WEB_PHOTO_ALLOWED_MEDIA_HOSTS = frozenset({"upload.wikimedia.org"})

_COMMONS_HOST = "commons.wikimedia.org"
_OPENVERSE_HOST = "api.openverse.org"
_SERPER_URL = "https://google.serper.dev/images"
_SEARCH_HOSTS = ("ru.wikipedia.org", "en.wikipedia.org", _OPENVERSE_HOST, _COMMONS_HOST)
_SEARCH_PARAMS = {"action": "query", "format": "json", "formatversion": "2", "generator": "search", "gsrlimit": "6"}
_WIKIPEDIA_PARAMS = {"prop": "pageimages|info", "inprop": "url", "piprop": "thumbnail|original", "pithumbsize": "1280"}
_COMMONS_PARAMS = {"gsrnamespace": "6", "prop": "imageinfo", "iiprop": "url|mime|size", "iiurlwidth": "1280"}
_PHOTO_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp", "image/gif"})
_USER_AGENT = "AelysBot/1.0 (+https://github.com/DEFTileu/aelys)"
_REQUEST_HEADERS = {"Accept-Encoding": "identity", "User-Agent": _USER_AGENT}
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_IPV6_TRANSLATION_NETWORKS = tuple(map(ipaddress.IPv6Network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16")))
_search_or_download: ContextVar[bool] = ContextVar("web_photo_request", default=False)


# HTTPX logs full response URLs at INFO. HTTP Core can log raw errors at DEBUG.
def _allow_http_log(_: logging.LogRecord) -> bool:
    return not _search_or_download.get()


for _logger in (
    "httpx", "httpcore", "httpcore.connection", "httpcore.http11", "httpcore.http2",
    "httpcore.proxy", "httpcore.socks", "httpcore.connection_pool",
):
    logging.getLogger(_logger).addFilter(_allow_http_log)


@dataclass(frozen=True)
class WebPhotoCandidate:
    candidate_id: int
    title: str
    page_url: str
    image_url: str
    width: int | None = None
    height: int | None = None
    source: str = "Wikimedia"
    fallback_url: str | None = None


class WebPhotoError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _has_unsafe_chars(value: str) -> bool:
    return any(char == "\\" or char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def _safe_path(path: str) -> bool:
    path = unquote(path)
    return not _has_unsafe_chars(path) and not {".", ".."}.intersection(path.split("/"))


def _is_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_public_ip(addr.ipv4_mapped)
        if addr.is_site_local or addr.teredo is not None or any(addr in net for net in _IPV6_TRANSLATION_NETWORKS):
            return False
    return addr.is_global and not any((
        addr.is_private, addr.is_loopback, addr.is_link_local, addr.is_multicast, addr.is_reserved, addr.is_unspecified,
    ))


def validate_public_photo_url(url: str) -> str:
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or _has_unsafe_chars(url):
        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        if not hostname or parts.scheme != "https" or parts.port is not None or not _safe_path(parts.path):
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
        # Compare the entire authority to exclude userinfo, empty ports and malformed IPv6 brackets.
        authority = f"[{hostname}]" if ":" in hostname else hostname
        if parts.netloc.lower() != authority or "%" in hostname:
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
        hostname = httpx.URL(url).raw_host.decode("ascii")
    except (ValueError, httpx.InvalidURL):
        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED") from None
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        labels = hostname.split(".")
        if (
            len(labels) < 2 or len(hostname) > 253 or hostname.endswith(_LOCAL_SUFFIXES) or hostname == "home.arpa"
            or re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1])
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        ):
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED") from None
    else:
        if not _is_public_ip(addr):
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
    return url


def validate_web_photo_url(url: str) -> str:
    return validate_public_photo_url(url)


async def _read_body(response: httpx.Response, *, max_bytes: int) -> bytes:
    if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
    length = response.headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", length):
            raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
        if int(length) > max_bytes:
            raise WebPhotoError("WEB_PHOTO_TOO_LARGE")

    if response.is_stream_consumed:
        if len(response.content) > max_bytes:
            raise WebPhotoError("WEB_PHOTO_TOO_LARGE")
        return response.content

    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > max_bytes:
            raise WebPhotoError("WEB_PHOTO_TOO_LARGE")
        body.extend(chunk)
    return bytes(body)


async def _search_json(
    client: httpx.AsyncClient, url: str, *, timeout: float,
    params: dict[str, str] | None = None, query: str = "", serper_api_key: str | None = None,
) -> dict[str, Any]:
    log_scope = _search_or_download.set(True)
    try:
        async with asyncio.timeout(timeout):
            # Explicit requests avoid inheriting client cookies, auth, headers and query parameters.
            if serper_api_key is not None:
                request = httpx.Request(
                    "POST", url, headers=_REQUEST_HEADERS | {"X-API-KEY": serper_api_key, "Content-Type": "application/json"},
                    json={"q": query, "num": 8},
                )
            else:
                request = httpx.Request("GET", url, params=params, headers=_REQUEST_HEADERS)
            response = await client.send(request, stream=True, auth=None, follow_redirects=False)
            try:
                payload = json.loads(await _read_body(response, max_bytes=WEB_PHOTO_MAX_API_BYTES))
            finally:
                await response.aclose()
    except (WebPhotoError, httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError):
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE") from None
    finally:
        _search_or_download.reset(log_scope)
    if not isinstance(payload, dict) or "error" in payload:
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
    return payload


async def _search_pages(
    client: httpx.AsyncClient, host: str, query: str, *, timeout: float = 8.0,
) -> list[dict[str, Any]]:
    params = _SEARCH_PARAMS | {"gsrsearch": query} | (_COMMONS_PARAMS if host == _COMMONS_HOST else _WIKIPEDIA_PARAMS)
    payload = await _search_json(client, f"https://{host}/w/api.php", params=params, timeout=timeout)
    result = payload.get("query", {})
    pages = result.get("pages", []) if isinstance(result, dict) else None
    if not isinstance(pages, list):
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
    # MediaWiki generator=search returns pages sorted by pageid; preserve actual search rank via `index`.
    return sorted(
        (page for page in pages if isinstance(page, dict)),
        key=lambda page: int(page["index"]) if type(page.get("index")) is int else 1 << 30,
    )


def _image_variants(page: dict[str, Any], *, commons: bool) -> Iterator[tuple[object, object, object, object]]:
    if commons:
        images = page.get("imageinfo")
        if isinstance(images, list):
            for image in images:
                if not isinstance(image, dict):
                    continue
                mime = image.get("mime")
                if not isinstance(mime, str) or mime not in _PHOTO_MIME_TYPES:
                    continue
                page_url = image.get("descriptionurl", page.get("fullurl"))
                yield image.get("thumburl"), image.get("thumbwidth"), image.get("thumbheight"), page_url
                yield image.get("url"), image.get("width"), image.get("height"), page_url
    else:
        for key in ("thumbnail", "original"):
            image = page.get(key)
            if isinstance(image, dict):
                yield image.get("source"), image.get("width"), image.get("height"), page.get("fullurl")


def _public_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return validate_public_photo_url(value)
    except WebPhotoError:
        return None


def _wikimedia_url(value: object, hosts: frozenset[str]) -> str | None:
    url = _public_url(value)
    if url:
        parts = urlsplit(url)
        if parts.hostname in hosts and parts.path:
            return url
    return None


def _photo_url(value: str | None) -> str | None:
    if value and not unquote(urlsplit(value).path).lower().endswith(".svg"):
        return value
    return None


def _candidate(page: dict[str, Any], candidate_id: int, *, commons: bool) -> WebPhotoCandidate | None:
    title = page.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    for raw_url, raw_width, raw_height, page_url in _image_variants(page, commons=commons):
        image_url = _photo_url(_wikimedia_url(raw_url, WEB_PHOTO_ALLOWED_MEDIA_HOSTS))
        if image_url is None:
            continue
        width = raw_width if type(raw_width) is int else None
        height = raw_height if type(raw_height) is int else None
        if any(size is not None and size < 120 for size in (width, height)):
            continue
        safe_page_url = _wikimedia_url(page_url, WEB_PHOTO_ALLOWED_API_HOSTS) or ""
        return WebPhotoCandidate(candidate_id, title[:160], safe_page_url, image_url, width, height)
    return None


def _external_candidate(entry: dict[str, Any], candidate_id: int, *, serper: bool) -> WebPhotoCandidate | None:
    image_url = _photo_url(_public_url(entry.get("imageUrl" if serper else "url")))
    if image_url is None:
        return None
    raw_width = entry.get("imageWidth" if serper else "width")
    raw_height = entry.get("imageHeight" if serper else "height")
    width = raw_width if type(raw_width) is int else None
    height = raw_height if type(raw_height) is int else None
    if any(size is not None and size < 120 for size in (width, height)):
        return None
    title = entry.get("title")
    safe_title = title.strip() if isinstance(title, str) else ""
    page_url = _public_url(entry.get("link" if serper else "foreign_landing_url")) or ""
    fallback_url = _photo_url(_public_url(entry.get("thumbnailUrl" if serper else "thumbnail")))
    return WebPhotoCandidate(
        candidate_id, (safe_title or httpx.URL(image_url).host)[:160], page_url, image_url, width, height,
        "Google Images" if serper else "Openverse", fallback_url,
    )


def _external_entries(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    entries = payload.get(key)
    if not isinstance(entries, list):
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
    return [entry for entry in entries if isinstance(entry, dict)]


async def search_web_photos(
    query: str,
    *,
    limit: int = 4,
    timeout_seconds: float = 12.0,
    serper_api_key: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> list[WebPhotoCandidate]:
    query = query.strip()
    if not 1 <= len(query) <= 120 or not any(char.isalnum() for char in query):
        raise WebPhotoError("WEB_PHOTO_NOT_FOUND")
    # Reject local phone-number-like digit runs (e.g., 89161234567) in addition to shared egress patterns.
    if sum(char.isdigit() for char in query) >= 10:
        raise WebPhotoError("WEB_PHOTO_BLOCKED")
    try:
        ensure_safe_payload(query)
    except SensitiveDataBlocked:
        raise WebPhotoError("WEB_PHOTO_BLOCKED") from None
    if limit <= 0:
        return []

    candidates: list[WebPhotoCandidate] = []
    seen: set[str] = set()
    attempted = failed = 0
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout_seconds
    async with (
        httpx.AsyncClient(timeout=8.0, trust_env=False) if client is None else nullcontext(client)
    ) as remote:
        serper_enabled = isinstance(serper_api_key, str) and bool(serper_api_key.strip())
        hosts = (_SERPER_URL, *_SEARCH_HOSTS) if serper_enabled else _SEARCH_HOSTS
        for host in hosts:
            if host == _COMMONS_HOST and candidates:
                break
            remaining = deadline - clock()
            if remaining <= 0:
                break
            serper = host == _SERPER_URL
            if not serper:
                attempted += 1
            try:
                if serper:
                    # Reserve time for the free cascade when the optional provider stalls.
                    payload = await _search_json(
                        remote, _SERPER_URL, timeout=min(4.0, remaining / 2), query=query, serper_api_key=serper_api_key,
                    )
                    entries = _external_entries(payload, "images")
                elif host == _OPENVERSE_HOST:
                    payload = await _search_json(
                        remote, f"https://{host}/v1/images/", timeout=min(8.0, remaining),
                        params={"q": query, "page_size": "8", "mature": "false"},
                    )
                    entries = _external_entries(payload, "results")
                else:
                    entries = await _search_pages(remote, host, query, timeout=min(8.0, remaining))
            except WebPhotoError:
                if not serper:
                    failed += 1
                continue
            for entry in entries:
                candidate_id = len(candidates) + 1
                if serper or host == _OPENVERSE_HOST:
                    candidate = _external_candidate(entry, candidate_id, serper=serper)
                else:
                    candidate = _candidate(entry, candidate_id, commons=host == _COMMONS_HOST)
                if candidate is not None and candidate.image_url not in seen:
                    candidates.append(candidate)
                    seen.add(candidate.image_url)
                    if len(candidates) == limit:
                        return candidates
            if serper and candidates:
                return candidates
    if not candidates and failed == attempted:
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
    return candidates


def _public_ips(addresses: list[str]) -> list[str]:
    ips = []
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED") from None
        if not _is_public_ip(ip):
            raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
        ips.append(str(ip))
    if not ips:
        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
    return list(dict.fromkeys(ips))


async def _resolve_public_ips(hostname: str) -> list[str]:
    addresses = await asyncio.get_running_loop().getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    return _public_ips([str(address[4][0]) for address in addresses])


async def _send_photo_request(
    client: httpx.AsyncClient, url: str, *, pin_ip: bool, resolver: Callable[[str], Awaitable[list[str]]] | None,
) -> httpx.Response:
    destination = httpx.URL(validate_public_photo_url(url))
    hostname = destination.raw_host.decode("ascii")
    ips = await _resolve_public_ips(hostname) if resolver is None else _public_ips(await resolver(hostname))
    if not pin_ip:
        request = httpx.Request("GET", destination, headers=_REQUEST_HEADERS)
        return await client.send(request, stream=True, auth=None, follow_redirects=False)

    host_header = f"[{hostname}]" if ":" in hostname else hostname
    for ip in ips:
        request = httpx.Request(
            "GET", destination.copy_with(host=ip), headers=_REQUEST_HEADERS | {"Host": host_header},
            extensions={"sni_hostname": hostname},
        )
        try:
            return await client.send(request, stream=True, auth=None, follow_redirects=False)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            continue
    raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")


async def _download_photo_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    pin_ip: bool,
    resolver: Callable[[str], Awaitable[list[str]]] | None,
    max_bytes: int,
    timeout: float,
) -> bytes:
    try:
        async with asyncio.timeout(timeout):
            for hop in range(3):
                response = await _send_photo_request(client, url, pin_ip=pin_ip, resolver=resolver)
                try:
                    if response.status_code not in _REDIRECT_STATUSES:
                        return await _read_body(response, max_bytes=max_bytes)
                    location = response.headers.get("location")
                    if hop == 2 or not location or _has_unsafe_chars(location) or not _safe_path(urlsplit(location).path):
                        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")
                    url = urljoin(url, location)
                finally:
                    await response.aclose()
    except (httpx.InvalidURL, httpx.RemoteProtocolError, ValueError):
        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED") from None
    except (httpx.HTTPError, OSError):
        raise WebPhotoError("WEB_PHOTO_UNAVAILABLE") from None
    raise WebPhotoError("WEB_PHOTO_UNSUPPORTED")


async def download_web_photo(
    candidate: WebPhotoCandidate,
    *,
    max_bytes: int = WEB_PHOTO_MAX_BYTES,
    timeout_seconds: float = 15.0,
    client: httpx.AsyncClient | None = None,
    resolver: Callable[[str], Awaitable[list[str]]] | None = None,
) -> tuple[bytes, str]:
    # Import here because the Business media module depends on the Telegram service.
    from .telegram_business_media import content_type

    log_scope = _search_or_download.set(True)
    try:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        # A pool keyed by IP could reuse a connection whose TLS authenticated a different hostname.
        async with (
            httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_seconds, connect=min(3.0, timeout_seconds)),
                trust_env=False, limits=httpx.Limits(max_keepalive_connections=0),
            ) if client is None else nullcontext(client)
        ) as remote:
            async def download(url: str, *, share: float = 1.0) -> tuple[bytes, str]:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0.01:
                    raise WebPhotoError("WEB_PHOTO_UNAVAILABLE")
                data = await _download_photo_bytes(
                    remote, url, pin_ip=client is None, resolver=resolver,
                    max_bytes=min(max_bytes, WEB_PHOTO_MAX_BYTES), timeout=remaining * share,
                )
                try:
                    return data, content_type("photo", data)
                except HTTPException as exc:
                    if exc.status_code == 415:
                        raise WebPhotoError("WEB_PHOTO_UNSUPPORTED") from None
                    raise

            has_fallback = bool(candidate.fallback_url and candidate.fallback_url != candidate.image_url)
            try:
                return await download(candidate.image_url, share=0.6 if has_fallback else 1.0)
            except WebPhotoError:
                if not has_fallback or not candidate.fallback_url:
                    raise
                return await download(candidate.fallback_url)
    finally:
        _search_or_download.reset(log_scope)
