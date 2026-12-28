from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ig_reel_downloader import error_reporter
from ig_reel_downloader.constants import X_PAGE_METADATA_VERSION
from ig_reel_downloader.downloaders.base import (
    DownloadContext,
    DownloadFailureReason,
    ProviderItemRef,
    ResolutionError,
    ResolvedMediaRequest,
    UrlCandidate,
)
from ig_reel_downloader.repository.base import Repository
from ig_reel_downloader.repository.models import MediaItem

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaFetchResult:
    media: MediaItem | None
    url: str
    failure_reason: DownloadFailureReason | None = None
    skipped: bool = False
    newly_downloaded: bool = False
    user_notice: str | None = None


class MediaFetchService:
    def __init__(self, repository: Repository, output_dir: Path) -> None:
        self.repository = repository
        self.output_dir = output_dir

    def fetch(
        self,
        candidate: UrlCandidate,
        media_request_id: int,
    ) -> MediaFetchResult:
        resolved = self.resolve(candidate, media_request_id)
        if isinstance(resolved, MediaFetchResult):
            return resolved
        return self.fetch_group([candidate], [media_request_id], resolved)

    def resolve(
        self,
        candidate: UrlCandidate,
        media_request_id: int,
    ) -> ResolvedMediaRequest | MediaFetchResult:
        result_url = candidate.normalized_url or candidate.url
        try:
            resolve_result = candidate.downloader.resolve(candidate)
        except ResolutionError as error:
            if error.failure_reason == "unknown":
                with error_reporter.bind_context(
                    media_request_ids=(media_request_id,),
                    provider=candidate.provider,
                    media_kind=candidate.link_type,
                    stage="resolve",
                ):
                    logger.exception(
                        "Unexpected normalized media resolution failure",
                        extra={"event_code": "media.resolve_normalized_unknown"},
                    )
            self._record_failure(
                media_request_id,
                candidate,
                error.url,
                error.failure_reason,
            )
            return MediaFetchResult(
                media=None,
                url=error.url,
                failure_reason=error.failure_reason,
            )
        except Exception:
            with error_reporter.bind_context(
                media_request_ids=(media_request_id,),
                provider=candidate.provider,
                media_kind=candidate.link_type,
                stage="resolve",
            ):
                logger.exception(
                    "Unexpected error while resolving media",
                    extra={"event_code": "media.resolve_unexpected"},
                )
            self._record_failure(
                media_request_id,
                candidate,
                result_url,
                "unknown",
            )
            return MediaFetchResult(
                media=None,
                url=result_url,
                failure_reason="unknown",
            )
        if resolve_result.skipped:
            self._record_failure(
                media_request_id,
                candidate,
                result_url,
                "unsupported",
            )
            return MediaFetchResult(media=None, url=result_url, skipped=True)
        if resolve_result.request is None:
            failure_reason = resolve_result.failure_reason or "unknown"
            self._record_failure(
                media_request_id,
                candidate,
                result_url,
                failure_reason,
            )
            return MediaFetchResult(
                media=None,
                url=result_url,
                failure_reason=failure_reason,
                user_notice=resolve_result.user_notice,
            )

        return resolve_result.request

    def fetch_group(
        self,
        candidates: list[UrlCandidate],
        media_request_ids: list[int],
        request: ResolvedMediaRequest,
    ) -> MediaFetchResult:
        result = self.fetch_resolved(
            candidates[0],
            media_request_ids[0],
            request,
            media_request_ids=tuple(media_request_ids),
        )
        self.record_group_result(candidates, media_request_ids, request, result)
        return result

    def record_group_result(
        self,
        candidates: list[UrlCandidate],
        media_request_ids: list[int],
        request: ResolvedMediaRequest,
        result: MediaFetchResult,
    ) -> None:
        first_error: Exception | None = None
        media_persisted = not result.newly_downloaded
        for candidate, media_request_id in zip(
            candidates, media_request_ids, strict=True
        ):
            try:
                if result.media is not None:
                    if media_persisted:
                        self.repository.mark_media_request_succeeded(
                            media_request_id, result.media.id
                        )
                    else:
                        self.repository.insert_media_for_request(
                            media_request_id, result.media
                        )
                        media_persisted = True
                else:
                    self._record_failure(
                        media_request_id,
                        candidate,
                        result.url,
                        result.failure_reason or "unknown",
                        request.provider_item_ref,
                    )
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def fetch_resolved(
        self,
        candidate: UrlCandidate,
        media_request_id: int,
        request: ResolvedMediaRequest,
        *,
        media_request_ids: tuple[int, ...] | None = None,
    ) -> MediaFetchResult:
        del candidate
        context_request_ids = media_request_ids or (media_request_id,)
        ref = request.provider_item_ref
        cached = self.repository.get_media_by_provider_item(
            ref.provider,
            ref.media_kind,
            ref.provider_item_id,
        )
        if cached is not None and _is_reusable(cached):
            logger.debug(
                "Cache hit: %s:%s %s",
                cached.provider,
                cached.media_kind,
                cached.provider_item_id,
            )
            return MediaFetchResult(
                media=cached, url=request.normalized_url or request.url
            )

        logger.debug(
            "Downloading %s:%s %s...",
            ref.provider,
            ref.media_kind,
            ref.provider_item_id,
        )
        try:
            with error_reporter.bind_context(
                media_request_ids=context_request_ids,
                provider=ref.provider,
                media_kind=ref.media_kind,
                stage="download",
            ):
                download_result = request.downloader.download(
                    request,
                    DownloadContext(output_dir=self.output_dir),
                )
        except Exception:
            failure_url = request.normalized_url or request.url
            with error_reporter.bind_context(
                media_request_ids=context_request_ids,
                provider=ref.provider,
                media_kind=ref.media_kind,
                stage="download",
            ):
                logger.exception(
                    "Unexpected error while downloading media",
                    extra={"event_code": "media.download_unexpected"},
                )
            return MediaFetchResult(
                media=None,
                url=failure_url,
                failure_reason="unknown",
            )
        if download_result.media is None:
            failure_reason = download_result.failure_reason or "unknown"
            failure_url = request.normalized_url or request.url
            logger.warning(
                "Download failed for %s:%s %s: %s",
                ref.provider,
                ref.media_kind,
                ref.provider_item_id,
                failure_reason,
            )
            return MediaFetchResult(
                media=None,
                url=failure_url,
                failure_reason=failure_reason,
            )

        if not _identity_matches(download_result.media, ref):
            failure_url = request.normalized_url or request.url
            with error_reporter.bind_context(
                media_request_ids=context_request_ids,
                provider=ref.provider,
                media_kind=ref.media_kind,
                stage="validate_identity",
            ):
                logger.error(
                    "Downloader returned an unexpected media identity",
                    extra={"event_code": "media.identity_mismatch"},
                )
            return MediaFetchResult(
                media=None,
                url=failure_url,
                failure_reason="unknown",
            )

        duration_str = _duration_str(download_result.media)
        logger.debug(
            "Downloaded %s:%s %s%s",
            download_result.media.provider,
            download_result.media.media_kind,
            download_result.media.provider_item_id,
            f" ({duration_str})" if duration_str else "",
        )
        return MediaFetchResult(
            media=download_result.media,
            url=request.normalized_url or request.url,
            newly_downloaded=True,
        )

    def _record_failure(
        self,
        media_request_id: int,
        candidate: UrlCandidate,
        url: str,
        failure_reason: DownloadFailureReason,
        ref: ProviderItemRef | None = None,
    ) -> None:
        identity = ref or candidate.local_ref
        self.repository.mark_media_request_failed(
            media_request_id,
            failure_reason,
            url,
            identity.provider_item_id if identity is not None else None,
        )


def _duration_str(media: MediaItem) -> str:
    parts = []
    for asset in media.assets:
        if asset.duration_seconds is not None:
            parts.append(f"{asset.asset_type}={asset.duration_seconds}s")
        elif asset.file_size_bytes is not None:
            parts.append(f"{asset.asset_type}={_format_size(asset.file_size_bytes)}")
    return ", ".join(parts)


def _format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / 1024 / 1024:.1f}MiB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f}KiB"
    return f"{size_bytes}B"


def _is_reusable(media: MediaItem) -> bool:
    if (
        media.provider == "x"
        and "text_only" in media.metadata
        and media.metadata.get("x_page_metadata_version") != X_PAGE_METADATA_VERSION
    ):
        return False
    if not media.assets:
        return media.metadata.get("text_only") is True
    return all(Path(asset.filepath).is_file() for asset in media.assets)


def _identity_matches(media: MediaItem, ref: ProviderItemRef) -> bool:
    return (
        media.provider == ref.provider
        and media.media_kind == ref.media_kind
        and media.provider_item_id == ref.provider_item_id
        and media.id == ref.media_id
    )
