"""Stop a scan without waiting out a long rate-limit sleep."""

import threading
import time

_local = threading.local()


class ScanCancelled(Exception):
    """The person clicked Cancel. The scan should stop."""


def bind_cancel(event) -> None:
    """Remember the scan's cancel event on this thread. None clears it."""
    _local.event = event


def cancel_requested() -> bool:
    event = getattr(_local, "event", None)
    return event is not None and event.is_set()


def interruptible_sleep(seconds: float) -> None:
    """Sleep in short slices. Cancel ends the wait within about a fifth of a second."""
    remaining = max(0.0, float(seconds or 0))
    while remaining > 0:
        if cancel_requested():
            raise ScanCancelled("You stopped this scan.")
        step = min(0.2, remaining)
        time.sleep(step)
        remaining -= step
    if cancel_requested():
        raise ScanCancelled("You stopped this scan.")
