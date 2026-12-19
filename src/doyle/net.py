"""Spruce has no model gateway. A private URL check is kept for the carried-over test."""

from urllib.parse import urlparse

from keeper.errors import ConfigError


def assert_private_gateway_url(url: str) -> str:
    if not url:
        return url
    host = (urlparse(url).hostname or "").casefold()
    if host.startswith("192.168.") or host.startswith("10.") or host.startswith("172."):
        return url
    raise ConfigError("The gateway URL must stay on the private network.")
