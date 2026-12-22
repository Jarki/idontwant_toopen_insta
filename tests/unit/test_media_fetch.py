import datetime
import logging
from pathlib import Path

import pytest

from ig_reel_downloader import error_reporter, media_fetch as media_fetch_module
from ig_reel_downloader.constants import X_PAGE_METADATA_VERSION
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
from ig_reel_downloader.media_fetch import (
    MediaFetchResult,
    MediaFetchService,
    _is_reusable,
)
from ig_reel_downloader.repository.models import MediaAsset, MediaItem


def make_media(filepath: str, *, assets: list[MediaAsset] | None = None) -> MediaItem:
    now = datetime.datetime.now()
    return MediaItem(
        id="instagram:reel:ABC123",
        provider="instagram",
        media_kind="reel",
        provider_item_id="ABC123",
        original_url="https://www.instagram.com/reel/ABC123",
        title="Title",
        description=None,
        metadata={"like_count": 0, "comments": []},
        assets=assets
        if assets is not None
        else [MediaAsset(asset_index=0, asset_type="video", filepath=filepath)],
        created_at=now,
        updated_at=now,
    )


class FakeRepository:
    def __init__(self, cached: MediaItem | None = None) -> None:
        self.cached = cached
        self.inserted: list[MediaItem] = []
        self.failed_requests: list[tuple[int, str, str, str | None]] = []
        self.succeeded_requests: list[tuple[int, str]] = []
        self.lookup: tuple[str, str, str] | None = None

    def create_database(self) -> None:
        raise AssertionError("not used")

    def get_media_by_provider_item(
        self,
        provider: str,
        media_kind: str,
        provider_item_id: str,
    ) -> MediaItem | None:
        self.lookup = (provider, media_kind, provider_item_id)
        return self.cached

    def insert_media(self, media: MediaItem) -> None:
        self.inserted.append(media)

    def insert_media_for_request(
        self,
        media_request_id: int,
        media: MediaItem,
    ) -> None:
        self.inserted.append(media)
        self.succeeded_requests.append((media_request_id, media.id))

    def mark_media_request_failed(
        self,
        media_request_id: int,
        failure_reason: str,
        failure_url: str,
        provider_item_id: str | None,
    ) -> None:
        self.failed_requests.append(
            (media_request_id, failure_reason, failure_url, provider_item_id)
        )

    def mark_media_request_succeeded(
        self,
        media_request_id: int,
        media_item_id: str,
    ) -> None:
        self.succeeded_requests.append((media_request_id, media_item_id))


class FakeDownloader:
    provider = "instagram"
    media_kind = "reel"

    def __init__(
        self,
        result: MediaDownloadResult,
        *,
        skipped: bool = False,
        unresolved: bool = False,
        resolution_error: ResolutionError | None = None,
        resolve_exception: Exception | None = None,
        download_exception: Exception | None = None,
    ) -> None:
        self.result = result
        self.skipped = skipped
        self.unresolved = unresolved
        self.resolution_error = resolution_error
        self.resolve_exception = resolve_exception
        self.download_exception = download_exception
        self.contexts: list[DownloadContext] = []
        self.download_requests: list[ResolvedMediaRequest] = []

    def extract_candidates(self, text: str) -> list[UrlCandidate]:
        return []

    def resolve(self, candidate: UrlCandidate) -> ResolveResult:
        if self.resolution_error is not None:
            raise self.resolution_error
        if self.resolve_exception is not None:
            raise self.resolve_exception
        if self.skipped:
            return ResolveResult(request=None, skipped=True)
        if self.unresolved:
            return ResolveResult(request=None, failure_reason="unsupported")
        ref = ProviderItemRef("instagram", "reel", "ABC123")
        return ResolveResult(
            request=ResolvedMediaRequest(
                url=candidate.url,
                normalized_url=candidate.normalized_url,
                downloader=self,
                provider_item_ref=ref,
            )
        )

    def download(
        self,
        request: ResolvedMediaRequest,
        context: DownloadContext,
    ) -> MediaDownloadResult:
        self.download_requests.append(request)
        self.contexts.append(context)
        if self.download_exception is not None:
            raise self.download_exception
        return self.result


def make_candidate(
    downloader: FakeDownloader,
    *,
    normalized_url: str | None = None,
) -> UrlCandidate:
    return UrlCandidate(
        url="https://www.instagram.com/reel/ABC123",
        start=0,
        end=39,
        downloader=downloader,
        provider="instagram",
        link_type="reel",
        normalized_url=normalized_url,
        local_ref=ProviderItemRef("instagram", "reel", "ABC123"),
    )


def test_fetch_resolves_before_cache_lookup(tmp_path: Path) -> None:
    media_file = tmp_path / "ABC123.mp4"
    media_file.write_bytes(b"video")
    cached = make_media(str(media_file))
    downloader = FakeDownloader(
        MediaDownloadResult(media=None, failure_reason="unknown")
    )
    repository = FakeRepository(cached=cached)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(
        make_candidate(
            downloader,
            normalized_url="https://www.instagram.com/reel/ABC123",
        ),
        media_request_id=99,
    )

    assert result.media == cached
    assert repository.lookup == ("instagram", "reel", "ABC123")
    assert downloader.download_requests == []
    assert repository.succeeded_requests == [(99, cached.id)]


def test_fetch_returns_skipped_without_cache_lookup_or_download(tmp_path: Path) -> None:
    downloader = FakeDownloader(MediaDownloadResult(media=None), skipped=True)
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.skipped is True
    assert result.media is None
    assert repository.lookup is None
    assert downloader.download_requests == []
    assert repository.failed_requests == [
        (
            99,
            "unsupported",
            "https://www.instagram.com/reel/ABC123",
            "ABC123",
        )
    ]
    assert repository.succeeded_requests == []


def test_fetch_reuses_cached_media_when_all_files_exist(tmp_path: Path) -> None:
    media_file = tmp_path / "ABC123.mp4"
    media_file.write_bytes(b"video")
    cached = make_media(str(media_file))
    downloader = FakeDownloader(
        MediaDownloadResult(media=None, failure_reason="unknown")
    )
    repository = FakeRepository(cached=cached)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media == cached
    assert result.failure_reason is None
    assert downloader.contexts == []
    assert repository.inserted == []
    assert repository.succeeded_requests == [(99, cached.id)]


def test_fetch_redownloads_when_cached_asset_file_is_missing(tmp_path: Path) -> None:
    cached = make_media(str(tmp_path / "missing.mp4"))
    downloaded = make_media(str(tmp_path / "downloaded.mp4"))
    downloader = FakeDownloader(MediaDownloadResult(media=downloaded))
    repository = FakeRepository(cached=cached)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media == downloaded
    assert repository.inserted == [downloaded]
    assert downloader.contexts == [DownloadContext(output_dir=tmp_path)]
    assert repository.succeeded_requests == [(99, downloaded.id)]


def test_fetch_redownloads_zero_asset_cached_item(tmp_path: Path) -> None:
    downloaded = make_media(str(tmp_path / "downloaded.mp4"))
    downloader = FakeDownloader(MediaDownloadResult(media=downloaded))
    repository = FakeRepository(cached=make_media("unused", assets=[]))
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media == downloaded
    assert repository.inserted == [downloaded]


def test_text_only_reddit_cache_is_reusable_without_asset_files() -> None:
    cached = make_media("unused", assets=[])
    cached.provider = "reddit"
    cached.media_kind = "post"
    cached.metadata = {"text_only": True}

    assert _is_reusable(cached)


def test_text_only_x_cache_is_reusable_without_asset_files() -> None:
    cached = make_media("unused", assets=[])
    cached.provider = "x"
    cached.media_kind = "post"
    cached.description = "Text-only post body"
    cached.metadata = {
        "text_only": True,
        "x_page_metadata_version": X_PAGE_METADATA_VERSION,
    }

    assert _is_reusable(cached)


def test_legacy_x_page_cache_is_refreshed_even_when_it_has_an_asset(
    tmp_path: Path,
) -> None:
    avatar = tmp_path / "profile-image.jpg"
    avatar.write_bytes(b"legacy avatar")
    cached = make_media(
        str(avatar),
        assets=[MediaAsset(asset_index=0, asset_type="image", filepath=str(avatar))],
    )
    cached.provider = "x"
    cached.media_kind = "post"
    cached.description = "Open Graph preview cut off…"
    cached.metadata = {"text_only": False, "description_complete": True}

    assert not _is_reusable(cached)

    cached.metadata["x_page_metadata_version"] = X_PAGE_METADATA_VERSION

    assert _is_reusable(cached)


@pytest.mark.parametrize("failure", ["provider", "exception", "identity"])
def test_fetch_group_binds_all_request_ids_to_download_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    contexts: list[error_reporter.ErrorContext] = []

    class ReportingDownloader(FakeDownloader):
        def download(
            self, request: ResolvedMediaRequest, context: DownloadContext
        ) -> MediaDownloadResult:
            if failure == "provider":
                contexts.append(error_reporter.current_context())
                return MediaDownloadResult(media=None, failure_reason="unknown")
            if failure == "exception":
                raise RuntimeError("download failed")
            media = make_media(str(tmp_path / "other.mp4"))
            media.provider_item_id = "OTHER"
            return MediaDownloadResult(media=media)

    def capture_log(*args: object, **kwargs: object) -> None:
        contexts.append(error_reporter.current_context())

    monkeypatch.setattr(media_fetch_module.logger, "exception", capture_log)
    monkeypatch.setattr(media_fetch_module.logger, "error", capture_log)
    downloader = ReportingDownloader(MediaDownloadResult(media=None))
    repository = FakeRepository()
    service = MediaFetchService(repository, output_dir=tmp_path)
    first = make_candidate(downloader)
    request = service.resolve(first, 99)
    assert isinstance(request, ResolvedMediaRequest)

    service.fetch_group([first, make_candidate(downloader)], [99, 100], request)

    assert len(contexts) == 1
    assert contexts[0].media_request_ids == (99, 100)
    assert contexts[0].stage == (
        "validate_identity" if failure == "identity" else "download"
    )
    assert [(item[0], item[1]) for item in repository.failed_requests] == [
        (99, "unknown"),
        (100, "unknown"),
    ]


@pytest.mark.parametrize("succeeded", [True, False])
def test_group_result_attempts_all_records_after_repository_failure(
    tmp_path: Path, succeeded: bool
) -> None:
    class PartlyFailingRepository(FakeRepository):
        def __init__(self) -> None:
            super().__init__()
            self.attempted: list[int] = []

        def mark_media_request_succeeded(
            self, media_request_id: int, media_item_id: str
        ) -> None:
            self.attempted.append(media_request_id)
            if media_request_id == 100:
                raise RuntimeError("failed to persist request")
            super().mark_media_request_succeeded(media_request_id, media_item_id)

        def mark_media_request_failed(
            self,
            media_request_id: int,
            failure_reason: str,
            failure_url: str,
            provider_item_id: str | None,
        ) -> None:
            self.attempted.append(media_request_id)
            if media_request_id == 100:
                raise RuntimeError("failed to persist request")
            super().mark_media_request_failed(
                media_request_id, failure_reason, failure_url, provider_item_id
            )

    downloader = FakeDownloader(MediaDownloadResult(media=None))
    repository = PartlyFailingRepository()
    service = MediaFetchService(repository, output_dir=tmp_path)
    candidate = make_candidate(downloader)
    request = service.resolve(candidate, 99)
    assert isinstance(request, ResolvedMediaRequest)
    result = MediaFetchResult(
        media=make_media(str(tmp_path / "media.mp4")) if succeeded else None,
        url=candidate.url,
        failure_reason=None if succeeded else "auth",
    )

    with pytest.raises(RuntimeError, match="failed to persist request"):
        service.record_group_result([candidate] * 3, [99, 100, 101], request, result)

    assert repository.attempted == [99, 100, 101]
    if succeeded:
        assert [request_id for request_id, _ in repository.succeeded_requests] == [
            99,
            101,
        ]
    else:
        assert [request[0] for request in repository.failed_requests] == [99, 101]


@pytest.mark.parametrize("outcome", ["downloaded", "cached", "failed"])
def test_fetch_group_attempts_duplicates_when_first_write_fails(
    tmp_path: Path, outcome: str
) -> None:
    class PartlyFailingRepository(FakeRepository):
        def __init__(self, cached: MediaItem | None) -> None:
            super().__init__(cached)
            self.attempted: list[int] = []
            self.first_error = RuntimeError("first request write failed")

        def insert_media_for_request(
            self, media_request_id: int, media: MediaItem
        ) -> None:
            self.attempted.append(media_request_id)
            if media_request_id == 99:
                raise self.first_error
            super().insert_media_for_request(media_request_id, media)

        def mark_media_request_succeeded(
            self, media_request_id: int, media_item_id: str
        ) -> None:
            self.attempted.append(media_request_id)
            if media_request_id == 99:
                raise self.first_error
            if media_request_id == 101:
                raise RuntimeError("later request write failed")
            super().mark_media_request_succeeded(media_request_id, media_item_id)

        def mark_media_request_failed(
            self,
            media_request_id: int,
            failure_reason: str,
            failure_url: str,
            provider_item_id: str | None,
        ) -> None:
            self.attempted.append(media_request_id)
            if media_request_id == 99:
                raise self.first_error
            if media_request_id == 101:
                raise RuntimeError("later request write failed")
            super().mark_media_request_failed(
                media_request_id, failure_reason, failure_url, provider_item_id
            )

    media_path = tmp_path / "downloaded.mp4"
    media_path.write_bytes(b"video")
    media = make_media(str(media_path))
    downloader = FakeDownloader(
        MediaDownloadResult(
            media=media if outcome == "downloaded" else None,
            failure_reason="auth" if outcome == "failed" else None,
        )
    )
    repository = PartlyFailingRepository(media if outcome == "cached" else None)
    service = MediaFetchService(repository, output_dir=tmp_path)
    candidate = make_candidate(downloader)
    request = service.resolve(candidate, 99)
    assert isinstance(request, ResolvedMediaRequest)

    with pytest.raises(RuntimeError, match="first request write failed") as raised:
        service.fetch_group([candidate] * 3, [99, 100, 101], request)

    assert raised.value is repository.first_error
    assert repository.attempted == [99, 100, 101]
    assert len(downloader.download_requests) == (0 if outcome == "cached" else 1)
    if outcome != "failed":
        assert repository.succeeded_requests == [(100, media.id)]
        assert repository.inserted == ([media] if outcome == "downloaded" else [])
    else:
        assert [failure[0] for failure in repository.failed_requests] == [100]


@pytest.mark.parametrize("outcome", ["downloaded", "cached", "failed"])
def test_fetch_resolved_does_not_persist_request_outcomes(
    tmp_path: Path, outcome: str
) -> None:
    class WriteFailingRepository(FakeRepository):
        def insert_media_for_request(
            self, media_request_id: int, media: MediaItem
        ) -> None:
            raise AssertionError("fetch must not persist request outcomes")

        def mark_media_request_succeeded(
            self, media_request_id: int, media_item_id: str
        ) -> None:
            raise AssertionError("fetch must not persist request outcomes")

        def mark_media_request_failed(
            self,
            media_request_id: int,
            failure_reason: str,
            failure_url: str,
            provider_item_id: str | None,
        ) -> None:
            raise AssertionError("fetch must not persist request outcomes")

    media_path = tmp_path / "media.mp4"
    media_path.write_bytes(b"video")
    media = make_media(str(media_path))
    downloader = FakeDownloader(
        MediaDownloadResult(
            media=media if outcome == "downloaded" else None,
            failure_reason="auth" if outcome == "failed" else None,
        )
    )
    repository = WriteFailingRepository(media if outcome == "cached" else None)
    service = MediaFetchService(repository, output_dir=tmp_path)
    candidate = make_candidate(downloader)
    request = service.resolve(candidate, 99)
    assert isinstance(request, ResolvedMediaRequest)

    result = service.fetch_resolved(candidate, 99, request)

    assert result.media == (None if outcome == "failed" else media)
    assert result.failure_reason == ("auth" if outcome == "failed" else None)
    assert result.newly_downloaded is (outcome == "downloaded")
    assert len(downloader.download_requests) == (0 if outcome == "cached" else 1)


def test_fetch_group_records_failure_for_every_resolved_duplicate(
    tmp_path: Path,
) -> None:
    downloader = FakeDownloader(MediaDownloadResult(media=None, failure_reason="auth"))
    repository = FakeRepository()
    service = MediaFetchService(repository, output_dir=tmp_path)
    first = make_candidate(downloader)
    second = make_candidate(downloader)
    request = service.resolve(first, 99)
    assert isinstance(request, ResolvedMediaRequest)

    result = service.fetch_group([first, second], [99, 100], request)

    assert result.failure_reason == "auth"
    assert len(downloader.download_requests) == 1
    assert [(failure[0], failure[1]) for failure in repository.failed_requests] == [
        (99, "auth"),
        (100, "auth"),
    ]


def test_fetch_returns_download_failure_without_insert(tmp_path: Path) -> None:
    downloader = FakeDownloader(MediaDownloadResult(media=None, failure_reason="auth"))
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.url == "https://www.instagram.com/reel/ABC123"
    assert result.failure_reason == "auth"
    assert repository.inserted == []
    assert repository.failed_requests == [
        (
            99,
            "auth",
            "https://www.instagram.com/reel/ABC123",
            "ABC123",
        )
    ]


def test_fetch_records_blocked_download_failure(tmp_path: Path) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None, failure_reason="blocked")
    )
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.failure_reason == "blocked"
    assert repository.failed_requests[0][1] == "blocked"


def test_fetch_returns_resolution_failure_without_cache_lookup_or_download(
    tmp_path: Path,
) -> None:
    downloader = FakeDownloader(MediaDownloadResult(media=None), unresolved=True)
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.failure_reason == "unsupported"
    assert repository.lookup is None
    assert downloader.download_requests == []
    assert repository.failed_requests[0][1] == "unsupported"


def test_fetch_handles_resolution_error_without_cache_lookup_or_download(
    tmp_path: Path,
) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None),
        resolution_error=ResolutionError("https://example.com/bad", "auth"),
    )
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.url == "https://example.com/bad"
    assert result.failure_reason == "auth"
    assert repository.lookup is None
    assert downloader.download_requests == []
    assert repository.failed_requests[0][1:3] == (
        "auth",
        "https://example.com/bad",
    )


def test_fetch_reports_normalized_unknown_resolution_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None),
        resolution_error=ResolutionError("https://example.com/bad", "unknown"),
    )
    service = MediaFetchService(FakeRepository(cached=None), output_dir=tmp_path)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        media_fetch_module.logger,
        "exception",
        lambda _message, **kwargs: calls.append(kwargs),
    )

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.failure_reason == "unknown"
    assert calls == [{"extra": {"event_code": "media.resolve_normalized_unknown"}}]


@pytest.mark.parametrize("failure_reason", ["auth", "blocked", "unsupported"])
def test_fetch_excludes_recognized_resolution_errors_from_error_reporting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_reason: DownloadFailureReason,
) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None),
        resolution_error=ResolutionError(
            "https://example.com/recognized",
            failure_reason,
        ),
    )
    service = MediaFetchService(FakeRepository(cached=None), output_dir=tmp_path)
    monkeypatch.setattr(
        media_fetch_module.logger,
        "exception",
        lambda *_args, **_kwargs: pytest.fail("recognized outcome was reported"),
    )

    service.fetch(make_candidate(downloader), media_request_id=99)


def test_fetch_records_unexpected_resolution_exception_as_unknown(
    tmp_path: Path,
) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None),
        resolve_exception=RuntimeError("unexpected resolver failure"),
    )
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.failure_reason == "unknown"
    assert repository.lookup is None
    assert repository.failed_requests[0][0:2] == (99, "unknown")


def test_provider_error_snapshot_uses_resolved_download_context(tmp_path: Path) -> None:
    snapshots: list[error_reporter.ErrorSnapshot] = []

    class ReportingDownloader(FakeDownloader):
        def resolve(self, candidate: UrlCandidate) -> ResolveResult:
            request = super().resolve(candidate).request
            assert request is not None
            return ResolveResult(
                request=ResolvedMediaRequest(
                    url=request.url,
                    normalized_url=request.normalized_url,
                    downloader=self,
                    provider_item_ref=ProviderItemRef("instagram", "story", "ABC123"),
                )
            )

        def download(
            self,
            request: ResolvedMediaRequest,
            context: DownloadContext,
        ) -> MediaDownloadResult:
            record = logging.LogRecord(
                "provider",
                logging.ERROR,
                __file__,
                1,
                "provider failed",
                (),
                None,
            )
            record.event_code = "provider.download_unexpected"
            snapshots.append(error_reporter.snapshot_from_record(record))
            return super().download(request, context)

    downloader = ReportingDownloader(MediaDownloadResult(media=None))
    service = MediaFetchService(FakeRepository(cached=None), output_dir=tmp_path)

    service.fetch(make_candidate(downloader), media_request_id=99)

    assert len(snapshots) == 1
    assert snapshots[0].media_request_ids == (99,)
    assert snapshots[0].provider == "instagram"
    assert snapshots[0].media_kind == "story"
    assert snapshots[0].component == "download"


def test_fetch_records_unexpected_download_exception_as_unknown(
    tmp_path: Path,
) -> None:
    downloader = FakeDownloader(
        MediaDownloadResult(media=None),
        download_exception=RuntimeError("unexpected downloader failure"),
    )
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.failure_reason == "unknown"
    assert repository.failed_requests == [
        (
            99,
            "unknown",
            "https://www.instagram.com/reel/ABC123",
            "ABC123",
        )
    ]


def test_fetch_rejects_identity_mismatch_as_unknown_failure(tmp_path: Path) -> None:
    mismatched = make_media(str(tmp_path / "other.mp4"))
    mismatched.provider_item_id = "OTHER"
    mismatched.id = "instagram:reel:OTHER"
    downloader = FakeDownloader(MediaDownloadResult(media=mismatched))
    repository = FakeRepository(cached=None)
    service = MediaFetchService(repository, output_dir=tmp_path)

    result = service.fetch(make_candidate(downloader), media_request_id=99)

    assert result.media is None
    assert result.failure_reason == "unknown"
    assert repository.inserted == []
    assert repository.failed_requests[0][1] == "unknown"
    assert repository.failed_requests[0][3] == "ABC123"
