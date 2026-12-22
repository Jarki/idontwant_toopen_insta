import http.client
import socket
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest
from yt_dlp.utils import DownloadError

import ig_reel_downloader.downloaders.instagram as instagram
from ig_reel_downloader.downloaders.base import (
    DownloadContext,
    ProviderItemRef,
    ResolvedMediaRequest,
)
from ig_reel_downloader.downloaders.instagram import (
    InstagramPostDownloader,
    InstagramReelDownloader,
    InstagramShareDownloader,
)


def make_request(downloader: InstagramReelDownloader, url: str) -> ResolvedMediaRequest:
    ref = ProviderItemRef("instagram", "reel", url.rsplit("/", maxsplit=1)[-1])
    return ResolvedMediaRequest(
        url=url,
        downloader=downloader,
        provider_item_ref=ref,
        normalized_url=url,
    )


def make_post_request(
    downloader: InstagramPostDownloader,
    url: str = "https://www.instagram.com/p/ABC123/",
) -> ResolvedMediaRequest:
    return ResolvedMediaRequest(
        url=url,
        downloader=downloader,
        provider_item_ref=ProviderItemRef("instagram", "post", "ABC123"),
        normalized_url=url,
    )


def test_share_https_handler_uses_supported_urllib_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = instagram._PublicInstagramHTTPSHandler()
    request = urllib.request.Request("https://www.instagram.com/share/example")
    calls = []

    def do_open(connection: object, req: object, **kwargs: object) -> object:
        calls.append((connection, req, kwargs))
        return request

    monkeypatch.setattr(handler, "do_open", do_open)
    assert handler.https_open(request) is request
    assert calls == [
        (instagram._PublicInstagramConnection, request, {"context": handler._context})
    ]


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "fc00::1", "224.0.0.1"],
)
def test_share_dns_rejects_non_public_addresses(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
        ],
    )
    with pytest.raises(OSError):
        instagram._resolve_public_address("instagram.com", 443, 1)


def test_share_connection_pins_public_dns_and_verifies_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    public = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
    private = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))

    def getaddrinfo(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        calls.append((args, kwargs))
        return [private, public]

    class FakeSocket:
        def settimeout(self, timeout: object) -> None:
            calls.append(("timeout", timeout))

        def connect(self, address: object) -> None:
            calls.append(("connect", address))

        def close(self) -> None:
            calls.append("close")

    class FakeContext:
        def wrap_socket(self, sock: object, server_hostname: str) -> object:
            calls.append(("tls", server_hostname))
            return sock

    connection = instagram._PublicInstagramConnection("instagram.com", timeout=5)
    connection._context = FakeContext()  # type: ignore[assignment]
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "socket", lambda *_args: FakeSocket())
    connection.connect()

    assert ("connect", ("8.8.8.8", 443)) in calls
    assert ("tls", "instagram.com") in calls
    assert (
        len(
            [call for call in calls if isinstance(call, tuple) and call[0] == "connect"]
        )
        == 1
    )


def test_share_connection_falls_back_only_to_public_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted: list[object] = []
    closed: list[object] = []
    tls_hosts: list[str] = []
    addresses = [
        (
            socket.AF_INET6,
            socket.SOCK_STREAM,
            6,
            "",
            ("2606:4700:4700::1111", 443, 0, 0),
        ),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
    ]

    class FakeSocket:
        def __init__(self) -> None:
            self.address: object = None

        def settimeout(self, timeout: object) -> None:
            pass

        def connect(self, address: object) -> None:
            self.address = address
            attempted.append(address)
            if len(attempted) == 1:
                raise OSError("unreachable")

        def close(self) -> None:
            closed.append(self.address)

    class FakeContext:
        def wrap_socket(self, sock: object, server_hostname: str) -> object:
            tls_hosts.append(server_hostname)
            return sock

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: addresses)
    monkeypatch.setattr(socket, "socket", lambda *_args: FakeSocket())
    connection = instagram._PublicInstagramConnection("instagram.com", timeout=5)
    connection._context = FakeContext()  # type: ignore[assignment]
    connection.connect()

    assert attempted == [addresses[0][4], addresses[2][4]]
    assert closed == [addresses[0][4]]
    assert tls_hosts == ["instagram.com"]


def test_share_connection_uses_one_deadline_for_dns_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    attempts: list[tuple[object, float]] = []
    addresses = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
    ]

    def resolve(host: str, port: int, timeout: float) -> list[tuple[object, ...]]:
        assert timeout == 5
        clock[0] += 2
        return addresses

    class FakeSocket:
        timeout = 0.0

        def settimeout(self, timeout: float) -> None:
            self.timeout = timeout

        def connect(self, address: object) -> None:
            attempts.append((address, self.timeout))
            clock[0] += 3
            raise OSError("unreachable")

        def close(self) -> None:
            pass

    monkeypatch.setattr(instagram.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(instagram, "_resolve_public_address", resolve)
    monkeypatch.setattr(socket, "socket", lambda *_args: FakeSocket())
    connection = instagram._PublicInstagramConnection("instagram.com", timeout=5)

    with pytest.raises(TimeoutError):
        connection.connect()
    assert attempts == [(addresses[0][4], 3)]


def test_share_dns_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    unblock = threading.Event()
    finished = threading.Event()

    def slow_dns(*args: object, **_kwargs: object) -> list[tuple[object, ...]]:
        try:
            unblock.wait()
            return []
        finally:
            finished.set()

    monkeypatch.setattr(socket, "getaddrinfo", slow_dns)
    try:
        with pytest.raises(OSError):
            instagram._resolve_public_address("instagram.com", 443, 0.01)
    finally:
        unblock.set()
        finished.wait(1)


class _ShareOpener:
    def __init__(self, locations: list[str | Exception]) -> None:
        self.locations = iter(locations)
        self.calls: list[tuple[str, int]] = []

    def open(self, url: str, timeout: int) -> None:
        self.calls.append((url, timeout))
        location = next(self.locations)
        if isinstance(location, Exception):
            raise location
        raise urllib.error.HTTPError(url, 302, "redirect", {"Location": location}, None)


@pytest.mark.parametrize(
    ("share_path", "location", "kind", "normalized"),
    [
        (
            "/share/token/",
            "/reel/ABC123/?igsh=secret",
            "reel",
            "https://www.instagram.com/reel/ABC123",
        ),
        (
            "/share/p/token",
            "https://instagram.com/reels/ABC123/",
            "reel",
            "https://www.instagram.com/reel/ABC123",
        ),
        (
            "/share/reel/token",
            "/p/ABC123/",
            "post",
            "https://www.instagram.com/p/ABC123/",
        ),
    ],
)
def test_share_resolves_using_enabled_destination(
    monkeypatch: pytest.MonkeyPatch,
    share_path: str,
    location: str,
    kind: str,
    normalized: str,
) -> None:
    opener = _ShareOpener([location])
    handlers: list[object] = []

    def build_opener(*args: object) -> _ShareOpener:
        handlers.extend(args)
        return opener

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    reel, post = InstagramReelDownloader(), InstagramPostDownloader()
    downloader = InstagramShareDownloader(reel, post)
    text = f"see https://www.instagram.com{share_path}?igsh=secret now"
    candidate = downloader.extract_candidates(text)[0]
    result = downloader.resolve(candidate)

    assert text[candidate.start : candidate.end] == candidate.url
    assert candidate.local_ref is None
    assert result.request is not None
    assert result.request.downloader is (reel if kind == "reel" else post)
    assert result.request.provider_item_ref == ProviderItemRef(
        "instagram", kind, "ABC123"
    )
    assert result.request.normalized_url == normalized
    assert opener.calls == [(candidate.url, 5)]
    assert isinstance(handlers[0], urllib.request.ProxyHandler)
    assert handlers[0].proxies == {}
    assert isinstance(handlers[1], urllib.request.HTTPRedirectHandler)
    assert handlers[1].redirect_request(None, None, 302, "", {}, location) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://instagram.com/share/token",
        "https://evil.example/share/token",
        "https://instagram.com.evil.example/share/token",
        "https://instagram.com@evil.example/share/token",
        "https://user@instagram.com/share/token",
        "https://instagram.com:443/share/token",
        "https://instagram.com:8443/share/token",
        "https://instagram.com\\\\@evil.example/share/token",
    ],
)
def test_share_rejects_untrusted_initial_url(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    downloader = InstagramShareDownloader(InstagramReelDownloader(), None)
    candidate = downloader.extract_candidates("https://instagram.com/share/token")[0]
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *_args: pytest.fail("unexpected request")
    )

    assert (
        downloader.resolve(replace(candidate, url=url)).failure_reason == "unsupported"
    )


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/reel/ABC",
        "//instagram.com.evil.example/reel/ABC",
        "https://user@instagram.com/reel/ABC",
        "https://instagram.com:443/reel/ABC",
        "http://instagram.com/reel/ABC",
        "/reel/ABC\n",
        "/stories/example/123/",
    ],
)
def test_share_rejects_untrusted_redirect_without_following(
    monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    opener = _ShareOpener([location])
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    downloader = InstagramShareDownloader(InstagramReelDownloader(), None)
    candidate = downloader.extract_candidates("https://instagram.com/share/token")[0]

    assert downloader.resolve(candidate).failure_reason == "unsupported"
    assert len(opener.calls) == 1


def test_share_follows_relative_redirects_and_limits_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opener = _ShareOpener(["/share/next", "/p/ABC/"])
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    post = InstagramPostDownloader()
    downloader = InstagramShareDownloader(None, post)
    candidate = downloader.extract_candidates("https://instagram.com/share/token")[0]

    result = downloader.resolve(candidate)
    assert result.request is not None
    assert result.request.downloader is post
    assert [url for url, _ in opener.calls] == [
        "https://instagram.com/share/token",
        "https://instagram.com/share/next",
    ]

    loop = _ShareOpener(["/share/token"] * 5)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: loop)
    assert downloader.resolve(candidate).failure_reason == "unsupported"
    assert len(loop.calls) == 5


def test_share_rejects_disabled_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _ShareOpener(["/p/ABC/"])
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    downloader = InstagramShareDownloader(InstagramReelDownloader(), None)
    candidate = downloader.extract_candidates("https://instagram.com/share/token")[0]

    assert downloader.resolve(candidate).failure_reason == "unsupported"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("secret"),
        urllib.error.URLError("secret"),
        urllib.error.HTTPError("https://instagram.com", 500, "secret", {}, None),
        http.client.BadStatusLine("secret"),
        http.client.RemoteDisconnected("secret"),
    ],
)
def test_share_network_failures_do_not_log_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    opener = _ShareOpener([error])
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    downloader = InstagramShareDownloader(InstagramReelDownloader(), None)
    candidate = downloader.extract_candidates(
        "https://instagram.com/share/token?igsh=secret"
    )[0]

    result = downloader.resolve(candidate)
    assert result.request is None
    assert result.failure_reason in {"unknown", "unsupported"}
    assert "secret" not in caplog.text


def test_extract_candidates_returns_match_spans_and_local_ref() -> None:
    downloader = InstagramReelDownloader()
    text = "before https://www.instagram.com/reel/ABC-123 after"

    candidates = downloader.extract_candidates(text)

    assert len(candidates) == 1
    assert candidates[0].url == "https://www.instagram.com/reel/ABC-123"
    assert candidates[0].start == text.index("https://")
    assert candidates[0].end == candidates[0].start + len(candidates[0].url)
    assert candidates[0].downloader is downloader
    assert candidates[0].provider == "instagram"
    assert candidates[0].link_type == "reel"
    assert candidates[0].normalized_url == candidates[0].url
    assert candidates[0].local_ref is not None
    assert candidates[0].local_ref.provider == "instagram"
    assert candidates[0].local_ref.media_kind == "reel"
    assert candidates[0].local_ref.provider_item_id == "ABC-123"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.instagram.com/reel/DFvr8JTuscr", "DFvr8JTuscr"),
        ("https://www.instagram.com/reel/DGcc6bHIKFY", "DGcc6bHIKFY"),
        ("https://www.instagram.com/reel/DJcm-GGRTJq/", "DJcm-GGRTJq"),
        ("https://www.instagram.com/reel/D?", "D"),
    ],
)
def test_resolve_extracts_current_reel_ids(
    url: str,
    expected: str,
) -> None:
    downloader = InstagramReelDownloader()
    text = f"see {url}"

    candidate = downloader.extract_candidates(text)[0]
    result = downloader.resolve(candidate)

    assert result.request is not None
    ref = result.request.provider_item_ref
    assert ref.provider == "instagram"
    assert ref.media_kind == "reel"
    assert ref.provider_item_id == expected
    assert ref.media_id == f"instagram:reel:{expected}"


@pytest.mark.parametrize(
    ("url", "kind", "expected"),
    [
        (
            "https://www.instagram.com/reels/ABC123/",
            "reel",
            "https://www.instagram.com/reel/ABC123",
        ),
        (
            "https://instagram.com/reel/ABC123/?igsh=example",
            "reel",
            "https://www.instagram.com/reel/ABC123",
        ),
        (
            "https://instagram.com/reels/ABC123/",
            "reel",
            "https://www.instagram.com/reel/ABC123",
        ),
        (
            "https://instagram.com/p/ABC123/?igsh=example",
            "post",
            "https://www.instagram.com/p/ABC123/",
        ),
    ],
)
def test_instagram_shared_direct_url_variants(
    url: str, kind: str, expected: str
) -> None:
    downloader = (
        InstagramReelDownloader() if kind == "reel" else InstagramPostDownloader()
    )
    candidate = downloader.extract_candidates(url)[0]
    result = downloader.resolve(candidate)

    assert result.request is not None
    assert result.request.normalized_url == expected
    assert result.request.provider_item_ref == ProviderItemRef(
        "instagram", kind, "ABC123"
    )


def test_instagram_reel_audio_url_is_not_a_reel() -> None:
    assert (
        InstagramReelDownloader().extract_candidates(
            "https://www.instagram.com/reels/audio/123/"
        )
        == []
    )


def test_extract_candidates_rejects_non_reel_url() -> None:
    downloader = InstagramReelDownloader()

    assert downloader.extract_candidates("https://www.instagram.com/p/ABC") == []


def test_instagram_post_extracts_and_normalizes_url() -> None:
    downloader = InstagramPostDownloader()
    text = "post https://www.instagram.com/p/ABC-123/?igsh=track&utm_source=x#frag now"

    candidates = downloader.extract_candidates(text)

    assert len(candidates) == 1
    assert (
        candidates[0].url
        == "https://www.instagram.com/p/ABC-123/?igsh=track&utm_source=x#frag"
    )
    assert candidates[0].normalized_url == "https://www.instagram.com/p/ABC-123/"
    assert candidates[0].local_ref == ProviderItemRef("instagram", "post", "ABC-123")


@pytest.mark.parametrize(
    "text",
    [
        "https://www.instagram.com/reel/ABC123/",
        "https://www.instagram.com/stories/user/123/",
        "https://www.instagram.com/explore/tags/test/",
        "https://example.com/p/ABC123/",
        "https://www.instagram.com/p/",
    ],
)
def test_instagram_post_rejects_non_post_urls(text: str) -> None:
    downloader = InstagramPostDownloader()

    assert downloader.extract_candidates(text) == []


def test_instagram_post_rejects_extra_path_segments() -> None:
    downloader = InstagramPostDownloader()

    assert (
        downloader.extract_candidates("https://www.instagram.com/p/ABC123/extra") == []
    )


@pytest.mark.parametrize("cookies_provided", [False, True])
def test_download_maps_ytdlp_info_to_media_item(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookies_provided: bool,
) -> None:
    calls: list[object] = []

    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            calls.append(options)

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            assert url == "https://www.instagram.com/reel/ABC123"
            assert download is False
            return {
                "id": "ABC123",
                "title": "Title",
                "description": "Description",
                "view_count": 120,
                "like_count": 12,
                "comment_count": 0,
                "comments": [{"text": "nice"}],
                "channel": "alice",
                "uploader": "Alice",
                "timestamp": 1_700_000_000,
                "duration": 9.5,
                "filesize": 1234,
                "width": 1080,
                "height": 1920,
                "ext": "mp4",
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / "instagram" / "reel" / "ABC123" / "ABC123.mp4")

        def download(self, urls: list[str]) -> None:
            calls.append(urls)

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    cookie_path = tmp_path / "cookies.txt"
    # Invalid contents also catch attempts to load the supplied file.
    cookie_path.write_text("must not be read")
    downloader = InstagramReelDownloader(
        cookie_filepath=cookie_path if cookies_provided else None
    )

    result = downloader.download(
        make_request(downloader, "https://www.instagram.com/reel/ABC123"),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.id == "instagram:reel:ABC123"
    assert result.media.provider == "instagram"
    assert result.media.media_kind == "reel"
    assert result.media.provider_item_id == "ABC123"
    assert result.media.metadata == {
        "view_count": 120,
        "like_count": 12,
        "comment_count": 0,
        "channel": "alice",
        "uploader": "Alice",
        "timestamp": 1_700_000_000,
    }
    assert calls[0] == {
        "outtmpl": str(tmp_path / "instagram" / "reel" / "ABC123" / "%(id)s.%(ext)s"),
        "format": "best",
        "quiet": True,
    }
    assert result.media.assets[0].asset_type == "video"
    assert result.media.assets[0].filepath == str(
        tmp_path / "instagram" / "reel" / "ABC123" / "ABC123.mp4"
    )


@pytest.mark.parametrize("cookies_provided", [False, True])
def test_instagram_post_download_maps_mixed_carousel_assets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookies_provided: bool,
) -> None:
    instances: list[object] = []
    downloaded_images: list[tuple[str, Path, Path | None]] = []

    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            assert "cookiefile" not in options
            self.options = options
            self.processed_infos: list[dict[str, object]] = []
            instances.append(self)

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            assert url == "https://www.instagram.com/p/ABC123/"
            assert download is False
            return {
                "id": "ABC123",
                "title": "Post title",
                "description": "Post description",
                "like_count": 5,
                "entries": [
                    {
                        "id": "child1",
                        "thumbnails": [
                            {
                                "url": "https://cdn.example/child1-low.jpg",
                                "width": 320,
                                "height": 240,
                                "ext": "jpg",
                            },
                            {
                                "url": "https://cdn.example/child1-high.webp",
                                "width": 800,
                                "height": 600,
                                "ext": "webp",
                            },
                        ],
                    },
                    {
                        "id": "child2",
                        "ext": "mp4",
                        "formats": [
                            {
                                "url": "https://cdn.example/child2.mp4",
                                "ext": "mp4",
                                "vcodec": "h264",
                            }
                        ],
                        "width": 1080,
                        "height": 1920,
                        "duration": 7,
                    },
                ],
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.{info.get('ext', 'mp4')}")

        def process_info(self, info: dict[str, object]) -> None:
            self.processed_infos.append(info)

    def fake_download_image_file(
        url: str,
        filepath: Path,
        *,
        cookie_filepath: Path | None,
    ) -> None:
        downloaded_images.append((url, filepath, cookie_filepath))
        filepath.write_bytes(b"image-bytes")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram._download_image_file",
        fake_download_image_file,
    )
    cookie_path = tmp_path / "cookies.txt"
    # Invalid contents also catch attempts to load the supplied file.
    cookie_path.write_text("must not be read")
    downloader = InstagramPostDownloader(
        cookie_filepath=cookie_path if cookies_provided else None
    )

    result = downloader.download(
        make_post_request(downloader),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.id == "instagram:post:ABC123"
    assert [asset.asset_type for asset in result.media.assets] == ["image", "video"]
    assert [asset.asset_index for asset in result.media.assets] == [0, 1]
    assert result.media.assets[0].filepath == str(tmp_path / "child1.webp")
    assert result.media.assets[0].width == 800
    assert result.media.assets[0].height == 600
    assert result.media.assets[0].file_size_bytes == len(b"image-bytes")
    assert result.media.assets[1].filepath == str(tmp_path / "child2.mp4")
    assert downloaded_images == [
        ("https://cdn.example/child1-high.webp", tmp_path / "child1.webp", None)
    ]
    assert len(instances) == 2
    extract_ydl = instances[0]
    download_ydl = instances[1]
    assert extract_ydl.options == {
        "outtmpl": str(tmp_path / "instagram" / "post" / "ABC123" / "%(id)s.%(ext)s"),
        "quiet": True,
        "ignore_no_formats_error": True,
    }
    assert download_ydl.options == {
        "outtmpl": str(tmp_path / "instagram" / "post" / "ABC123" / "%(id)s.%(ext)s"),
        "format": "best",
        "quiet": True,
    }
    assert len(download_ydl.processed_infos) == 1
    assert download_ydl.processed_infos[0]["id"] == "child2"


def test_instagram_post_download_maps_single_image_asset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    downloaded_images: list[tuple[str, Path]] = []

    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            self.options = options

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "ABC123",
                "title": "Image post",
                "thumbnails": [
                    {
                        "url": "https://cdn.example/post-image.jpg?width=1080",
                        "width": 1080,
                        "height": 1080,
                    }
                ],
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.{info.get('ext', 'mp4')}")

        def process_info(self, info: dict[str, object]) -> None:
            raise AssertionError("single-image posts must not use video download")

    def fake_download_image_file(
        url: str,
        filepath: Path,
        *,
        cookie_filepath: Path | None,
    ) -> None:
        assert cookie_filepath is None
        downloaded_images.append((url, filepath))
        filepath.write_bytes(b"image")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram._download_image_file",
        fake_download_image_file,
    )
    downloader = InstagramPostDownloader()

    result = downloader.download(
        make_post_request(downloader),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.failure_reason is None
    assert result.media is not None
    assert [asset.asset_type for asset in result.media.assets] == ["image"]
    assert result.media.assets[0].filepath == str(tmp_path / "ABC123.jpg")
    assert result.media.assets[0].width == 1080
    assert result.media.assets[0].height == 1080
    assert downloaded_images == [
        ("https://cdn.example/post-image.jpg?width=1080", tmp_path / "ABC123.jpg")
    ]


def test_instagram_post_download_maps_single_video_asset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    processed_infos: list[dict[str, object]] = []

    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            self.options = options

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "ABC123",
                "title": "Video post",
                "ext": "mp4",
                "formats": [
                    {
                        "url": "https://cdn.example/post-video.mp4",
                        "ext": "mp4",
                        "vcodec": "h264",
                    }
                ],
                "duration": 4.5,
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.{info.get('ext', 'mp4')}")

        def process_info(self, info: dict[str, object]) -> None:
            processed_infos.append(info)

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = InstagramPostDownloader()

    result = downloader.download(
        make_post_request(downloader),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.failure_reason is None
    assert result.media is not None
    assert [asset.asset_type for asset in result.media.assets] == ["video"]
    assert result.media.assets[0].filepath == str(tmp_path / "ABC123.mp4")
    assert result.media.assets[0].duration_seconds == 4.5
    assert len(processed_infos) == 1
    assert processed_infos[0]["id"] == "ABC123"


def test_instagram_post_download_returns_unknown_for_empty_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            self.options = options

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {"id": "ABC123", "entries": []}

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.{info.get('ext', 'mp4')}")

        def process_info(self, info: dict[str, object]) -> None:
            raise AssertionError("empty post entries have no video asset to download")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = InstagramPostDownloader()

    result = downloader.download(
        make_post_request(downloader),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.media is None
    assert result.failure_reason == "unknown"


@pytest.mark.parametrize("cookies_provided", [False, True])
def test_instagram_post_download_returns_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookies_provided: bool,
) -> None:
    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            assert "cookiefile" not in options
            self.options = options

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            raise DownloadError(
                "Instagram sent an empty media response. "
                "Use --cookies for the authentication."
            )

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    cookie_path = tmp_path / "cookies.txt"
    # Invalid contents also catch attempts to load the supplied file.
    cookie_path.write_text("must not be read")
    downloader = InstagramPostDownloader(
        cookie_filepath=cookie_path if cookies_provided else None
    )

    result = downloader.download(
        make_post_request(downloader),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.media is None
    assert result.failure_reason == "auth"


@pytest.mark.parametrize("cookies_provided", [False, True])
def test_download_returns_auth_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cookies_provided: bool,
) -> None:
    class FakeYoutubeDL:
        def __init__(self, options: dict[str, object]) -> None:
            assert "cookiefile" not in options

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            raise DownloadError(
                "Instagram sent an empty media response. "
                "Use --cookies for the authentication."
            )

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.instagram.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    cookie_path = tmp_path / "cookies.txt"
    # Invalid contents also catch attempts to load the supplied file.
    cookie_path.write_text("must not be read")
    downloader = InstagramReelDownloader(
        cookie_filepath=cookie_path if cookies_provided else None
    )

    result = downloader.download(
        make_request(downloader, "https://www.instagram.com/reel/ABC123"),
        DownloadContext(output_dir=tmp_path),
    )

    assert result.media is None
    assert result.failure_reason == "auth"
