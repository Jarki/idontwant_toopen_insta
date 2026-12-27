import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.utils import DownloadError

from ig_reel_downloader.constants import X_PAGE_METADATA_VERSION
from ig_reel_downloader.downloaders.base import (
    DownloadContext,
    ProviderItemRef,
    ResolvedMediaRequest,
)
from ig_reel_downloader.downloaders.x import (
    MAX_X_IMAGE_BYTES,
    MAX_X_VIDEO_BYTES,
    X_VIDEO_FORMAT,
    UnsupportedXMediaError,
    XDownloader,
    _download_image_file,
    _extract_x_engagement_metadata,
    _extract_x_full_text,
    _is_allowed_x_image_url,
    _XPostIE,
)


class StubYoutubeDL:
    def add_info_extractor(self, extractor: object) -> None:
        pass


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://x.com/alice/status/1891234567890123456",
            "https://x.com/alice/status/1891234567890123456",
        ),
        (
            "https://www.x.com/alice/status/1891234567890123456?s=20&t=tracking",
            "https://x.com/alice/status/1891234567890123456",
        ),
        (
            "https://twitter.com/alice/status/1891234567890123456/video/1",
            "https://x.com/alice/status/1891234567890123456",
        ),
        (
            "https://x.com/i/status/1891234567890123456",
            "https://x.com/i/status/1891234567890123456",
        ),
    ],
)
def test_x_extracts_post_urls(url: str, expected: str) -> None:
    downloader = XDownloader()

    candidates = downloader.extract_candidates(f"watch {url} now")

    assert len(candidates) == 1
    assert candidates[0].url == url
    assert candidates[0].provider == "x"
    assert candidates[0].link_type == "post"
    assert candidates[0].normalized_url == expected
    assert candidates[0].local_ref == ProviderItemRef(
        "x", "post", "1891234567890123456"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://x.com/alice",
        "https://x.com/alice/status/",
        "https://x.com/alice/status/not-a-number",
        "https://x.com/alice/status/123/extra",
        "https://example.com/alice/status/123",
    ],
)
def test_x_rejects_unsupported_urls(url: str) -> None:
    assert XDownloader().extract_candidates(url) == []


def test_x_strips_trailing_punctuation() -> None:
    downloader = XDownloader()

    candidates = downloader.extract_candidates("(https://x.com/alice/status/123).")

    assert len(candidates) == 1
    assert candidates[0].url == "https://x.com/alice/status/123"


def test_x_resolve_uses_local_post_identity() -> None:
    downloader = XDownloader()
    candidate = downloader.extract_candidates(
        "https://www.x.com/alice/status/1891234567890123456?s=20"
    )[0]

    result = downloader.resolve(candidate)

    assert result.request is not None
    assert result.request.provider_item_ref == ProviderItemRef(
        "x", "post", "1891234567890123456"
    )
    assert (
        result.request.normalized_url
        == "https://x.com/alice/status/1891234567890123456"
    )


def test_x_download_maps_single_video(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            options_without_hooks = dict(options)
            progress_hooks = options_without_hooks.pop("progress_hooks")
            assert isinstance(progress_hooks, list)
            assert len(progress_hooks) == 1
            assert callable(progress_hooks[0])
            assert options_without_hooks == {
                "outtmpl": str(
                    tmp_path / "x" / "post" / "1891234567890123456" / "%(id)s.%(ext)s"
                ),
                "format": X_VIDEO_FORMAT,
                "impersonate": ImpersonateTarget(client="chrome"),
                "quiet": True,
                "max_filesize": MAX_X_VIDEO_BYTES,
            }

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            assert url == "https://x.com/alice/status/1891234567890123456"
            assert download is False
            return {
                "id": "1891234567890123456",
                "title": "Alice - post",
                "description": "A video post",
                "view_count": 1000,
                "like_count": 42,
                "repost_count": 0,
                "comment_count": 7,
                "uploader": "alice",
                "timestamp": 1_700_000_000,
                "ext": "mp4",
                "duration": 12,
                "filesize": 1_000_000,
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.mp4")

        def download(self, urls: list[str]) -> None:
            assert urls == ["https://x.com/alice/status/1891234567890123456"]
            (tmp_path / "1891234567890123456.mp4").write_bytes(b"video")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/1891234567890123456",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "1891234567890123456"),
        normalized_url="https://x.com/alice/status/1891234567890123456",
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.id == "x:post:1891234567890123456"
    assert result.media.provider == "x"
    assert result.media.media_kind == "post"
    assert result.media.title == "Alice - post"
    assert result.media.description == "A video post"
    assert result.media.metadata == {
        "view_count": 1000,
        "like_count": 42,
        "repost_count": 0,
        "comment_count": 7,
        "uploader": "alice",
        "timestamp": 1_700_000_000,
    }
    assert len(result.media.assets) == 1
    assert result.media.assets[0].asset_type == "video"


def test_x_download_maps_multiple_videos(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "123",
                "title": "Two videos",
                "entries": [
                    {
                        "id": "123-1",
                        "ext": "mp4",
                        "duration": 3,
                        "filesize": 1_000_000,
                    },
                    {
                        "id": "123-2",
                        "ext": "mp4",
                        "duration": 4,
                        "filesize": 2_000_000,
                    },
                ],
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / f"{info['id']}.mp4")

        def download(self, urls: list[str]) -> None:
            (tmp_path / "123-1.mp4").write_bytes(b"first")
            (tmp_path / "123-2.mp4").write_bytes(b"second")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is not None
    assert [asset.asset_index for asset in result.media.assets] == [0, 1]
    assert [asset.duration_seconds for asset in result.media.assets] == [3, 4]


def test_x_rejects_video_with_known_size_over_100_mb(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            assert options["max_filesize"] == MAX_X_VIDEO_BYTES

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "123",
                "title": "Too large",
                "ext": "mp4",
                "filesize": MAX_X_VIDEO_BYTES + 1,
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            raise AssertionError("oversized video must be rejected before preparation")

        def download(self, urls: list[str]) -> None:
            raise AssertionError("oversized video must not be downloaded")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"


def test_x_rejects_unknown_video_size_before_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {"id": "123", "title": "Unknown size", "ext": "mp4"}

        def prepare_filename(self, info: dict[str, object]) -> str:
            raise AssertionError(
                "unknown-size video must be rejected before preparation"
            )

        def download(self, urls: list[str]) -> None:
            raise AssertionError("unknown-size video must not be downloaded")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"


def test_x_rejects_silently_skipped_video_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "123",
                "title": "Skipped",
                "ext": "mp4",
                "filesize": 1_000_000,
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / "x" / "post" / "123" / "123.mp4")

        def download(self, urls: list[str]) -> None:
            return None

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"


def test_x_stops_video_crossing_100_mb_and_removes_partial_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            progress_hooks = options["progress_hooks"]
            assert isinstance(progress_hooks, list)
            self.progress_hook = progress_hooks[0]

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "123",
                "title": "Unexpected growth",
                "ext": "mp4",
                "filesize_approx": 99_000_000,
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / "x" / "post" / "123" / "123.mp4")

        def download(self, urls: list[str]) -> None:
            partial = tmp_path / "x" / "post" / "123" / "123.mp4.part"
            partial.write_bytes(b"partial")
            self.progress_hook({"downloaded_bytes": MAX_X_VIDEO_BYTES + 1})

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"
    assert not (tmp_path / "x" / "post" / "123" / "123.mp4.part").exists()


def test_x_removes_completed_outputs_when_multi_video_post_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            return {
                "id": "123",
                "title": "Two videos",
                "entries": [
                    {"id": "123-1", "ext": "mp4", "filesize": 1_000_000},
                    {"id": "123-2", "ext": "mp4", "filesize": 99_000_000},
                ],
            }

        def prepare_filename(self, info: dict[str, object]) -> str:
            return str(tmp_path / "x" / "post" / "123" / f"{info['id']}.mp4")

        def download(self, urls: list[str]) -> None:
            scoped_dir = tmp_path / "x" / "post" / "123"
            (scoped_dir / "123-1.mp4").write_bytes(b"first")
            with (scoped_dir / "123-2.mp4").open("wb") as output_file:
                output_file.truncate(MAX_X_VIDEO_BYTES + 1)

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"
    assert list((tmp_path / "x" / "post" / "123").iterdir()) == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://pbs.twimg.com/media/image.jpg:large", True),
        ("http://pbs.twimg.com/media/image.jpg:large", False),
        ("https://evil.example/?next=pbs.twimg.com/media/image.jpg", False),
        ("https://pbs.twimg.com.evil.example/media/image.jpg", False),
        ("https://user@pbs.twimg.com/media/image.jpg", False),
    ],
)
def test_x_image_url_allowlist(url: str, expected: bool) -> None:
    assert _is_allowed_x_image_url(url) is expected


def test_x_image_download_rejects_declared_size_over_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeResponse:
        url = "https://pbs.twimg.com/media/image.jpg:large"

        def __init__(self) -> None:
            self.headers = {
                "Content-Type": "image/jpeg",
                "Content-Length": str(MAX_X_IMAGE_BYTES + 1),
            }

        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        del request, timeout
        return FakeResponse()

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.urllib.request.urlopen",
        fake_urlopen,
    )
    filepath = tmp_path / "image.jpg"

    with pytest.raises(UnsupportedXMediaError, match="size limit"):
        _download_image_file(FakeResponse.url, filepath)

    assert not filepath.exists()
    assert not (tmp_path / "image.jpg.part").exists()


def test_x_download_falls_back_to_post_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            raise DownloadError("No video could be found in this tweet")

    page = """
        <meta property="og:title" content="Alice (@alice) on X">
        <meta property="og:description" content="Photo post">
        <meta property="og:image"
              content="https://pbs.twimg.com/media/first.jpg:large">
        <meta property="og:image:secure_url"
              content="https://pbs.twimg.com/media/first.jpg:large">
        <meta property="og:image"
              content="https://pbs.twimg.com/media/second.png:large">
        "client:VHdlZXQ6MTIz:counts":$R[1]={
          __id:"client:VHdlZXQ6MTIz:counts",__typename:"ApiCounts",
          reply_count:3,favorite_count:42,retweet_count:0}
        "client:VHdlZXQ6MTIz:views":$R[2]={
          __id:"client:VHdlZXQ6MTIz:views",__typename:"ViewCountInfo",
          count:"900"}
    """

    def fake_download_image(url: str, filepath: Path) -> None:
        filepath.write_bytes(url.encode())

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._fetch_x_page", lambda _: page
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._download_image_file",
        fake_download_image,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.title == "Alice (@alice) on X"
    assert result.media.description == "Photo post"
    assert result.media.metadata == {
        "like_count": 42,
        "repost_count": 0,
        "comment_count": 3,
        "view_count": 900,
        "text_only": False,
        "x_page_metadata_version": X_PAGE_METADATA_VERSION,
    }
    assert [asset.asset_type for asset in result.media.assets] == ["image", "image"]
    assert [Path(asset.filepath).suffix for asset in result.media.assets] == [
        ".jpg",
        ".png",
    ]
    assert all(Path(asset.filepath).is_file() for asset in result.media.assets)


def test_x_download_maps_text_only_post_with_full_hydration_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            raise DownloadError("No video could be found in this tweet")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    full_text = (
        "The people building AI earnestly believe that it could kill us all by the "
        "end of the decade. This is not a marketing stunt. If anything, many "
        "executives and senior researchers will couch their phrasing in the press "
        "to sound sensible - but I hear the same people express fear privately. "
        "No other human activity poses this level of danger."
    )
    truncated_open_graph_text = full_text[:299] + "…"
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._fetch_x_page",
        lambda _: (
            '<meta property="og:title" content="Alice (@alice) on X">'
            f'<meta property="og:description" content="{truncated_open_graph_text}">'
            '<meta property="og:image" content="https://pbs.twimg.com/'
            'profile_images/123/avatar_400x400.jpg">'
            '"client:VHdlZXQ6MTIz:details":$R[61]={'
            '__id:"client:VHdlZXQ6MTIz:details",__typename:"TBirdData",'
            "display_text_range:[0,274],full_text:"
            f"{json.dumps(full_text[:274])}}}"
            '"client:VHdlZXQ6MTIz:note_tweet":$R[62]={'
            '__id:"client:VHdlZXQ6MTIz:note_tweet",'
            '__typename:"NoteTweetData",note_tweet_results:{'
            '__ref:"NoteTweetResults:123"}}'
            '"NoteTweetResults:123":$R[63]={'
            '__id:"NoteTweetResults:123",__typename:"NoteTweetResults",'
            'result:{__ref:"NoteTweet:123"}}'
            '"NoteTweet:123":$R[64]={'
            '__id:"NoteTweet:123",__typename:"NoteTweet",'
            f"text:{json.dumps(full_text)}}}"
            '"client:VHdlZXQ6MTIz:counts":$R[65]={'
            '__id:"client:VHdlZXQ6MTIz:counts",__typename:"ApiCounts",'
            "favorite_count:73}"
        ),
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.title == "Alice (@alice) on X"
    assert result.media.description == full_text
    assert result.media.assets == []
    assert result.media.metadata["like_count"] == 73
    assert result.media.metadata["text_only"] is True
    assert result.media.metadata["description_complete"] is True
    assert result.media.metadata["x_page_metadata_version"] == X_PAGE_METADATA_VERSION


@pytest.mark.parametrize(
    ("page_failure", "with_photos", "has_note"),
    [("shell", True, False), ("timeout", False, True), ("403", False, False)],
)
def test_x_recovers_post_from_structured_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    page_failure: str,
    with_photos: bool,
    has_note: bool,
) -> None:
    photo_urls = (
        [
            "https://pbs.twimg.com/media/first.jpg",
            "https://pbs.twimg.com/media/second.png",
        ]
        if with_photos
        else []
    )

    lookups = []

    def unavailable_page(url: str) -> str:
        if page_failure == "shell":
            return "<html>Application shell</html>"
        if page_failure == "timeout":
            raise TimeoutError("page read timed out")
        raise HTTPError(url, 403, "Forbidden", None, None)

    def load_status(
        _extractor: object, endpoint: str, post_id: str
    ) -> dict[str, object]:
        lookups.append(post_id)
        status: dict[str, object] = {
            "full_text": "Legacy preview",
            "favorite_count": "42",
            "retweet_count": 0,
        }
        if photo_urls:
            status["extended_entities"] = {
                "media": [
                    {"type": "photo", "media_url_https": url}
                    for url in [*photo_urls, photo_urls[0]]
                ]
            }
        tweet: dict[str, object] = {
            "__typename": "Tweet",
            "legacy": status,
            "core": {"user_results": {"result": {"legacy": {"name": "Alice"}}}},
        }
        if has_note:
            tweet["note_tweet"] = {
                "note_tweet_results": {
                    "result": {"text": "Full post\nwith a second line"}
                }
            }
            tweet = {"__typename": "TweetWithVisibilityResults", "tweet": tweet}
        return {"tweetResult": {"result": tweet}}

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.TwitterIE._call_graphql_api", load_status
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._fetch_x_page", unavailable_page
    )
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._download_image_file",
        lambda url, path: path.write_text(url),
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.failure_reason is None
    assert result.media is not None
    assert result.media.title == "Alice"
    assert result.media.description == (
        "Full post\nwith a second line" if has_note else "Legacy preview"
    )
    assert lookups == ["123"]
    assert result.media.metadata == {
        "like_count": 42,
        "repost_count": 0,
        "text_only": not with_photos,
        **({"description_complete": True} if has_note else {}),
        "x_page_metadata_version": X_PAGE_METADATA_VERSION,
    }
    assert [asset.asset_type for asset in result.media.assets] == ["image"] * len(
        photo_urls
    )
    assert [Path(asset.filepath).read_text() for asset in result.media.assets] == (
        photo_urls
    )


@pytest.mark.parametrize("is_public", [True, False])
def test_x_recovers_only_anonymously_visible_metadata(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, is_public: bool
) -> None:
    cookiefile = tmp_path / "cookies.txt"
    cookiefile.write_text(
        "# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tstub\n"
    )
    lookups = []

    def load_status(
        extractor: _XPostIE, endpoint: str, post_id: str
    ) -> dict[str, object]:
        authenticated = extractor.is_logged_in
        lookups.append(authenticated)
        if not authenticated and not is_public:
            tweet: dict[str, object] = {
                "__typename": "TweetUnavailable",
                "reason": "Protected",
            }
        else:
            tweet = {
                "__typename": "Tweet",
                "legacy": {
                    "full_text": "Account-only metadata"
                    if authenticated
                    else "Public post"
                },
            }
        return {"tweetResult": {"result": tweet}}

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.TwitterIE._call_graphql_api", load_status
    )
    monkeypatch.setattr("ig_reel_downloader.downloaders.x._fetch_x_page", lambda _: "")
    downloader = XDownloader(cookie_filepath=cookiefile)
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert lookups == [True, False]
    if is_public:
        assert result.media is not None
        assert result.media.description == "Public post"
    else:
        assert result.media is None


def test_x_rejects_structured_photo_outside_cdn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.TwitterIE._call_graphql_api",
        lambda _extractor, _endpoint, _post_id: {
            "tweetResult": {
                "result": {
                    "__typename": "Tweet",
                    "legacy": {
                        "full_text": "Photo post",
                        "extended_entities": {
                            "media": [
                                {
                                    "type": "photo",
                                    "media_url_https": "https://example.com/photo",
                                }
                            ]
                        },
                    },
                }
            }
        },
    )

    def unexpected_download(url: str, filepath: Path) -> None:
        pytest.fail(f"unexpected request for {url}")

    monkeypatch.setattr("ig_reel_downloader.downloaders.x._fetch_x_page", lambda _: "")
    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x._download_image_file", unexpected_download
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "unsupported"


def test_x_full_text_supports_escaped_relay_payload() -> None:
    text = 'Complete "quoted" NoteTweet.\nTabbed:\tPath: C:\\media'
    relay_payload = (
        '"client:VHdlZXQ6OTk5:note_tweet":{}'
        '"client:VHdlZXQ6MTIz:note_tweet":{'
        '"__id":"client:VHdlZXQ6MTIz:note_tweet",'
        '"__typename":"NoteTweetData",'
        '"note_tweet_results":{"__ref":"NoteTweetResults:123"}}'
        '"NoteTweetResults:123":{'
        '"__id":"NoteTweetResults:123","__typename":"NoteTweetResults",'
        '"result":{"__ref":"NoteTweet:123"}}'
        '"NoteTweet:123":{'
        '"__id":"NoteTweet:123","__typename":"NoteTweet",'
        f'"text":{json.dumps(text)}}}'
    )
    page = f"<script>queue.push({json.dumps(relay_payload)})</script>"

    assert _extract_x_full_text(page, "123") == text


def test_x_full_text_supports_relay_records_longer_than_8000_characters() -> None:
    text = "T" * 9_000
    page = (
        '"client:VHdlZXQ6MTIz:details":{'
        '"__id":"client:VHdlZXQ6MTIz:details",'
        '"__typename":"TBirdData",'
        f'"full_text":{json.dumps(text)}}}'
    )

    assert _extract_x_full_text(page, "123") == text


def test_x_hydration_counts_are_optional_and_post_scoped() -> None:
    page = r"""
        "client:VHdlZXQ6OTk5:counts":$R[1]={
          __id:"client:VHdlZXQ6OTk5:counts",__typename:"ApiCounts",
          favorite_count:999,retweet_count:999,reply_count:999}
        "client:VHdlZXQ6MTIz:counts":$R[2]={
          __id:"client:VHdlZXQ6MTIz:counts",__typename:"ApiCounts",
          reply_count:0,favorite_count:73,retweet_count:12,
          nested:{count:888}}
        "client:VHdlZXQ6MTIz:views":$R[3]={
          __id:"client:VHdlZXQ6MTIz:views",__typename:"ViewCountInfo",
          count:"1001",nested:{count:777}}
        "client:VHdlZXQ6OTk5:views":$R[4]={
          __id:"client:VHdlZXQ6OTk5:views",__typename:"ViewCountInfo",count:999}
    """

    assert _extract_x_engagement_metadata(page, "123") == {
        "like_count": 73,
        "repost_count": 12,
        "comment_count": 0,
        "view_count": 1001,
    }


def test_x_hydration_missing_and_null_counts_stay_absent() -> None:
    page = (
        '"client:VHdlZXQ6MTIz:counts":{'
        '"__id":"client:VHdlZXQ6MTIz:counts","__typename":"ApiCounts",'
        '"favorite_count":null,"retweet_count":0,"nested":{"count":222}}'
        '"client:VHdlZXQ6MTIz:viewCount":{'
        '"__id":"client:VHdlZXQ6MTIz:viewCount",'
        '"__typename":"ViewCountInfo","other":{"count":111},"count":null}'
    )

    assert _extract_x_engagement_metadata(page, "123") == {"repost_count": 0}
    assert _extract_x_engagement_metadata("application shell", "123") == {}
    assert (
        _extract_x_engagement_metadata(
            '"client:VHdlZXQ6MTIz:counts":{"__typename":"Other",'
            '"nested":{"__typename":"ApiCounts","favorite_count":555}}',
            "123",
        )
        == {}
    )
    assert (
        _extract_x_engagement_metadata(
            '"client:VHdlZXQ6MTIz:counts":null '
            '"client:VHdlZXQ6OTk5:counts":{"__typename":"ApiCounts",'
            '"favorite_count":999}',
            "123",
        )
        == {}
    )
    assert (
        _extract_x_engagement_metadata(
            '"client:VHdlZXQ6MTIzNA==:counts":{"__typename":"ApiCounts",'
            '"favorite_count":1234}',
            "123",
        )
        == {}
    )


def test_x_download_normalizes_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeYoutubeDL(StubYoutubeDL):
        def __init__(self, options: dict[str, object]) -> None:
            pass

        def __enter__(self) -> "FakeYoutubeDL":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def extract_info(self, url: str, download: bool = False) -> dict[str, object]:
            raise DownloadError("Sign in to confirm you're not a bot")

    monkeypatch.setattr(
        "ig_reel_downloader.downloaders.x.yt_dlp.YoutubeDL",
        FakeYoutubeDL,
    )
    downloader = XDownloader()
    request = ResolvedMediaRequest(
        url="https://x.com/alice/status/123",
        downloader=downloader,
        provider_item_ref=ProviderItemRef("x", "post", "123"),
    )

    result = downloader.download(request, DownloadContext(output_dir=tmp_path))

    assert result.media is None
    assert result.failure_reason == "blocked"
