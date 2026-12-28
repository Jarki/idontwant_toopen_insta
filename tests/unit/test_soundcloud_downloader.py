import io
import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
import yt_dlp
from telegram.constants import FileSizeLimit
from yt_dlp.extractor.soundcloud import SoundcloudIE
from yt_dlp.networking import Request, Response
from yt_dlp.utils import DownloadError

from ig_reel_downloader.downloaders import (
    DownloadContext,
    ResolutionError,
    SoundCloudDownloader,
    soundcloud,
)

TRACK_URL = "https://soundcloud.com/test-artist/test-track"
SHARE_URL = "https://on.soundcloud.com/AbC123"


def test_track_links_normalize_without_losing_message_spans() -> None:
    text = f"Listen (https://m.soundcloud.com/test-artist/test-track/?si=abc), {SHARE_URL}."
    candidates = SoundCloudDownloader().extract_candidates(text)
    assert [c.normalized_url for c in candidates] == [TRACK_URL, SHARE_URL]
    assert [text[c.start : c.end] for c in candidates] == [
        "https://m.soundcloud.com/test-artist/test-track/?si=abc",
        SHARE_URL,
    ]


@pytest.mark.parametrize(
    "url",
    [
        "https://soundcloud.com/test-artist",
        "https://soundcloud.com/test-artist/sets",
        "https://soundcloud.com/test-artist/sets/album",
        "https://soundcloud.com/test-artist/likes",
        "https://soundcloud.com/discover/charts",
        "https://soundcloud.com.evil.example/artist/track",
        "https://on.soundcloud.com/code/track",
        f"{TRACK_URL}/s-private",
    ],
)
def test_non_track_links_are_ignored(url: str) -> None:
    assert SoundCloudDownloader().extract_candidates(url) == []


def share_redirect(monkeypatch: pytest.MonkeyPatch, target: str) -> None:
    connection = MagicMock()
    response = connection.return_value.getresponse.return_value.__enter__.return_value
    response.status = 302
    response.getheader.return_value = target
    monkeypatch.setattr(soundcloud, "HTTPSConnection", connection)


@pytest.mark.parametrize(
    "target",
    ["https://example.org/test/track", "https://soundcloud.com/a/sets/b", SHARE_URL],
)
def test_share_must_redirect_to_a_soundcloud_track(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    share_redirect(monkeypatch, target)
    downloader = SoundCloudDownloader()
    result = downloader.resolve(downloader.extract_candidates(SHARE_URL)[0])
    assert result.request is None
    assert result.failure_reason == "unsupported"


@pytest.fixture
def track(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Exercise yt-dlp's SoundCloud extractor and downloader with offline responses."""
    metadata = {
        "id": 1234,
        "title": "Test Track",
        "duration": 201500,
        "user": {"username": "Label"},
        "publisher_metadata": {"artist": "Test Artist"},
        "permalink_url": TRACK_URL,
        "downloadable": True,
        "has_downloads_left": True,
        "media": {
            "transcodings": [
                {
                    "url": "https://example.invalid/stream",
                    "preset": "aac_256k",
                    "format": {"protocol": "progressive", "mime_type": "audio/mp4"},
                }
            ]
        },
    }
    original = "https://example.invalid/original.flac"

    def urlopen(self: object, request: Request) -> Response:
        path = urlsplit(request.url).path
        if path == "/resolve":
            payload = json.dumps(metadata).encode()
        elif path == "/tracks/1234/download":
            payload = json.dumps({"redirectUri": original}).encode()
        elif request.url == original:
            payload = b"original bytes"
            return Response(
                io.BytesIO(payload),
                original,
                {
                    "Content-Disposition": 'attachment; filename="test.flac"',
                    "Content-Length": str(metadata.get("size", len(payload))),
                },
            )
        else:
            raise AssertionError(f"Unexpected request: {request.url}")
        return Response(
            io.BytesIO(payload), request.url, {"Content-Type": "application/json"}
        )

    monkeypatch.setattr(
        SoundcloudIE,
        "_initialize_pre_login",
        lambda self: setattr(self, "_CLIENT_ID", "offline"),
    )
    monkeypatch.setattr(yt_dlp.YoutubeDL, "urlopen", urlopen)
    return metadata


def test_original_audio_and_metadata_from_direct_and_share_links(
    monkeypatch: pytest.MonkeyPatch,
    track: dict,
    tmp_path: Path,
) -> None:
    share_redirect(monkeypatch, f"{TRACK_URL}?utm_source=share")
    downloader = SoundCloudDownloader()
    direct, share = downloader.extract_candidates(f"{TRACK_URL} {SHARE_URL}")
    resolved = downloader.resolve(share).request
    assert resolved is not None
    assert resolved.url == TRACK_URL
    assert (
        resolved.provider_item_ref
        == downloader.resolve(direct).request.provider_item_ref
    )

    result = downloader.download(resolved, DownloadContext(tmp_path))
    media = result.media
    assert media is not None
    assert media.id == "soundcloud:track:1234"
    assert media.title == "Test Track"
    assert media.metadata["artist"] == "Test Artist"
    assert media.metadata["uploader"] == "Label"
    (asset,) = media.assets
    assert asset.asset_type == "audio"
    assert asset.duration_seconds == 201.5
    assert Path(asset.filepath).suffix == ".flac"
    assert Path(asset.filepath).read_bytes() == b"original bytes"
    assert asset.file_size_bytes == len(b"original bytes")


@pytest.mark.parametrize(
    "changes",
    [
        {"downloadable": False},
        {"has_downloads_left": False},
        {"size": FileSizeLimit.FILESIZE_UPLOAD + 1},
    ],
)
def test_unavailable_or_oversized_original_returns_card_without_downloading_audio(
    track: dict, changes: dict, tmp_path: Path
) -> None:
    track.update(changes)
    downloader = SoundCloudDownloader()
    result = downloader.resolve(downloader.extract_candidates(TRACK_URL)[0])
    assert result.request is not None
    assert result.request.provider_item_ref.media_id == "soundcloud:stream:1234"
    card = downloader.download(result.request, DownloadContext(tmp_path)).media
    assert card is not None
    assert card.title == "Test Track"
    assert card.metadata == {"artist": "Test Artist", "uploader": "Label"}
    assert card.assets == []
    assert not any(tmp_path.iterdir())


def test_card_picks_largest_soundcloud_artwork_only(
    track: dict, tmp_path: Path
) -> None:
    track["downloadable"] = False
    downloader = SoundCloudDownloader()
    request = downloader.resolve(downloader.extract_candidates(TRACK_URL)[0]).request
    request.info["thumbnails"] = [
        {"url": "https://i1.sndcdn.com.evil.example/fake.jpg", "width": 1024},
        {"url": "https://i1.sndcdn.com/artworks-123-t500x500.jpg", "width": 500},
        {"url": "https://i1.sndcdn.com/artworks-123-small.jpg", "width": 100},
    ]
    card = downloader.download(request, DownloadContext(tmp_path)).media
    assert (
        card.metadata["artwork_url"]
        == "https://i1.sndcdn.com/artworks-123-t500x500.jpg"
    )


@pytest.mark.parametrize("track_id", ["0", "12?url=bad", "123/abc", "1" * 20])
def test_invalid_widget_id_is_rejected(track: dict, track_id: str) -> None:
    track.update(id=track_id, downloadable=False)
    downloader = SoundCloudDownloader()
    result = downloader.resolve(downloader.extract_candidates(TRACK_URL)[0])
    assert result.request is None
    assert result.failure_reason == "unsupported"


def test_rate_limit_is_reported_as_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise DownloadError("HTTP Error 429: Too Many Requests")

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", fail)
    downloader = SoundCloudDownloader()
    with pytest.raises(ResolutionError) as error:
        downloader.resolve(downloader.extract_candidates(TRACK_URL)[0])
    assert error.value.failure_reason == "blocked"
