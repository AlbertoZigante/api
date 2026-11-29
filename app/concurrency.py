"""Concurrency control for CPU-heavy endpoints (nesting): a total cap and a fair admission policy on top of it."""
import asyncio
import threading
import time


class SlotLimiter:
    """`acquire()` never waits: it answers immediately, so an overloaded server returns
    503 `busy` (clients retry) instead of piling up threads that all slow each other down."""

    def __init__(self, slots: int) -> None:
        self.slots = max(0, slots)
        self._sem = threading.BoundedSemaphore(self.slots) if self.slots else None

    def acquire(self) -> bool:
        return bool(self._sem and self._sem.acquire(blocking=False))

    def release(self) -> None:
        if self._sem:
            self._sem.release()


class FairAdmission:
    """R10: who may take one of the (few) nesting slots of THIS instance.

    Lives in the event loop (no locks needed: there is no `await` between a check and the counter it protects) and
    counts per instance on purpose: the workers it guards are per instance too.

    On top of the total cap (SlotLimiter) it enforces
      - at most `per_caller` running nestings per signed-in user              -> 429 concurrent_limit
      - at most `per_ip` per client IP (a swarm of accounts from one place)   -> 429 concurrent_limit
      - at most `class_limit` for a whole plan class (free users together)    -> waits, then 503 busy
        so a flood of free accounts can never occupy the slots paying users need
    and it WAITS up to `wait_s` for a slot instead of failing at once, so a short burst is absorbed rather than shown
    to honest users as an error.
    """

    def __init__(self, per_caller: int = 1, per_ip: int = 3, wait_s: float = 1.0) -> None:
        self.per_caller, self.per_ip, self.wait_s = per_caller, per_ip, wait_s
        self._caller: dict[str, int] = {}
        self._ip: dict[str, int] = {}
        self._class: dict[str, int] = {}

    @staticmethod
    def _inc(d: dict[str, int], k: str) -> None:
        d[k] = d.get(k, 0) + 1

    @staticmethod
    def _dec(d: dict[str, int], k: str) -> None:
        d[k] = d.get(k, 1) - 1
        if d[k] <= 0:
            d.pop(k, None)

    async def acquire(self, slots: SlotLimiter, caller: str, ip: str, klass: str | None = None,
                      class_limit: int | None = None) -> "Ticket":
        from .errors import ApiError  # local: errors imports nothing from here, keeps this module import-light

        if self.per_caller and self._caller.get(caller, 0) >= self.per_caller:
            raise ApiError(429, "concurrent_limit", "You already have a nesting running; wait for it to finish",
                           headers={"Retry-After": "1"})
        if self.per_ip and self._ip.get(ip, 0) >= self.per_ip:
            raise ApiError(429, "concurrent_limit", "Too many nestings running from your network; retry shortly",
                           headers={"Retry-After": "1"})
        self._inc(self._caller, caller)  # reserved BEFORE waiting: two requests of one user cannot both pass the check
        self._inc(self._ip, ip)
        deadline = time.monotonic() + self.wait_s
        try:
            while True:
                class_ok = class_limit is None or klass is None or self._class.get(klass, 0) < class_limit
                if class_ok and slots.acquire():
                    if klass is not None:
                        self._inc(self._class, klass)
                    return Ticket(self, slots, caller, ip, klass)
                if time.monotonic() >= deadline:
                    raise ApiError(503, "busy", "Too many nesting requests in progress; retry shortly",
                                   headers={"Retry-After": "1"})
                await asyncio.sleep(0.05)
        except BaseException:
            self._dec(self._caller, caller)
            self._dec(self._ip, ip)
            raise


class Ticket:
    def __init__(self, owner: FairAdmission, slots: SlotLimiter, caller: str, ip: str, klass: str | None) -> None:
        self._owner, self._slots, self._caller, self._ip, self._klass = owner, slots, caller, ip, klass
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._owner._dec(self._owner._caller, self._caller)
        self._owner._dec(self._owner._ip, self._ip)
        if self._klass is not None:
            self._owner._dec(self._owner._class, self._klass)
        self._slots.release()
