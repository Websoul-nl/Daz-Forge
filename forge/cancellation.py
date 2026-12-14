"""Cooperative cancellation for staged Forge operations."""

from threading import Event


class OperationCancelled(Exception):
    """Stopped before the operation published its output."""


class Cancellation:
    def __init__(self) -> None:
        self._event = Event()

    def request(self) -> None:
        self._event.set()

    def requested(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self.requested():
            raise OperationCancelled()


def no_cancel() -> None:
    pass


def copy_checked(source, target, check_cancel, chunk_size: int = 1024 * 1024) -> None:
    while True:
        check_cancel()
        chunk = source.read(chunk_size)
        if not chunk:
            return
        target.write(chunk)
