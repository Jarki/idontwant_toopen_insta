import asyncio
import collections
import concurrent.futures
import contextvars
import datetime
import functools
import logging

from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from . import error_reporter, judgmental as judgmental_module
from .downloaders import (
    DownloaderRegistry,
    ProviderItemRef,
    ResolvedMediaRequest,
    UrlCandidate,
)
from .media_fetch import MediaFetchResult, MediaFetchService
from .renderers import RendererRegistry, UnsupportedMediaError
from .repository import models
from .telegram_sender import (
    TELEGRAM_RENDER_CONSTRAINTS,
    MediaRenderResult,
    MediaRenderTimedOut,
    TelegramMediaSender,
    soundcloud_keyboard,
)

logger = logging.getLogger(__name__)

DEFAULT_TELEGRAM_MEDIA_WRITE_TIMEOUT = 120.0

# Slow share resolution must not occupy the workers needed for downloads.
_FETCH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="media-fetch"
)


def _duration_summary(media: models.MediaItem) -> str:
    durations = [
        f"{a.duration_seconds or '?'}s"
        for a in media.assets
        if a.asset_type in {"audio", "video"}
    ]
    return ", ".join(durations) if durations else "no video"


def _user_display_name(
    first_name: str,
    last_name: str | None,
    username: str | None,
) -> str:
    name = " ".join(part for part in (first_name, last_name) if part)
    return f"{name} (@{username})" if username else name


def _media_type_name(provider: str, media_kind: str) -> str:
    provider_names = {
        "instagram": "Instagram",
        "reddit": "Reddit",
        "soundcloud": "SoundCloud",
        "tiktok": "TikTok",
        "x": "X",
        "youtube": "YouTube",
    }
    return f"{provider_names.get(provider, provider.title())} {media_kind}"


DEFAULT_TELEGRAM_READ_TIMEOUT = 30.0


class IgReelDownloaderApp:
    def __init__(
        self,
        bot_token: str,
        registry: DownloaderRegistry,
        fetch_service: MediaFetchService,
        renderer_registry: RendererRegistry,
        sender: TelegramMediaSender,
        telegram_media_write_timeout: float = DEFAULT_TELEGRAM_MEDIA_WRITE_TIMEOUT,
        telegram_read_timeout: float = DEFAULT_TELEGRAM_READ_TIMEOUT,
        judgmental_chance: float = 0.0,
        judgmental_gifs: collections.abc.Sequence[str] | None = None,
    ) -> None:
        self.telegram_media_write_timeout = telegram_media_write_timeout
        self.telegram_read_timeout = telegram_read_timeout
        self.registry = registry
        self.fetch_service = fetch_service
        self.renderer_registry = renderer_registry
        self.sender = sender
        self.judgmental_chance = judgmental_chance
        self.judgmental_gifs = list(judgmental_gifs) if judgmental_gifs else []
        # In-memory cache of Telegram file_ids for judgmental animations.
        # After the first successful URL-based send, we store the returned
        # file_id so subsequent sends use it directly (zero traffic, instant).
        self._judgmental_file_ids: dict[str, str] = {}
        self.app: Application = (
            ApplicationBuilder()
            .token(bot_token)
            .media_write_timeout(telegram_media_write_timeout)
            .read_timeout(telegram_read_timeout)
            .build()
        )
        self.app.add_handler(
            MessageHandler(
                filters.Regex(r"^/add-judgmental(?:@\w+)?(?:\s|$)"),
                self._add_judgmental_handler,
            )
        )
        self.app.add_handler(
            CommandHandler(
                "start",
                self._soundcloud_start_handler,
                filters=filters.ChatType.PRIVATE
                & filters.Regex(r"^/start(?:@\w+)? sc_[1-9][0-9]{0,18}$"),
            )
        )
        self.app.add_handler(CommandHandler("stats", self._stats_handler))
        self.app.add_handler(CommandHandler("top", self._top_handler))
        self.app.add_handler(MessageHandler(filters.TEXT, self._message_handler))
        self.app.add_error_handler(self._unexpected_error_handler)

    def _fetch_with_context(
        self,
        candidates: list[UrlCandidate],
        media_request_ids: list[int],
        request: ResolvedMediaRequest,
        deferred_errors: error_reporter.DeferredErrorSnapshots,
    ) -> MediaFetchResult:
        with (
            error_reporter.bind_context(
                media_request_ids=tuple(media_request_ids),
                provider=request.provider_item_ref.provider,
                media_kind=request.provider_item_ref.media_kind,
                stage="fetch",
            ),
            error_reporter.defer_error_snapshots(deferred_errors),
        ):
            return self.fetch_service.fetch_resolved(
                candidates[0],
                media_request_ids[0],
                request,
                media_request_ids=tuple(media_request_ids),
            )

    def _report_unexpected_once(
        self,
        error: BaseException,
        *,
        message: str,
        event_code: str,
    ) -> None:
        if getattr(error, "_ig_error_reported", False):
            return
        object.__setattr__(error, "_ig_error_reported", True)
        logger.error(
            message,
            exc_info=(type(error), error, error.__traceback__),
            extra={
                "event_code": event_code,
                "redact_exception_message": True,
            },
        )

    async def _unexpected_error_handler(
        self,
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        del update
        error = context.error
        if isinstance(error, BaseException):
            self._report_unexpected_once(
                error,
                message="Unhandled Telegram update error",
                event_code="telegram.unexpected_handler",
            )
        else:
            logger.error(
                "Unhandled Telegram update error",
                extra={"event_code": "telegram.unexpected_handler"},
            )

    async def _get_media_items(
        self,
        candidates: list[UrlCandidate],
        media_request_ids: list[int],
        early_resolutions: dict[int, ResolvedMediaRequest | MediaFetchResult],
    ) -> list[MediaFetchResult]:
        pending: dict[asyncio.Task[ResolvedMediaRequest | MediaFetchResult], int] = {}
        ready = list(early_resolutions.items())
        results: list[MediaFetchResult | None] = [None] * len(candidates)
        groups: dict[ProviderItemRef, list[int]] = {}
        requests: dict[ProviderItemRef, ResolvedMediaRequest] = {}
        fetch_tasks: dict[ProviderItemRef, asyncio.Task[MediaFetchResult]] = {}
        group_tasks: list[asyncio.Task[None]] = []
        deferred_errors: dict[
            ProviderItemRef, error_reporter.DeferredErrorSnapshots
        ] = {}
        resolution_errors: list[Exception] = []

        def finish_snapshots() -> None:
            for ref, deferred in deferred_errors.items():
                deferred.finish(
                    [media_request_ids[index] for index in sorted(groups[ref])]
                )

        async def fetch_group(ref: ProviderItemRef) -> MediaFetchResult:
            indices = groups[ref]
            context = contextvars.copy_context()
            return await asyncio.get_running_loop().run_in_executor(
                _FETCH_EXECUTOR,
                functools.partial(
                    context.run,
                    self._fetch_with_context,
                    [candidates[index] for index in indices],
                    [media_request_ids[index] for index in indices],
                    requests[ref],
                    deferred_errors[ref],
                ),
            )

        async def finish_group(ref: ProviderItemRef) -> None:
            result = await fetch_tasks[ref]
            indices = sorted(groups[ref])
            for index in indices:
                results[index] = result
            context = contextvars.copy_context()
            await asyncio.get_running_loop().run_in_executor(
                _FETCH_EXECUTOR,
                functools.partial(
                    context.run,
                    self.fetch_service.record_group_result,
                    [candidates[index] for index in indices],
                    [media_request_ids[index] for index in indices],
                    requests[ref],
                    result,
                ),
            )

        try:
            try:
                for index, (candidate, request_id) in enumerate(
                    zip(candidates, media_request_ids, strict=True)
                ):
                    if index not in early_resolutions:
                        task = asyncio.create_task(
                            asyncio.to_thread(
                                self.fetch_service.resolve, candidate, request_id
                            )
                        )
                        pending[task] = index

                while pending or ready:
                    if not ready:
                        done, _ = await asyncio.wait(
                            pending, return_when=asyncio.FIRST_COMPLETED
                        )
                        for task in sorted(done, key=pending.__getitem__):
                            index = pending.pop(task)
                            try:
                                ready.append((index, task.result()))
                            except Exception as exc:
                                resolution_errors.append(exc)

                    new_refs: list[ProviderItemRef] = []
                    for index, resolution in ready:
                        if isinstance(resolution, MediaFetchResult):
                            results[index] = resolution
                            continue
                        ref = resolution.provider_item_ref
                        if ref not in groups:
                            groups[ref] = []
                            requests[ref] = resolution
                            deferred_errors[ref] = (
                                error_reporter.DeferredErrorSnapshots()
                            )
                            new_refs.append(ref)
                        groups[ref].append(index)
                    ready = []

                    for ref in new_refs:
                        fetch_tasks[ref] = asyncio.create_task(fetch_group(ref))
            except BaseException:
                try:
                    finish_snapshots()
                except Exception:
                    logger.exception("Failed to finalize deferred error snapshots")
                raise

            finish_snapshots()
            for ref in fetch_tasks:
                group_tasks.append(asyncio.create_task(finish_group(ref)))
            outcomes = await asyncio.shield(
                asyncio.gather(*group_tasks, return_exceptions=True)
            )
            if resolution_errors:
                raise resolution_errors[0]
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
            assert all(result is not None for result in results)
            return [result for result in results if result is not None]
        except BaseException as original_error:

            async def drain() -> None:
                for task in pending:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                # Fetch workers cannot be stopped once running. Drain them and
                # persist their known groups before propagating the interruption.
                for ref in list(fetch_tasks)[len(group_tasks) :]:
                    group_tasks.append(asyncio.create_task(finish_group(ref)))
                await asyncio.gather(*group_tasks, return_exceptions=True)

            drain_task = asyncio.create_task(drain())
            later_cancellation: asyncio.CancelledError | None = None
            while not drain_task.done():
                try:
                    await asyncio.shield(drain_task)
                except asyncio.CancelledError as exc:
                    later_cancellation = exc
            drain_task.result()
            if later_cancellation is not None and not isinstance(
                original_error, asyncio.CancelledError
            ):
                raise later_cancellation from original_error
            raise

    async def _store_telegram_file_ids(
        self,
        render_results: list[MediaRenderResult],
        request_ids_by_media_object: dict[int, collections.deque[int]],
    ) -> None:
        for render_result in render_results:
            for asset_index, file_id in render_result.telegram_file_ids.items():
                try:
                    await asyncio.to_thread(
                        self.fetch_service.repository.update_media_asset_telegram_file_id,
                        render_result.media.id,
                        asset_index,
                        file_id,
                    )
                except Exception:
                    with error_reporter.bind_context(
                        media_request_ids=tuple(
                            request_ids_by_media_object[id(render_result.media)]
                        ),
                        provider=render_result.media.provider,
                        media_kind=render_result.media.media_kind,
                        stage="persist_telegram_file_id",
                    ):
                        logger.exception(
                            "Failed to store Telegram file_id for media asset",
                            extra={"event_code": "telegram.file_id_persist_failed"},
                        )

    async def _record_deliveries(
        self,
        render_results: list[MediaRenderResult],
        request_ids_by_media_object: dict[int, collections.deque[int]],
    ) -> None:
        await self._store_telegram_file_ids(
            render_results,
            request_ids_by_media_object,
        )
        delivered_request_ids = [
            request_id
            for result in render_results
            if result.sent
            for request_id in request_ids_by_media_object[id(result.media)]
        ]
        delivered_context_ids = tuple(dict.fromkeys(delivered_request_ids))
        try:
            with error_reporter.bind_context(
                media_request_ids=delivered_context_ids,
                stage="persist_delivery",
            ):
                await asyncio.to_thread(
                    self.fetch_service.repository.mark_media_requests_delivered,
                    delivered_request_ids,
                )
        except Exception as exc:
            with error_reporter.bind_context(
                media_request_ids=delivered_context_ids,
                stage="persist_delivery",
            ):
                self._report_unexpected_once(
                    exc,
                    message="Failed to persist delivered media requests",
                    event_code="telegram.delivery_persist_failed",
                )
            raise

    async def _record_media_requests(
        self,
        update: Update,
        candidates: list[UrlCandidate],
    ) -> list[int]:
        telegram_user = update.effective_user
        telegram_chat = update.effective_chat
        telegram_chat_id = telegram_chat.id if telegram_chat is not None else None
        now = datetime.datetime.now()
        telegram_user_id: int | None = None
        if telegram_user is not None:
            user = models.TelegramUser(
                id=telegram_user.id,
                username=telegram_user.username,
                first_name=telegram_user.first_name,
                last_name=telegram_user.last_name,
                language_code=telegram_user.language_code,
                is_bot=telegram_user.is_bot,
                created_at=now,
                updated_at=now,
            )
            telegram_user_id = user.id
            await asyncio.to_thread(
                self.fetch_service.repository.upsert_telegram_user,
                user,
            )

        requests = [
            models.MediaRequest(
                telegram_user_id=telegram_user_id,
                telegram_chat_id=telegram_chat_id,
                url=candidate.url,
                normalized_url=candidate.normalized_url,
                provider=candidate.provider,
                media_kind=candidate.link_type,
                provider_item_id=(
                    candidate.local_ref.provider_item_id
                    if candidate.local_ref is not None
                    else None
                ),
                created_at=now,
            )
            for candidate in candidates
        ]
        # MediaFetchService receives these request IDs below and records the
        # eventual success or failure.
        return await asyncio.to_thread(
            self.fetch_service.repository.insert_media_requests,
            requests,
        )

    async def _soundcloud_start_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        if (
            chat is None
            or not context.args
            or not self.registry.has_provider("soundcloud")
        ):
            return
        track_id = context.args[0].removeprefix("sc_")
        await chat.send_message(
            "SoundCloud player", reply_markup=soundcloud_keyboard(chat, track_id)
        )

    async def _stats_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        del context
        user = update.effective_user
        chat = update.effective_chat
        if user is None or chat is None:
            return

        stats = await asyncio.to_thread(
            self.fetch_service.repository.get_chat_user_stats,
            user.id,
            chat.id,
        )
        lines = [
            "📊 Stats for "
            + _user_display_name(user.first_name, user.last_name, user.username),
            f"🆔 {user.id}",
            "",
            "🎞️ Delivered by type",
        ]
        if stats.delivered_by_type:
            lines.extend(
                f"• {_media_type_name(item.provider, item.media_kind)}: {item.count}"
                for item in stats.delivered_by_type
            )
        else:
            lines.append("• None yet")
        lines.extend(
            [
                "",
                "📈 Request outcomes",
                f"📨 Requested: {stats.requested}",
                f"✅ Delivered: {stats.delivered}",
                f"⚠️ Failed delivery: {stats.delivery_failed}",
                f"❌ Failed download: {stats.download_failed}",
            ]
        )
        await chat.send_message("\n".join(lines))

    async def _top_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        del context
        chat = update.effective_chat
        if chat is None:
            return

        leaderboard = await asyncio.to_thread(
            self.fetch_service.repository.get_chat_leaderboard,
            chat.id,
        )
        if not leaderboard:
            await chat.send_message("No media requests recorded in this chat yet.")
            return

        lines = ["🏆 Top media requesters in this chat"]
        medals = ("🥇", "🥈", "🥉")
        for rank, entry in enumerate(leaderboard, start=1):
            prefix = medals[rank - 1] if rank <= len(medals) else f"{rank}."
            name = _user_display_name(
                entry.first_name,
                entry.last_name,
                entry.username,
            )
            lines.append(f"{prefix} {name} — {entry.count} requests")
        await chat.send_message("\n".join(lines))

    async def _add_judgmental_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        del context
        message = update.message
        chat = update.effective_chat
        if message is None or chat is None:
            return

        reply = message.reply_to_message
        animation = getattr(reply, "animation", None) if reply is not None else None
        file_id = getattr(animation, "file_id", None)
        if not isinstance(file_id, str) or not file_id:
            await chat.send_message(
                "Reply to a Telegram GIF/animation with /add-judgmental "
                "and I will remember it."
            )
            return

        file_unique_id = getattr(animation, "file_unique_id", None)
        if not isinstance(file_unique_id, str):
            file_unique_id = None
        await asyncio.to_thread(
            self.fetch_service.repository.add_judgmental_animation_file_id,
            file_id,
            file_unique_id,
        )
        await chat.send_message("Saved judgmental GIF.")

    async def _list_judgmental_file_ids(self) -> list[str]:
        try:
            return await asyncio.to_thread(
                self.fetch_service.repository.list_judgmental_animation_file_ids
            )
        except Exception:
            logger.exception("Failed to list judgmental animation file_ids")
            return []

    async def _send_judgmental_animation(
        self,
        update: Update,
        reply_to_message_id: int,
        file_ids: collections.abc.Sequence[str],
    ) -> bool:
        chat = update.effective_chat
        if chat is None:
            return False

        if file_ids:
            animation = judgmental_module.pick_gif(file_ids)
            try:
                await chat.send_animation(
                    animation=animation,
                    reply_to_message_id=reply_to_message_id,
                    write_timeout=self.telegram_media_write_timeout,
                    read_timeout=self.telegram_read_timeout,
                )
            except BadRequest as exc:
                await asyncio.to_thread(
                    self.fetch_service.repository.delete_judgmental_animation_file_id,
                    animation,
                )
                logger.warning(
                    "Failed to send stored judgmental GIF file_id %s: %s",
                    animation,
                    exc,
                )
                return False
            return True

        gif_url = judgmental_module.pick_gif(self.judgmental_gifs)
        try:
            # Fallback for deployments that have not seeded Telegram file_ids yet.
            # This path remains best-effort because Telegram must fetch the URL.
            file_id = self._judgmental_file_ids.get(gif_url)
            if file_id is not None:
                sent = await chat.send_animation(
                    animation=file_id,
                    reply_to_message_id=reply_to_message_id,
                    write_timeout=self.telegram_media_write_timeout,
                    read_timeout=self.telegram_read_timeout,
                )
            else:
                sent = await chat.send_animation(
                    animation=gif_url,
                    reply_to_message_id=reply_to_message_id,
                    write_timeout=self.telegram_media_write_timeout,
                    read_timeout=self.telegram_read_timeout,
                )
            if sent and sent.animation:
                self._judgmental_file_ids[gif_url] = sent.animation.file_id
                await asyncio.to_thread(
                    self.fetch_service.repository.add_judgmental_animation_file_id,
                    sent.animation.file_id,
                    getattr(sent.animation, "file_unique_id", None),
                )
        except BadRequest as exc:
            self._judgmental_file_ids.pop(gif_url, None)
            logger.warning("Failed to send judgmental GIF %s: %s", gif_url, exc)
            return False
        return True

    async def _message_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        sender = update.effective_sender
        sender_id = sender.id if sender is not None else "unknown"
        logger.debug("Got message from %s", sender_id)

        message = update.message
        if message is None or not message.text:
            return

        candidates = self.registry.extract_candidates(message.text)
        if not candidates:
            return

        media_request_ids = await self._record_media_requests(update, candidates)

        # Judgmental GIF chance — replace the download response with a GIF.
        judgmental_file_ids = await self._list_judgmental_file_ids()
        judgmental_options = judgmental_file_ids or self.judgmental_gifs
        resolutions_by_index: dict[int, ResolvedMediaRequest | MediaFetchResult] = {}
        if judgmental_module.should_fire(self.judgmental_chance, judgmental_options):
            # A message containing only shares needs at least one enabled
            # destination before it can be replaced by a GIF.
            if all(
                candidate.provider == "instagram" and candidate.link_type == "share"
                for candidate in candidates
            ):
                early_outcomes = await asyncio.gather(
                    *(
                        asyncio.to_thread(
                            self.fetch_service.resolve, candidate, request_id
                        )
                        for candidate, request_id in zip(
                            candidates, media_request_ids, strict=True
                        )
                    ),
                    return_exceptions=True,
                )
                early_resolutions: list[ResolvedMediaRequest | MediaFetchResult] = []
                for outcome in early_outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
                    early_resolutions.append(outcome)
                resolutions_by_index = dict(enumerate(early_resolutions))
                if not any(
                    isinstance(resolution, ResolvedMediaRequest)
                    for resolution in early_resolutions
                ):
                    return
            sent_judgmental_animation = await self._send_judgmental_animation(
                update,
                message.message_id,
                judgmental_file_ids,
            )
            if sent_judgmental_animation:
                # Only skip download if the GIF was sent successfully.
                return

        logger.info(
            "Received %d media request(s) from %s: %s",
            len(candidates),
            sender_id,
            [f"{c.provider}:{c.link_type}" for c in candidates],
        )

        fetch_results = await self._get_media_items(
            candidates,
            media_request_ids,
            resolutions_by_index,
        )
        media_items: list[models.MediaItem] = []
        request_ids_by_media_object: dict[int, collections.deque[int]] = {}
        for request_id, result in zip(
            media_request_ids,
            fetch_results,
            strict=True,
        ):
            if result.media is not None:
                media_id = id(result.media)
                if media_id not in request_ids_by_media_object:
                    media_items.append(result.media)
                    request_ids_by_media_object[media_id] = collections.deque()
                request_ids_by_media_object[media_id].append(request_id)

        if not media_items:
            return

        summaries = [
            f"{m.provider}:{m.media_kind} ({_duration_summary(m)})" for m in media_items
        ]
        logger.info(
            "Delivering %d media item(s) to user %s: %s",
            len(media_items),
            sender_id,
            summaries,
        )

        rendered_items = []
        for media in media_items:
            request_ids = tuple(request_ids_by_media_object[id(media)])
            with error_reporter.bind_context(
                media_request_ids=request_ids,
                provider=media.provider,
                media_kind=media.media_kind,
                stage="render",
            ):
                try:
                    rendered_items.append(
                        self.renderer_registry.render(
                            media, TELEGRAM_RENDER_CONSTRAINTS
                        )
                    )
                except UnsupportedMediaError:
                    continue
                except Exception as exc:
                    self._report_unexpected_once(
                        exc,
                        message="Unexpected media rendering failure",
                        event_code="telegram.render_unexpected",
                    )
                    raise

        upload_request_ids = tuple(
            dict.fromkeys(
                request_id
                for rendered_item in rendered_items
                for request_id in request_ids_by_media_object.get(
                    id(rendered_item.source), ()
                )
            )
        )

        try:
            with error_reporter.bind_context(
                media_request_ids=upload_request_ids,
                stage="telegram_upload",
            ):
                try:
                    render_results = await self.sender.send(update, rendered_items)
                except (MediaRenderTimedOut, TimedOut):
                    raise
                except Exception as exc:
                    self._report_unexpected_once(
                        exc,
                        message="Unexpected Telegram media upload failure",
                        event_code="telegram.upload_unexpected",
                    )
                    raise
        except MediaRenderTimedOut as exc:
            await self._record_deliveries(
                [*exc.completed_results, *exc.partial_results],
                request_ids_by_media_object,
            )
            with error_reporter.bind_context(
                media_request_ids=upload_request_ids,
                stage="telegram_upload",
            ):
                logger.exception(
                    "Timed out after partially sending media items",
                    extra={"event_code": "telegram.media_upload_timeout"},
                )
        except TimedOut:
            with error_reporter.bind_context(
                media_request_ids=upload_request_ids,
                stage="telegram_upload",
            ):
                logger.exception(
                    "Timed out while sending media items",
                    extra={"event_code": "telegram.media_upload_timeout"},
                )
        else:
            await self._record_deliveries(
                render_results,
                request_ids_by_media_object,
            )

    def run(self) -> None:
        self.app.run_polling()
