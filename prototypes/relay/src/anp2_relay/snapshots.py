"""Refresh public read snapshots on a single relay worker."""

import logging
import time
from concurrent.futures import Future
from threading import Condition, RLock, Thread, current_thread

_LOG = logging.getLogger(__name__)
_MISSING = object()
_NEVER = float("-inf")
_monotonic = time.monotonic
HOT_SECONDS = 600
IDLE_SECONDS = 300
RETRY_SECONDS = 15
READ_SECONDS = 2
COLD_SECONDS = 15
STALE_SECONDS = 900
STOP_SECONDS = 5


class SnapshotUnavailable(Exception):
    pass


class Snapshot:
    def __init__(self, owner, name, seconds, load):
        self.owner = owner
        self.name = name
        self.seconds = seconds
        self.load = load
        self.value = _MISSING
        self.revision = self.built_revision = 0
        self.required_revision = 0
        self.failed_revision = None
        self.first_failure = None
        self.completed = self.last_read = self.retry_at = _NEVER

    def __call__(self, *, visitor=True):
        return self.owner.read(self, visitor=visitor)

    def invalidate(self, *, strict=False):
        with self.owner.changed:
            self.revision += 1
            if strict:
                self.required_revision = self.revision

    def acceptable(self, now):
        return (self.seconds and self.value is not _MISSING
                and self.built_revision >= self.required_revision
                and (self.first_failure is None or now < self.first_failure + STALE_SECONDS))

    def due(self, now):
        interval = self.seconds if now - self.last_read <= HOT_SECONDS else IDLE_SECONDS
        return max(self.completed + interval, self.retry_at)


class Snapshots:
    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.changed = Condition()
        self._build_lock = RLock()
        self._entries = []
        self._pending = {}
        self._thread = None

    def register(self, name, seconds, load):
        entry = Snapshot(self, name, seconds, load)
        self._entries.append(entry)
        return entry

    def invalidate_strict(self):
        with self.changed:
            for entry in self._entries:
                entry.invalidate(strict=True)

    def start(self):
        with self.changed:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = Thread(target=self._run, name="relay-snapshots", daemon=True)
            self._thread.start()

    def stop(self):
        with self.changed:
            worker = self._thread
            self._thread = None
            self._cancel_pending()
        if worker is not None and worker is not current_thread() and worker.is_alive():
            worker.join(STOP_SECONDS)

    def _cancel_pending(self):
        for job in self._pending.values():
            job.cancel()
        self._pending.clear()
        self.changed.notify_all()

    def read(self, entry, *, visitor=True):
        with self.changed:
            now = self.clock()
            if visitor:
                entry.last_read = now
            arrived = entry.revision
            warm = entry.acceptable(now)
            deadline = _monotonic() + (READ_SECONDS if warm else COLD_SECONDS)
        while True:
            with self.changed:
                now = self.clock()
                acceptable = entry.acceptable(now)
                current = acceptable and entry.built_revision == entry.revision
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    if warm and acceptable:
                        return entry.value
                    raise SnapshotUnavailable()
                if now < entry.retry_at and (entry.value is _MISSING or entry.failed_revision == entry.revision):
                    if acceptable:
                        return entry.value
                    raise SnapshotUnavailable()
                if current and now < entry.completed + entry.seconds:
                    return entry.value
                worker = self._thread
                background = worker is not None and worker.is_alive()
                if entry not in self._pending:
                    self._pending[entry] = Future()
                    self.changed.notify()
                job = self._pending[entry]
                if background and current:
                    return entry.value
                # Readers are waiting, so build this one next.
                self._pending = {entry: job, **self._pending}

            # A loader can require a cold dependency on the same worker.
            if not background or current_thread() is worker:
                if self._build_lock.acquire(timeout=remaining):
                    try:
                        if _monotonic() < deadline:
                            self._build(entry, job)
                    finally:
                        self._build_lock.release()
            try:
                revision, value = job.result(max(0, deadline - _monotonic()))
            except Exception:
                with self.changed:
                    if (warm or _monotonic() < deadline) and entry.acceptable(self.clock()):
                        return entry.value
                raise SnapshotUnavailable() from None
            with self.changed:
                # Steady invalidation must not starve readers that came before it.
                if revision >= arrived and _monotonic() < deadline:
                    return value

    def _build(self, entry, job):
        with self._build_lock:
            with self.changed:
                if job.done():
                    return
                revision = entry.revision
            try:
                value = entry.load()
            except Exception as error:
                _LOG.warning("Snapshot refresh failed for %s", entry.name, exc_info=True)
                with self.changed:
                    if job.done():
                        return
                    now = self.clock()
                    if entry.first_failure is None:
                        entry.first_failure = now
                    entry.failed_revision = revision
                    entry.retry_at = now + RETRY_SECONDS
                    self._pending.pop(entry, None)
                    job.set_exception(error)
            else:
                with self.changed:
                    if job.done():
                        return
                    if revision >= entry.required_revision:
                        entry.value = value
                        entry.built_revision = revision
                        entry.completed = self.clock()
                        entry.failed_revision = entry.first_failure = None
                        entry.retry_at = _NEVER
                    self._pending.pop(entry, None)
                    job.set_result((revision, value))

    def _run(self):
        try:
            while True:
                with self.changed:
                    if current_thread() is not self._thread:
                        return
                    if self._pending:
                        entry, job = next(iter(self._pending.items()))
                    else:
                        now = self.clock()
                        entry = min((entry for entry in self._entries if entry.seconds),
                                    key=lambda entry: entry.due(now), default=None)
                        delay = entry.due(now) - now if entry else None
                        if delay is None or delay > 0:
                            self.changed.wait(delay)
                            continue
                        job = self._pending[entry] = Future()
                self._build(entry, job)
        except Exception:
            _LOG.exception("Snapshot worker stopped unexpectedly")
        finally:
            with self.changed:
                if current_thread() is self._thread:
                    self._thread = None
                    self._cancel_pending()
