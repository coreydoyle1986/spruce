"""Open Spruce on this computer and point the browser at it.

Data lives in the operating system's app folder unless SPRUCE_DATA_DIR is set.
The server listens only on 127.0.0.1. Port 8490 is used when it is free.
"""

from __future__ import annotations

import os
import signal
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

DEFAULT_PORT = 8490
HOST = "127.0.0.1"


def app_data_dir(platform: str | None = None, home: Path | None = None, environ: dict | None = None) -> Path:
    """The standard place to keep Spruce's database when no data folder is configured."""
    system = platform or sys.platform
    env = os.environ if environ is None else environ
    base = Path(home).expanduser() if home is not None else Path.home()
    if system == "win32":
        local = env.get("LOCALAPPDATA") or str(base / "AppData" / "Local")
        return Path(local) / "Spruce"
    if system == "darwin":
        return base / "Library" / "Application Support" / "Spruce"
    shared = env.get("XDG_DATA_HOME")
    root = Path(shared) if shared else base / ".local" / "share"
    return root / "spruce"


def port_is_free(host: str, port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, port))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def choose_port(host: str = HOST, preferred: int = DEFAULT_PORT) -> int:
    """Use 8490 when nothing else has it. Otherwise take a free localhost port."""
    if preferred and port_is_free(host, preferred):
        return preferred
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])
    finally:
        probe.close()


def desktop_environment(environ: dict | None = None, platform: str | None = None, home: Path | None = None) -> dict[str, str]:
    """Environment for a local desktop launch. An existing SPRUCE_DATA_DIR is kept."""
    env = dict(os.environ if environ is None else environ)
    if not str(env.get("SPRUCE_DATA_DIR") or "").strip():
        env["SPRUCE_DATA_DIR"] = str(app_data_dir(platform, home, env))
    env["SPRUCE_DESKTOP"] = "1"
    env["SPRUCE_LISTEN_HOST"] = HOST
    env["SPRUCE_BIND_ADDR"] = HOST
    env.setdefault("KEEPER_LIBRARIES", "1")
    return env


class DesktopServer:
    """The local Spruce process. start() returns once /health answers."""

    def __init__(self, environ: dict | None = None, browser=None, port: int | None = None):
        self.environ = desktop_environment(environ)
        self.browser = webbrowser.open if browser is None else browser
        self.port = port
        self.server = None
        self.thread = None
        self.url = ""

    def start(self) -> str:
        import uvicorn

        from spruce.app import create_app
        from spruce.config import load_settings

        os.environ.update(self.environ)
        port = self.port or choose_port()
        self.environ["SPRUCE_PORT"] = str(port)
        os.environ["SPRUCE_PORT"] = str(port)
        settings = load_settings(self.environ)
        config = uvicorn.Config(create_app(settings), host=HOST, port=port, log_config=None)
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.server.run, name="spruce-desktop", daemon=True)
        self.thread.start()
        self.url = f"http://{HOST}:{port}/"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self._healthy():
                self.browser(self.url)
                return self.url
            if self.thread is not None and not self.thread.is_alive():
                break
            time.sleep(0.05)
        self.stop()
        raise RuntimeError("Spruce did not start.")

    def wait(self) -> None:
        if self.thread is not None:
            self.thread.join()

    def stop(self) -> None:
        if self.server is not None:
            self.server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.thread = None

    def _healthy(self) -> bool:
        try:
            with urllib.request.urlopen(self.url + "health", timeout=0.4) as response:
                return response.status == 200
        except (OSError, ValueError):
            return False


def maybe_tray(desktop: DesktopServer):
    """A quit icon when pystray is installed and a desktop session exists."""
    if os.environ.get("SPRUCE_NO_TRAY", "").strip() in {"1", "true", "yes"}:
        return None
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return None
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    image = Image.new("RGB", (64, 64), "#164636")
    draw = ImageDraw.Draw(image)
    draw.polygon([(32, 8), (12, 56), (52, 56)], fill="#2FB379")

    def _quit(_icon, _item):
        _icon.stop()
        desktop.stop()

    icon = pystray.Icon("spruce", image, "Spruce", pystray.Menu(pystray.MenuItem("Quit Spruce", _quit)))
    threading.Thread(target=icon.run, name="spruce-tray", daemon=True).start()
    return icon


def main() -> None:
    desktop = DesktopServer()
    desktop.start()
    tray = maybe_tray(desktop)

    def _stop(_signum=None, _frame=None):
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        desktop.stop()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)
    try:
        if tray is None:
            desktop.wait()
        else:
            while desktop.thread is not None and desktop.thread.is_alive():
                time.sleep(0.2)
    finally:
        desktop.stop()


if __name__ == "__main__":
    main()
