"""Discovery-job lease: who owns a RUNNING job, and the thread that proves it (CORE #164).

T-706 replaced "``updatedAt`` doubles as a heartbeat" with an explicit lease on
the ``DiscoveryJob`` row (migration ``20261221000020_job_leases``):

* ``/discovery/start`` claims a QUEUED row by writing ``leaseOwner`` =
  :data:`LEASE_OWNER` and ``heartbeatAt`` = now, in one conditional UPDATE.
* While the worker runs, a :class:`JobLease` daemon thread renews
  ``heartbeatAt`` every :data:`JOB_HEARTBEAT_SECONDS`, independent of whether
  the discovery engine is printing progress.
* A RUNNING row whose ``heartbeatAt`` is older than :data:`JOB_LEASE_SECONDS`
  has no live owner and is reaped — safe with two overlapping API tasks or
  revisions, because a live owner keeps its heartbeat fresh.

This module holds no SQL: the renew callable is supplied by ``main`` so the
database access stays in one place. A renewal that reports the lease lost or a
cancellation requested *interrupts* the lease; the worker reads
:attr:`JobLease.reason` at its next checkpoint and stops without writing
findings. The reason is sticky, so a checkpoint that an SDK swallows is caught
again at the next one.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable

logger = logging.getLogger("cna-api.job_lease")

# How often a running job proves it is alive. Several renewals fit inside one
# lease, so a single slow or failed renewal never costs the job its lease.
JOB_HEARTBEAT_SECONDS = 30
# A RUNNING job whose heartbeat is older than this has no live owner (the
# process crashed or was killed) and is reaped. Six heartbeats: long enough to
# ride out a database blip, short enough that a crashed job surfaces in minutes
# instead of the 30-minute ``updatedAt`` rule it replaces.
JOB_LEASE_SECONDS = 180
# A QUEUED job older than this never received its ``/discovery/start`` (the
# web's dispatch failed or the API was down) and is reaped as "never started".
# The web dispatches right after creating the row, so a healthy start lands in
# well under a second; the lease length keeps the API and web rules aligned.
JOB_QUEUED_START_SECONDS = JOB_LEASE_SECONDS
# How often the in-process reaper sweeps for orphaned jobs. A crashed owner's
# row is caught within one lease plus one sweep, even if nothing polls it.
JOB_REAP_INTERVAL_SECONDS = JOB_HEARTBEAT_SECONDS
# How long shutdown waits for an in-flight sweep before closing the pool.
JOB_REAPER_STOP_TIMEOUT_SECONDS = 5
# A lease is claimed and its heartbeat started inside /discovery/start, before
# the job is submitted to the bounded discovery executor (``main``'s
# ``DISCOVERY_MAX_WORKERS``). When every worker is busy the job waits in the
# executor's queue; the heartbeat keeps the claim alive meanwhile. If no worker
# picks the job up within this bound — the executor is saturated by long
# discoveries, or the submission was lost — the heartbeat stops and the lease is
# unregistered, so the lease expires and the reaper ends the job ("start
# again") instead of it waiting, or staying RUNNING, indefinitely. A worker that
# reaches such a job later sees the lost lease at its first checkpoint and
# stops without writing.
JOB_WORKER_START_SECONDS = 15 * 60
# How long a SIGTERM/SIGINT handler waits for the owned-job release before
# chaining to the server's own handler — short, because it runs on the event loop.
JOB_SIGNAL_RELEASE_TIMEOUT_SECONDS = 2
# Identity written to ``DiscoveryJob.leaseOwner``: unique per process, readable
# in diagnostics (which host and pid held a job), and never reused by a later
# process on the same host because of the random suffix.
LEASE_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"

# Results of one renewal, and the reasons a lease is interrupted.
LEASE_HELD = "held"
LEASE_LOST = "lost"
CANCEL_REQUESTED = "cancel_requested"
# The process is shutting down (SIGTERM / SIGINT): the worker records the job
# as interrupted (owner-guarded) and stops.
SHUTTING_DOWN = "shutting_down"


class JobLease:
    """The heartbeat for one running job, and the stop signal its worker reads."""

    def __init__(
        self,
        job_id: str,
        renew: Callable[[str], str],
        interval: float = JOB_HEARTBEAT_SECONDS,
        worker_start_timeout: float = JOB_WORKER_START_SECONDS,
    ) -> None:
        self.job_id = job_id
        self._renew = renew
        self._interval = interval
        self._worker_start_timeout = worker_start_timeout
        self._stop = threading.Event()
        self._attached = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._started_at = 0.0
        # Called once if no worker attaches before the start deadline (set by the
        # API to cancel the queued future, which frees its admission slot).
        self.on_abandon: Callable[[], object] | None = None
        self._thread = threading.Thread(
            target=self._beat, name=f"job-heartbeat-{job_id}", daemon=True
        )

    @property
    def reason(self) -> str | None:
        """``None`` while the lease is held; else :data:`LEASE_LOST` / :data:`CANCEL_REQUESTED`."""
        return self._reason

    def interrupt(self, reason: str) -> None:
        """Tell the worker to stop. The first reason wins; the heartbeat ends."""
        with self._lock:
            if self._reason is None:
                self._reason = reason
        self._stop.set()

    def start(self) -> None:
        """Register the lease and start its heartbeat.

        Registered while the process is shutting down (a start that claimed
        after the shutdown sweep), the lease is interrupted at once with
        :data:`SHUTTING_DOWN`. The latch is read under the same lock
        :func:`begin_shutdown` sets it with, so a lease is either seen by the
        sweep or interrupted here — never neither.
        """
        with _active_lock:
            _active[self.job_id] = self
            latched = _shutting_down.is_set()
        if latched:
            self.interrupt(SHUTTING_DOWN)
        self._started_at = time.monotonic()
        self._thread.start()

    def attach(self) -> None:
        """The worker has started running this job; the start deadline no longer applies."""
        with self._lock:
            self._attached.set()

    def stop(self) -> None:
        """End the heartbeat (the worker's ``finally``). Does not set a reason."""
        self._stop.set()
        with _active_lock:
            if _active.get(self.job_id) is self:
                del _active[self.job_id]

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            # One locked decision: attach() takes the same lock, so a worker that
            # attached before the deadline is never treated as abandoned.
            with self._lock:
                abandoned = (
                    not self._attached.is_set()
                    and time.monotonic() - self._started_at > self._worker_start_timeout
                )
            if abandoned:
                logger.warning(
                    "[job:%s] no worker started within %ss — letting the lease expire",
                    self.job_id,
                    self._worker_start_timeout,
                )
                self.interrupt(LEASE_LOST)
                # Nobody will call stop() for an abandoned start: unregister here
                # so abandoned leases do not accumulate in ``_active``.
                self.stop()
                # Drop the still-queued work too, so its admission slot is freed
                # now rather than when a worker finally picks it up.
                if self.on_abandon is not None:
                    try:
                        self.on_abandon()
                    except Exception:  # noqa: BLE001 — best effort; lease expiry still ends the row
                        logger.warning(
                            "[job:%s] dropping abandoned queued work failed",
                            self.job_id,
                            exc_info=True,
                        )
                return
            try:
                state = self._renew(self.job_id)
            except Exception:  # noqa: BLE001 — a blip must not end the job; expiry is the backstop
                logger.warning("[job:%s] heartbeat renewal failed", self.job_id, exc_info=True)
                continue
            if state != LEASE_HELD:
                logger.warning("[job:%s] heartbeat stopped: %s", self.job_id, state)
                self.interrupt(state)
                return


_active: dict[str, JobLease] = {}
_active_lock = threading.Lock()
# Shutdown latch: set by the shutdown-signal hook and lifespan shutdown *before*
# they interrupt the running leases. A start that claims after that sweep is
# refused (``main``) and any lease it registers is interrupted (:meth:`JobLease.start`).
_shutting_down = threading.Event()


def begin_shutdown() -> None:
    """Latch the process as shutting down; set before interrupting the leases."""
    with _active_lock:
        _shutting_down.set()


def is_shutting_down() -> bool:
    return _shutting_down.is_set()


def reset_shutdown() -> None:
    """Clear the latch at lifespan startup (a fresh serve in the same process)."""
    _shutting_down.clear()


class PeriodicReaper:
    """Daemon thread that calls ``sweep`` every ``interval`` seconds until stopped.

    Best effort: an exception is logged and the next sweep still runs, so a
    database blip never ends reaping for the life of the process.
    """

    def __init__(
        self,
        sweep: Callable[[], int],
        interval: float = JOB_REAP_INTERVAL_SECONDS,
    ) -> None:
        self._sweep = sweep
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="job-reaper", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = JOB_REAPER_STOP_TIMEOUT_SECONDS) -> None:
        """Stop sweeping and wait (bounded) for an in-flight sweep to finish."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                reaped = self._sweep()
            except Exception:  # noqa: BLE001 — best effort; the next sweep retries
                logger.warning("periodic job reaper sweep failed", exc_info=True)
                continue
            if reaped:
                logger.warning("periodic reaper ended %d orphaned discovery job(s)", reaped)


def interrupt_all(reason: str) -> list[str]:
    """Interrupt every lease this process holds (graceful shutdown); return the job ids."""
    with _active_lock:
        leases = list(_active.values())
    for lease in leases:
        lease.interrupt(reason)
    return [lease.job_id for lease in leases]
