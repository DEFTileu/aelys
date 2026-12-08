import asyncio
import json
import logging
import socket
import ssl

import httpcore
import httpx
import pytest
from app.integrations.telegram_web_photo import (
    WEB_PHOTO_MAX_API_BYTES,
    WEB_PHOTO_MAX_BYTES,
    WebPhotoCandidate,
    WebPhotoError,
    download_web_photo,
    search_web_photos,
    validate_public_photo_url,
    validate_web_photo_url,
)

MEDIA = "https://upload.wikimedia.org/wikipedia/commons"
THUMB = f"{MEDIA}/thumb/a/ab/Cat.jpg/1280px-Cat.jpg"
ORIGINAL = f"{MEDIA}/a/ab/Cat.jpg"
PAGE = "https://ru.wikipedia.org/wiki/Кошка"
OPENVERSE = "api.openverse.org"
SERPER = "google.serper.dev"
PUBLIC_DNS_IP = "93.184.215.14"
JPEG = b"\xff\xd8\xffpayload"


def candidate(url=THUMB):
    return WebPhotoCandidate(1, "Cat", PAGE, url)


def wiki_page(title="Кошка", thumbnail=THUMB, *, page_url=PAGE, width=1280, height=834, original=None):
    page = {
        "title": title,
        "fullurl": page_url,
        "thumbnail": {"source": thumbnail, "width": width, "height": height},
    }
    if original is not None:
        page["original"] = {"source": original, "width": 4680, "height": 2990}
    return page


def pages(*entries):
    return httpx.Response(200, json={"query": {"pages": entries}})


def mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


async def public_dns(hostname):
    return [PUBLIC_DNS_IP]


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.read_count = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    async def aclose(self):
        self.closed = True


async def test_russian_wikipedia_hit_prefers_thumbnail_and_stops(caplog):
    requests = []

    def handler(request):
        requests.append(request)
        return pages(wiki_page(original=ORIGINAL))

    with caplog.at_level(logging.INFO, logger="httpx"):
        async with mock_client(handler) as client:
            assert await search_web_photos("  кошка  ", limit=1, client=client) == [
                WebPhotoCandidate(1, "Кошка", PAGE, THUMB, 1280, 834),
            ]
    request, = requests
    assert (request.method, request.url.scheme, request.url.host, request.url.path) == (
        "GET", "https", "ru.wikipedia.org", "/w/api.php",
    )
    assert dict(request.url.params) == {
        "action": "query", "format": "json", "formatversion": "2", "generator": "search",
        "gsrsearch": "кошка", "gsrlimit": "6", "prop": "pageimages|info", "inprop": "url",
        "piprop": "thumbnail|original", "pithumbsize": "1280",
    }
    assert request.headers["user-agent"] == "AelysBot/1.0 (+https://github.com/DEFTileu/aelys)"
    assert not caplog.records


async def test_english_wikipedia_fills_partial_results_without_duplicates():
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "ru.wikipedia.org":
            return pages(wiki_page())
        return pages(
            wiki_page("Duplicate"),
            wiki_page("a" * 161, None, page_url="https://external.test/wiki/Cat", original=ORIGINAL),
        )

    async with mock_client(handler) as client:
        assert await search_web_photos("cat", limit=2, client=client) == [
            WebPhotoCandidate(1, "Кошка", PAGE, THUMB, 1280, 834),
            WebPhotoCandidate(2, "a" * 160, "", ORIGINAL, 4680, 2990),
        ]
    assert hosts == ["ru.wikipedia.org", "en.wikipedia.org"]


async def test_commons_fallback_skips_svg_external_and_tiny_images():
    requests = []
    commons_page = "https://commons.wikimedia.org/wiki/File:Cat.jpg"
    second_photo = f"{MEDIA}/b/bc/Lion.png"

    def handler(request):
        requests.append(request)
        if request.url.host == OPENVERSE:
            return httpx.Response(200, json={"results": []})
        if request.url.host != "commons.wikimedia.org":
            return pages(
                wiki_page(thumbnail=f"{MEDIA}/cat.%53vg?x=1"),
                wiki_page(thumbnail="https://upload.wikimedia.org.example.com/cat.jpg"),
                wiki_page(height=119),
                wiki_page(thumbnail=f"{MEDIA}/../cat.jpg"),
            )
        return pages(
            {"title": "File:Cat.svg", "imageinfo": [{"mime": "image/svg+xml", "thumburl": THUMB}]},
            {"title": "File:Invalid.jpg", "imageinfo": [{"mime": "image/jpeg", "url": "https://other.test/cat.jpg"}]},
            {"title": "File:Cat.jpg", "imageinfo": [{
                "mime": "image/jpeg", "thumburl": THUMB, "url": ORIGINAL, "descriptionurl": commons_page,
                "thumbwidth": 1280, "thumbheight": 834, "width": 4680, "height": 2990,
            }]},
            {"title": "File:Lion.png", "imageinfo": [{"mime": "image/png", "url": second_photo}]},
        )

    async with mock_client(handler) as client:
        assert await search_web_photos("cat", client=client) == [
            WebPhotoCandidate(1, "File:Cat.jpg", commons_page, THUMB, 1280, 834),
            WebPhotoCandidate(2, "File:Lion.png", "", second_photo),
        ]
    assert [request.url.host for request in requests] == ["ru.wikipedia.org", "en.wikipedia.org", OPENVERSE, "commons.wikimedia.org"]
    assert dict(requests[-1].url.params) == {
        "action": "query", "format": "json", "formatversion": "2", "generator": "search",
        "gsrsearch": "cat", "gsrlimit": "6", "gsrnamespace": "6", "prop": "imageinfo",
        "iiprop": "url|mime|size", "iiurlwidth": "1280",
    }


@pytest.mark.parametrize("query", ["token: example-secret", "+7 701 123 45 67", "person@example.com"])
async def test_search_blocks_sensitive_queries_before_network(query):
    async with mock_client(lambda request: pytest.fail("unexpected request")) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_BLOCKED$"):
            await search_web_photos(query, client=client)


@pytest.mark.parametrize("query", ["   ", "😺?!", "a" * 121])
async def test_search_rejects_invalid_queries_before_network(query):
    async with mock_client(lambda request: pytest.fail("unexpected request")) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_NOT_FOUND$"):
            await search_web_photos(query, client=client)


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("failure", ["malformed", "network", "timeout", "redirect", "oversize"])
async def test_search_sanitizes_failures_and_preserves_earlier_results(partial, failure):
    hosts = []
    streams = []

    def handler(request):
        hosts.append(request.url.host)
        if partial and request.url.host == "ru.wikipedia.org":
            return pages(wiki_page())
        if failure == "network":
            raise httpx.ConnectError(str(request.url), request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout(str(request.url), request=request)
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.com/private"})
        if failure == "oversize":
            stream = Stream(b"x" * WEB_PHOTO_MAX_API_BYTES, b"y", b"unread")
            streams.append(stream)
            return httpx.Response(200, stream=stream)
        return httpx.Response(200, content=b"{invalid")

    async with mock_client(handler) as client:
        if partial:
            assert await search_web_photos("cat", client=client) == [
                WebPhotoCandidate(1, "Кошка", PAGE, THUMB, 1280, 834),
            ]
        else:
            with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNAVAILABLE$"):
                await search_web_photos("cat", client=client)
    assert hosts == (
        ["ru.wikipedia.org", "en.wikipedia.org", OPENVERSE]
        if partial else ["ru.wikipedia.org", "en.wikipedia.org", OPENVERSE, "commons.wikimedia.org"]
    )
    if failure == "oversize":
        assert streams and all(stream.read_count == 2 and stream.closed for stream in streams)


async def test_search_orders_pages_by_mediawiki_index_and_falls_back_on_ru_outage():
    def handler(request):
        if request.url.host == "ru.wikipedia.org":
            raise httpx.ConnectError("ru down", request=request)
        if request.url.host == "en.wikipedia.org":
            first = wiki_page(title="Older loosely related", thumbnail=f"{MEDIA}/old.jpg") | {"index": 3}
            best = wiki_page(title="Best exact match", thumbnail=f"{MEDIA}/best.jpg") | {"index": 1}
            second = wiki_page(title="Second match", thumbnail=f"{MEDIA}/second.jpg") | {"index": 2}
            return pages(first, second, best)
        pytest.fail("commons should not be queried once en returns candidates")

    async with mock_client(handler) as client:
        found = await search_web_photos("Eiffel Tower", limit=2, client=client)
    assert [(c.candidate_id, c.title) for c in found] == [(1, "Best exact match"), (2, "Second match")]


@pytest.mark.parametrize("query", ["89161234567", "8 916 123-45-67"])
async def test_search_blocks_local_phone_numbers(query):
    async with mock_client(lambda request: pytest.fail("unexpected request")) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_BLOCKED$"):
            await search_web_photos(query, client=client)


async def test_serper_hit_is_exclusive_and_quiet(caplog):
    key = "synthetic-serper-key"
    query = "striped cat"
    image = "https://images.example.com/cat.jpg"
    thumb = "https://thumbnails.example.com/cat.jpg"
    landing = "https://example.com/gallery"

    def handler(request):
        assert request.method == "POST"
        assert str(request.url) == f"https://{SERPER}/images"
        assert request.headers["x-api-key"] == key
        assert request.headers["content-type"] == "application/json"
        assert request.headers["user-agent"].startswith("AelysBot/")
        assert json.loads(request.content) == {"q": query, "num": 8}
        logging.getLogger("httpcore.http11").debug("internal diagnostic %s %s", key, query)
        return httpx.Response(200, json={"images": [
            None,
            {"imageUrl": "https://host.local/cat.jpg"},
            {"imageUrl": "https://images.example.com/cat.SVG?size=large"},
            {"imageUrl": image, "imageWidth": 119},
            {"imageUrl": image, "title": "Cat", "imageWidth": 640, "imageHeight": 480, "thumbnailUrl": thumb, "link": landing},
            {"imageUrl": image, "title": "Duplicate"},
        ]})

    with caplog.at_level(logging.DEBUG):
        async with mock_client(handler) as client:
            assert await search_web_photos(query, serper_api_key=key, client=client) == [
                WebPhotoCandidate(1, "Cat", landing, image, 640, 480, "Google Images", thumb),
            ]
    assert not caplog.records


@pytest.mark.parametrize("failure", [401, 403, 429, "network", "timeout", "malformed", "empty", "oversize"])
async def test_serper_failure_falls_back_within_the_shared_deadline(failure):
    hosts = []

    async def handler(request):
        hosts.append(request.url.host)
        if request.url.host == SERPER:
            if failure == "network":
                raise httpx.ConnectError("private request details", request=request)
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "malformed":
                return httpx.Response(200, json={"images": {}})
            if failure == "empty":
                return httpx.Response(200, json={"images": [{"imageUrl": "http://example.com/cat.jpg"}]})
            if failure == "oversize":
                return httpx.Response(200, stream=Stream(b"x" * WEB_PHOTO_MAX_API_BYTES, b"y"))
            return httpx.Response(failure)
        assert "x-api-key" not in request.headers
        return pages(wiki_page())

    async with mock_client(handler) as client:
        found = await search_web_photos(
            "striped cat", limit=1, timeout_seconds=0.1, serper_api_key="synthetic-key", client=client,
        )
    assert found == [WebPhotoCandidate(1, "Кошка", PAGE, THUMB, 1280, 834)]
    assert hosts == [SERPER, "ru.wikipedia.org"]


async def test_openverse_with_no_key_fills_partial_results():
    hosts = []
    image = "https://images.example.com/cat.jpg"
    thumb = "https://images.example.com/thumb.jpg"

    def handler(request):
        hosts.append(request.url.host)
        assert "x-api-key" not in request.headers
        if request.url.host == "ru.wikipedia.org":
            return pages(wiki_page())
        if request.url.host == "en.wikipedia.org":
            return pages()
        assert str(request.url).partition("?")[0] == f"https://{OPENVERSE}/v1/images/"
        assert dict(request.url.params) == {"q": "cat", "page_size": "8", "mature": "false"}
        return httpx.Response(200, json={"results": [
            {"url": "https://images.example.com/icon.svg"},
            {"url": image, "height": 32},
            {"url": image, "title": "Black cat", "width": 800, "height": 600,
             "foreign_landing_url": "http://example.com/cat", "thumbnail": thumb},
            {"url": "https://images.example.com/cat2.jpg", "title": "White cat",
             "foreign_landing_url": "https://example.com/cat2", "thumbnail": "https://10.0.0.1/cat2"},
        ]})

    async with mock_client(handler) as client:
        assert await search_web_photos("cat", client=client) == [
            WebPhotoCandidate(1, "Кошка", PAGE, THUMB, 1280, 834),
            WebPhotoCandidate(2, "Black cat", "", image, 800, 600, "Openverse", thumb),
            WebPhotoCandidate(3, "White cat", "https://example.com/cat2", "https://images.example.com/cat2.jpg",
                              source="Openverse"),
        ]
    assert hosts == ["ru.wikipedia.org", "en.wikipedia.org", OPENVERSE]


@pytest.mark.parametrize("url", [
    "http://upload.wikimedia.org/photo.jpg",
    "https://127.0.0.1/photo.jpg",
    "https://127.1/photo.jpg",
    "https://10.0.0.1/photo.jpg",
    "https://169.254.169.254/photo.jpg",
    "https://[::1]/photo.jpg",
    "https://[::ffff:127.0.0.1]/photo.jpg",
    "https://[64:ff9b::a00:1]/photo.jpg",
    "https://localhost/photo.jpg",
    "https://image.localhost/photo.jpg",
    "https://host.local/photo.jpg",
    "https://host.internal/photo.jpg",
    "https://host.home.arpa/photo.jpg",
    "https://intranet/photo.jpg",
    "https://224.0.0.1/photo.jpg",
    "https://upload.wikimedia.org@evil.test/photo.jpg",
    "https://user:pass@upload.wikimedia.org/photo.jpg",
    "https://upload.wikimedia.org:443/photo.jpg",
    "https://upload.wikimedia.org:8443/photo.jpg",
    "https://upload.wikimedia.org:/photo.jpg",
    "https://upload.wikimedia.org./photo.jpg",
    "https://upload.wikimedia.org\\@evil.test/photo.jpg",
    f"{MEDIA}/a b.jpg",
    f"{MEDIA}/a\nb.jpg",
    f"{MEDIA}/a%00b.jpg",
    f"{MEDIA}/./photo.jpg",
    f"{MEDIA}/%2e%2e%2fphoto.jpg",
    f"{MEDIA}/%5cphoto.jpg",
    f"{MEDIA}/{'a' * 2048}.jpg",
])
async def test_download_rejects_unsafe_urls_before_network(url):
    with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
        validate_public_photo_url(url)
    async with mock_client(lambda request: pytest.fail("unexpected request")) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate(url), client=client, resolver=public_dns)


@pytest.mark.parametrize(("data", "mime_type"), [
    (b"\xff\xd8\xffpayload", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\npayload", "image/png"),
    (b"GIF89apayload", "image/gif"),
    (b"RIFFabcdWEBPpayload", "image/webp"),
])
async def test_download_uses_magic_bytes_instead_of_extension_or_content_type(data, mime_type):
    url = f"{MEDIA}/%D0%9A%D0%BE%D1%88%D0%BA%D0%B0.jpg?x=1"
    assert validate_web_photo_url(url) == url
    stream = Stream(data[:2], data[2:])

    def handler(request):
        assert str(request.url) == url
        assert request.headers["accept-encoding"] == "identity"
        assert request.headers["user-agent"] == "AelysBot/1.0 (+https://github.com/DEFTileu/aelys)"
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        return httpx.Response(
            200, headers={"Content-Type": "text/html", "Content-Length": str(len(data))}, stream=stream,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), auth=("user", "password"),
        cookies={"secret": "value"}, headers={"Authorization": "Bearer private"},
    ) as client:
        assert await download_web_photo(candidate(url), max_bytes=len(data), client=client, resolver=public_dns) == (data, mime_type)
    assert stream.closed


async def test_download_rejects_html_disguised_as_image():
    async with mock_client(lambda request: httpx.Response(
        200, headers={"Content-Type": "image/jpeg"}, content=b"<html>not an image</html>",
    )) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate(), client=client, resolver=public_dns)


@pytest.mark.parametrize(("headers", "status", "code", "reads"), [
    ({}, 200, "WEB_PHOTO_TOO_LARGE", 2),
    ({"Content-Length": "1"}, 200, "WEB_PHOTO_TOO_LARGE", 2),
    ({"Content-Length": "9"}, 200, "WEB_PHOTO_TOO_LARGE", 0),
    ({"Content-Length": "-1"}, 200, "WEB_PHOTO_UNAVAILABLE", 0),
    ({"Content-Encoding": "gzip"}, 200, "WEB_PHOTO_UNAVAILABLE", 0),
    ({"Content-Encoding": "br"}, 200, "WEB_PHOTO_UNAVAILABLE", 0),
    ({"Location": "http://localhost/photo.jpg"}, 302, "WEB_PHOTO_UNSUPPORTED", 0),
])
async def test_download_stops_on_stream_limit_and_disallowed_responses(headers, status, code, reads):
    stream = Stream(b"1234", b"56789", b"unread")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, headers=headers, stream=stream)

    async with mock_client(handler) as client:
        with pytest.raises(WebPhotoError, match=f"^{code}$"):
            await download_web_photo(candidate(), max_bytes=8, client=client, resolver=public_dns)
    assert len(seen) == 1
    assert (stream.read_count, stream.closed) == (reads, True)


async def test_download_deadline_covers_stream_and_closes_response():
    class BlockingStream(Stream):
        async def __aiter__(self):
            yield b"\xff\xd8\xff"
            await asyncio.Event().wait()

    stream = BlockingStream()
    async with mock_client(lambda request: httpx.Response(200, stream=stream)) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNAVAILABLE$"):
            await download_web_photo(candidate(), timeout_seconds=0.02, client=client, resolver=public_dns)
    assert stream.closed


@pytest.mark.parametrize("private_ip", ["127.0.0.1", "10.1.2.3", "::ffff:127.0.0.1"])
async def test_download_rejects_any_private_dns_answer(monkeypatch, private_ip):
    async def getaddrinfo(hostname, port, *, type):
        assert (hostname, port, type) == ("images.example.com", 443, socket.SOCK_STREAM)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (PUBLIC_DNS_IP, port)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (private_ip, port)),
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", getaddrinfo)
    async with mock_client(lambda request: pytest.fail("unsafe transport request")) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate("https://images.example.com/photo"), client=client)


@pytest.mark.parametrize("location", ["https://169.254.169.254/private", "http://images.example.com/photo",
                                      "https://images.example.com:8443/photo", "https://[invalid/photo"])
async def test_download_rejects_unsafe_redirect_locations(location):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": location})

    async with mock_client(handler) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate(), client=client, resolver=public_dns)
    assert len(requests) == 1


async def test_download_revalidates_dns_for_relative_redirects():
    answers = iter([[PUBLIC_DNS_IP], ["10.1.2.3"]])
    requests = []

    async def resolver(hostname):
        assert hostname == "upload.wikimedia.org"
        return next(answers)

    def handler(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "/redirected.jpg"})

    async with mock_client(handler) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate(), client=client, resolver=resolver)
    assert len(requests) == 1


async def test_download_stops_before_third_redirect():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(308, headers={"Location": f"/redirected-{len(requests)}.jpg"})

    async with mock_client(handler) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_UNSUPPORTED$"):
            await download_web_photo(candidate(), client=client, resolver=public_dns)
    assert len(requests) == 3


async def test_default_downloader_pins_ip_and_verifies_each_redirect_hostname(monkeypatch, caplog):
    targets = []
    tls_hosts = []
    wire_requests = []
    dns_hosts = []

    class Connection(httpcore.AsyncNetworkStream):
        def __init__(self, reply):
            self.reply = reply

        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.check_hostname and ssl_context.verify_mode == ssl.CERT_REQUIRED
            # httpcore / anyio requires server_hostname to be str, not bytes.
            assert isinstance(server_hostname, str)
            tls_hosts.append(server_hostname)
            return self

        async def read(self, max_bytes, timeout=None):
            reply, self.reply = self.reply, b""
            return reply

        async def write(self, buffer, timeout=None):
            if buffer:
                wire_requests.append(buffer)

        async def aclose(self):
            pass

    async def connect_tcp(self, host, port, **kwargs):
        targets.append((host, port))
        if len(targets) == 1:
            return Connection(b"HTTP/1.1 302 Found\r\nLocation: https://cdn.example.com/new.jpg\r\nContent-Length: 0\r\n\r\n")
        return Connection(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n" + JPEG)

    async def resolver(hostname):
        dns_hosts.append(hostname)
        return [PUBLIC_DNS_IP]

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
    with caplog.at_level(logging.DEBUG):
        assert await download_web_photo(
            candidate("https://images.example.com/cat.jpg?version=42"), resolver=resolver,
        ) == (JPEG, "image/jpeg")
    assert dns_hosts == ["images.example.com", "cdn.example.com"]
    assert targets == [(PUBLIC_DNS_IP, 443), (PUBLIC_DNS_IP, 443)]
    assert tls_hosts == ["images.example.com", "cdn.example.com"]
    assert wire_requests[0].startswith(b"GET /cat.jpg?version=42 HTTP/1.1\r\nHost: images.example.com\r\n")
    assert wire_requests[1].startswith(b"GET /new.jpg HTTP/1.1\r\nHost: cdn.example.com\r\n")
    assert not any(record.name.startswith(("httpx", "httpcore")) for record in caplog.records)


@pytest.mark.parametrize("failure", [403, "html", "timeout"])
async def test_download_falls_back_to_valid_thumbnail(failure):
    image = "https://images.example.com/cat.jpg"
    thumbnail = "https://thumb.example.com/cat.jpg"
    requests = []

    async def handler(request):
        requests.append(str(request.url))
        if str(request.url) == image:
            if failure == "html":
                return httpx.Response(200, content=b"<html>blocked</html>")
            if failure == "timeout":
                await asyncio.Event().wait()
            return httpx.Response(failure)
        return httpx.Response(200, content=JPEG)

    async with mock_client(handler) as client:
        assert await download_web_photo(
            WebPhotoCandidate(1, "Cat", "", image, fallback_url=thumbnail),
            timeout_seconds=0.05, client=client, resolver=public_dns,
        ) == (JPEG, "image/jpeg")
    assert requests == [image, thumbnail]


async def test_download_enforces_four_mib_ceiling_without_content_length():
    stream = Stream(JPEG + b"x" * (WEB_PHOTO_MAX_BYTES - len(JPEG)), b"y", b"unread")
    async with mock_client(lambda request: httpx.Response(200, stream=stream)) as client:
        with pytest.raises(WebPhotoError, match="^WEB_PHOTO_TOO_LARGE$"):
            await download_web_photo(candidate(), client=client, resolver=public_dns, max_bytes=WEB_PHOTO_MAX_BYTES + 1)
    assert (stream.read_count, stream.closed) == (2, True)
