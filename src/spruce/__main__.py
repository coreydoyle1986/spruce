import uvicorn

from spruce.app import create_app
from spruce.config import load_settings


def main() -> None:
    settings = load_settings()
    uvicorn.run(create_app(settings), host=settings.listen_host, port=settings.port, log_config=None)


if __name__ == "__main__":
    main()
