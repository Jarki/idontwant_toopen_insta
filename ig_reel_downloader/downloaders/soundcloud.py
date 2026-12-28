from __future__ import annotations

import re
from datetime import datetime
from http.client import HTTPSConnection
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import yt_dlp
from telegram.constants import FileSizeLimit
from yt_dlp.utils import DownloadError

from ig_reel_downloader.downloaders.base import (
    DownloadContext,
    DownloadFailureReason,
    MediaDownloadResult,
    ProviderItemRef,
    ResolutionError,
    ResolvedMediaRequest,
    ResolveResult,
    UrlCandidate,
)
from ig_reel_downloader.downloaders.provider_metadata import normalize_provider_metadata
from ig_reel_downloader.downloaders.yt_dlp_support import (
    build_download_ytdlp_options,
    build_metadata_ytdlp_options,
)
from ig_reel_downloader.repository.models import MediaAsset, MediaItem

if TYPE_CHECKING:
    from yt_dlp.extractor.common import _InfoDict

URL_PATTERN = re.compile(
    r"https?://(?:(?:www|m|on)\.)?soundcloud\.com/[^\s<>()]+", re.IGNORECASE
)
TRACK_PATH = re.compile(r"/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)/?")
PROFILE_TABS = {
    "albums",
    "comments",
    "followers",
    "following",
    "likes",
    "reposts",
    "sets",
    "spotlight",
    "tracks",
}
SHARE_HOST = "on.soundcloud.com"


def _normalize_url(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    host = parsed.netloc.lower()
    if host == SHARE_HOST and re.fullmatch(r"/[a-zA-Z0-9_-]+/?", parsed.path):
        return f"https://{SHARE_HOST}{parsed.path.rstrip('/')}"
    if host not in {"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"}:
        return None
    match = TRACK_PATH.fullmatch(parsed.path)
    if not match or match[1].lower() in {"discover", "search", "stations", "you"}:
        return None
    if match[2].lower() in PROFILE_TABS:
        return None
    return f"https://soundcloud.com/{match[1]}/{match[2]}"


def _resolve_share(url: str) -> str | None:
    # Inspect the redirect without following it or sending account cookies.
    connection = HTTPSConnection(SHARE_HOST, timeout=10)
    try:
        connection.request("GET", urlsplit(url).path)
        with connection.getresponse() as response:
            location = response.getheader("Location")
            if response.status not in {301, 302, 303, 307, 308} or not location:
                return None
            target = _normalize_url(location)
            if target and target.startswith("https://soundcloud.com/"):
                return target
            return None
    finally:
        connection.close()


def _failure_reason(error: DownloadError) -> DownloadFailureReason:
    message = str(error).lower()
    if (
        "sign in" in message
        or "registered users" in message
        or "http error 401" in message
    ):
        return "auth"
    if "http error 429" in message or "rate limit" in message:
        return "blocked"
    if "http error 404" in message or "requested format is not available" in message:
        return "unsupported"
    return "unknown"


class SoundCloudDownloader:
    provider = "soundcloud"
    media_kind = "track"

    def __init__(self, cookie_filepath: Path | None = None) -> None:
        self.cookie_filepath = cookie_filepath

    def extract_candidates(self, text: str) -> list[UrlCandidate]:
        candidates = []
        for match in URL_PATTERN.finditer(text):
            url = match[0].rstrip(".,;:!?\"']}")
            normalized = _normalize_url(url)
            if normalized is not None:
                candidates.append(
                    UrlCandidate(
                        url=url,
                        start=match.start(),
                        end=match.start() + len(url),
                        downloader=self,
                        provider=self.provider,
                        link_type=self.media_kind,
                        normalized_url=normalized,
                    )
                )
        return candidates

    def resolve(self, candidate: UrlCandidate) -> ResolveResult:
        url = candidate.normalized_url
        if url and urlsplit(url).hostname == SHARE_HOST:
            url = _resolve_share(url)
        if not url:
            return ResolveResult(request=None, failure_reason="unsupported")

        options = build_metadata_ytdlp_options(cookie_filepath=self.cookie_filepath)
        # SoundCloud offers the creator-enabled original separately from stream
        # transcodings. Don't request stream or preview URLs during resolution.
        options["extractor_args"] = {"soundcloud": {"formats": ["download"]}}
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = cast(
                    "dict[str, Any]",
                    ydl.extract_info(
                        url, download=False, ie_key="Soundcloud", process=False
                    ),
                )
        except DownloadError as error:
            raise ResolutionError(url, _failure_reason(error)) from error

        track_id = str(info.get("id"))
        original = next(
            (
                fmt
                for fmt in info.get("formats", [])
                if fmt.get("format_id") == "download"
            ),
            None,
        )
        if not track_id.isdecimal():
            return ResolveResult(request=None, failure_reason="unsupported")
        if not original:
            return ResolveResult(
                request=None,
                failure_reason="unsupported",
                user_notice=(
                    "The original file isn't available to download from SoundCloud. "
                    "Try a track with “Download file” enabled."
                ),
            )
        if (original.get("filesize") or 0) > FileSizeLimit.FILESIZE_UPLOAD:
            return ResolveResult(
                request=None,
                failure_reason="unsupported",
                user_notice="The original SoundCloud file exceeds Telegram's 50 MB upload limit.",
            )
        return ResolveResult(
            request=ResolvedMediaRequest(
                url=url,
                normalized_url=url,
                downloader=self,
                provider_item_ref=ProviderItemRef(
                    self.provider, self.media_kind, track_id
                ),
                info=info,
            )
        )

    def download(
        self, request: ResolvedMediaRequest, context: DownloadContext
    ) -> MediaDownloadResult:
        ref = request.provider_item_ref
        if request.info is None:
            return MediaDownloadResult(media=None, failure_reason="unsupported")
        options = build_download_ytdlp_options(
            output_dir=context.output_dir,
            cookie_filepath=self.cookie_filepath,
            provider=ref.provider,
            media_kind=ref.media_kind,
            provider_item_id=ref.provider_item_id,
        )
        options["format"] = "download"
        options["max_filesize"] = FileSizeLimit.FILESIZE_UPLOAD
        options["overwrites"] = True
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.process_ie_result(
                    cast("_InfoDict", request.info), download=True
                )
        except DownloadError as error:
            reason = _failure_reason(error)
            if reason == "unknown":
                raise
            return MediaDownloadResult(media=None, failure_reason=reason)

        downloads = info.get("requested_downloads")
        if not isinstance(downloads, list) or len(downloads) != 1:
            return MediaDownloadResult(media=None, failure_reason="unknown")
        filepath = downloads[0].get("filepath")
        if not filepath or not Path(filepath).is_file():
            return MediaDownloadResult(media=None, failure_reason="unknown")
        size = Path(filepath).stat().st_size
        if not 0 < size <= FileSizeLimit.FILESIZE_UPLOAD:
            Path(filepath).unlink()
            return MediaDownloadResult(media=None, failure_reason="unsupported")

        metadata = normalize_provider_metadata(
            info, strings=("artist", "uploader"), numbers=("duration",)
        )
        now = datetime.now()
        return MediaDownloadResult(
            media=MediaItem(
                id=ref.media_id,
                provider=ref.provider,
                media_kind=ref.media_kind,
                provider_item_id=ref.provider_item_id,
                original_url=request.url,
                title=info.get("track") or info.get("title") or ref.provider_item_id,
                description=None,
                metadata=metadata,
                assets=[
                    MediaAsset(
                        asset_index=0,
                        asset_type="audio",
                        filepath=filepath,
                        duration_seconds=metadata.get("duration"),
                        file_size_bytes=size,
                    )
                ],
                created_at=now,
                updated_at=now,
            )
        )
