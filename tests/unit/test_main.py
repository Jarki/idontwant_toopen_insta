from pathlib import Path

import pytest

from ig_reel_downloader import __main__ as main_module

DOWNLOADER_ENV_NAMES = (
    "INSTAGRAM_REEL_DOWNLOADER_ENABLED",
    "INSTAGRAM_POST_DOWNLOADER_ENABLED",
    "TIKTOK_DOWNLOADER_ENABLED",
    "REDDIT_DOWNLOADER_ENABLED",
    "X_DOWNLOADER_ENABLED",
    "YOUTUBE_DOWNLOADER_ENABLED",
    "SOUNDCLOUD_DOWNLOADER_ENABLED",
)


def test_main_does_not_run_migrations(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "telegram-token")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://app:password@postgres:5432/reels",
    )

    app_instances = []

    class FakeRepository:
        def __init__(self, database_url: str) -> None:
            self.database_url = database_url

        def create_database(self) -> None:
            raise AssertionError("bot startup must not run migrations")

    class FakeDownloader:
        def __init__(self, cookie_filepath: Path | None) -> None:
            self.cookie_filepath = cookie_filepath

    class FakeRegistry:
        def __init__(self, downloaders: list[object]) -> None:
            self.downloaders = downloaders

    class FakeFetchService:
        def __init__(self, repository: FakeRepository, output_dir: Path) -> None:
            self.repository = repository
            self.output_dir = output_dir

    fake_renderer_registry = object()

    class FakeSender:
        def __init__(
            self,
            telegram_media_write_timeout: float,
            telegram_read_timeout: float,
        ) -> None:
            self.telegram_media_write_timeout = telegram_media_write_timeout
            self.telegram_read_timeout = telegram_read_timeout

    class FakeApp:
        def __init__(
            self,
            bot_token: str,
            registry: FakeRegistry,
            fetch_service: FakeFetchService,
            renderer_registry: object,
            sender: FakeSender,
            *,
            telegram_media_write_timeout: float,
            telegram_read_timeout: float,
            judgmental_chance: float = 0.0,
            judgmental_gifs: object = None,
        ) -> None:
            self.bot_token = bot_token
            self.registry = registry
            self.fetch_service = fetch_service
            self.renderer_registry = renderer_registry
            self.sender = sender
            self.telegram_media_write_timeout = telegram_media_write_timeout
            self.telegram_read_timeout = telegram_read_timeout
            self.judgmental_chance = judgmental_chance
            self.judgmental_gifs = judgmental_gifs
            self.did_run = False
            app_instances.append(self)

        def run(self) -> None:
            self.did_run = True

    monkeypatch.setattr(
        main_module.ig_reel_downloader.repository.postgres,
        "PostgreSQLRepository",
        FakeRepository,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "InstagramReelDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "InstagramPostDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "TikTokDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "RedditDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "XDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "YouTubeDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "SoundCloudDownloader",
        FakeDownloader,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.downloaders,
        "DownloaderRegistry",
        FakeRegistry,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.media_fetch,
        "MediaFetchService",
        FakeFetchService,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.renderers,
        "default_renderer_registry",
        lambda: fake_renderer_registry,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.telegram_sender,
        "TelegramMediaSender",
        FakeSender,
    )
    monkeypatch.setattr(
        main_module.ig_reel_downloader.app,
        "IgReelDownloaderApp",
        FakeApp,
    )

    main_module.main()

    assert len(app_instances) == 1
    app = app_instances[0]
    assert (
        app.fetch_service.repository.database_url
        == "postgresql+psycopg://app:password@postgres:5432/reels"
    )
    assert app.fetch_service.output_dir == Path("output")
    assert [d.__class__.__name__ for d in app.registry.downloaders] == [
        "FakeDownloader",
        "FakeDownloader",
        "InstagramShareDownloader",
        "FakeDownloader",
        "FakeDownloader",
        "FakeDownloader",
        "FakeDownloader",
        "FakeDownloader",
    ]
    assert app.registry.downloaders[0].cookie_filepath == Path("assets/cookies.txt")
    assert app.renderer_registry is fake_renderer_registry
    assert app.sender.telegram_media_write_timeout == 120.0
    assert app.sender.telegram_read_timeout == 30.0
    assert app.judgmental_chance == 0.0  # default when env var absent
    assert app.judgmental_gifs is not None
    assert Path("output").is_dir()


def test_main_requires_database_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "telegram-token")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValueError, match="DATABASE_URL is not set"):
        main_module.main()


def test_main_rejects_non_psycopg_database_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "telegram-token")
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:password@postgres/reels")

    with pytest.raises(ValueError, match=r"postgresql\+psycopg"):
        main_module.main()


def test_build_downloaders_enables_all_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in DOWNLOADER_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    downloaders = main_module._build_downloaders(Path("assets/cookies.txt"))

    assert [downloader.__class__.__name__ for downloader in downloaders] == [
        "InstagramReelDownloader",
        "InstagramPostDownloader",
        "InstagramShareDownloader",
        "TikTokDownloader",
        "RedditDownloader",
        "XDownloader",
        "YouTubeDownloader",
        "SoundCloudDownloader",
    ]


@pytest.mark.parametrize(
    ("reel_enabled", "post_enabled"),
    [("true", "false"), ("false", "true")],
)
def test_build_downloaders_share_resolver_uses_only_enabled_instagram_kinds(
    monkeypatch: pytest.MonkeyPatch, reel_enabled: str, post_enabled: str
) -> None:
    monkeypatch.setenv("INSTAGRAM_REEL_DOWNLOADER_ENABLED", reel_enabled)
    monkeypatch.setenv("INSTAGRAM_POST_DOWNLOADER_ENABLED", post_enabled)
    downloaders = main_module._build_downloaders(Path("assets/cookies.txt"))
    share = next(
        item
        for item in downloaders
        if item.__class__.__name__ == "InstagramShareDownloader"
    )
    assert (share.reel_downloader is not None) == (reel_enabled == "true")
    assert (share.post_downloader is not None) == (post_enabled == "true")


def test_build_downloaders_omits_disabled_downloaders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("INSTAGRAM_REEL_DOWNLOADER_ENABLED", "false")
    monkeypatch.setenv("INSTAGRAM_POST_DOWNLOADER_ENABLED", "0")
    monkeypatch.setenv("TIKTOK_DOWNLOADER_ENABLED", "off")
    monkeypatch.setenv("REDDIT_DOWNLOADER_ENABLED", "no")
    monkeypatch.setenv("X_DOWNLOADER_ENABLED", "true")
    monkeypatch.setenv("YOUTUBE_DOWNLOADER_ENABLED", "1")
    monkeypatch.setenv("SOUNDCLOUD_DOWNLOADER_ENABLED", "false")

    downloaders = main_module._build_downloaders(Path("assets/cookies.txt"))

    assert [downloader.__class__.__name__ for downloader in downloaders] == [
        "XDownloader",
        "YouTubeDownloader",
    ]


def test_build_downloaders_can_disable_every_downloader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in DOWNLOADER_ENV_NAMES:
        monkeypatch.setenv(name, "false")

    assert main_module._build_downloaders(Path("assets/cookies.txt")) == []


def test_build_downloaders_rejects_invalid_boolean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TIKTOK_DOWNLOADER_ENABLED", "sometimes")

    with pytest.raises(
        ValueError,
        match="TIKTOK_DOWNLOADER_ENABLED must be a boolean",
    ):
        main_module._build_downloaders(Path("assets/cookies.txt"))
