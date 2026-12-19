"""Stop calling a catalog after repeated timeouts in one scan."""

import httpx


class OutageBreaker:
    """Three consecutive timeouts or network errors close the service for this scan."""

    def __init__(self) -> None:
        self.strikes = 0
        self.stopped = False

    def reset(self) -> None:
        self.strikes = 0
        self.stopped = False

    def note(self, exc: BaseException) -> None:
        if not isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            return
        self.strikes += 1
        if self.strikes >= 3:
            self.stopped = True

    def success(self) -> None:
        if not self.stopped:
            self.strikes = 0
