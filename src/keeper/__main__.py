from keeper.config import assert_roots, load_settings
from keeper.logging_setup import setup_logging


def main() -> None:
    settings = load_settings()
    assert_roots(settings)
    setup_logging(settings.log_level)
    import uvicorn

    uvicorn.run(
        "keeper.app:create_default_app",
        factory=True,
        host=settings.listen_host,
        port=settings.port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
