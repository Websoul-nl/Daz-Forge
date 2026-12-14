"""Cooperative cancellation and throttled progress for product inspection."""
from dataclasses import dataclass
from time import monotonic
from typing import Callable

from forge.cancellation import OperationCancelled


class InspectionCancelled(OperationCancelled):
    """The user stopped the inspection; no partial inventory should be used."""


@dataclass(frozen=True)
class ScanProgress:
    phase: str
    checked: int
    unit: str
    total: int | None = None
    resolved: int | None = None
    queued: int | None = None

    def summary(self) -> str:
        count = f"{self.checked:,}"
        if self.total is not None:
            count += f" / {self.total:,}"
        bits = [f"{count} {self.unit}"]
        if self.resolved is not None:
            bits.append(f"{self.resolved:,} files resolved")
        if self.queued is not None:
            bits.append(f"{self.queued:,} queued")
        return "  |  ".join(bits)


class ScanControl:
    def __init__(self, *, notify: Callable[[ScanProgress], None] = lambda _: None,
                 cancelled: Callable[[], bool] = lambda: False, interval: float = .15):
        self._notify = notify
        self._cancelled = cancelled
        self._interval = interval
        self._last = 0.0
        self._phase = ""

    def check(self) -> None:
        if self._cancelled():
            raise InspectionCancelled()

    def report(self, phase: str, checked: int, unit: str, *, total: int | None = None,
               resolved: int | None = None, queued: int | None = None, force: bool = False) -> None:
        self.check()
        now = monotonic()
        if force or phase != self._phase or now - self._last >= self._interval:
            self._phase, self._last = phase, now
            self._notify(ScanProgress(phase, checked, unit, total, resolved, queued))
            self.check()
