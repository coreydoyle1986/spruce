"""Start Spruce. Refuses to publish on every interface."""

import os
import sys
from pathlib import Path

REFUSED = {"", "0.0.0.0", "::", "[::]", "*"}


def main() -> None:
    publish = os.environ.get("SPRUCE_BIND_ADDR", os.environ.get("KEEPER_BIND_ADDR", "127.0.0.1")).strip()
    if publish in REFUSED:
        print(
            "Refusing to publish Spruce on every network interface. "
            "Set SPRUCE_BIND_ADDR to this NAS's LAN address, for example 192.168.1.20. "
            "Do not forward that port on the router.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        puid = int(os.environ.get("PUID", "1000"))
        pgid = int(os.environ.get("PGID", "1000"))
        for key in ("SPRUCE_DATA_DIR", "KEEPER_DATA_DIR", "KEEPER_OUTPUT_ROOT"):
            raw = os.environ.get(key, "").strip()
            if not raw:
                continue
            path = Path(raw)
            path.mkdir(parents=True, exist_ok=True)
            os.chown(path, puid, pgid)
        os.setgid(pgid)
        os.setuid(puid)
    args = sys.argv[1:] or ["-m", "spruce"]
    os.execv(sys.executable, [sys.executable, *args])


if __name__ == "__main__":
    main()
