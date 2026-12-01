"""Worker loop: claim -> dispatch -> succeed/fail-with-backoff. Run as its own
process/service next to the API: `python -m app.jobs.worker`.

Several instances may run side by side (systemd template `warpyard-worker@N`, which
sets WORKER_ID=N). Safety across instances rests on three things in app/jobs/queue.py:
claim() is lock + compare-and-set, a side thread heartbeats `locked_at` while a
handler runs, and requeue_stale() only reclaims jobs whose heartbeat went silent.
"""

import logging
import os
import signal
import socket
import threading
import time

from app import database
from app.config import get_settings
from app.jobs import queue
from app.jobs.handlers import HANDLERS

log = logging.getLogger("warpyard.worker")

_shutdown = False


def _handle_sigterm(signum, frame):
    global _shutdown
    _shutdown = True


def build_worker_id(configured: str = "", hostname: str | None = None) -> tuple[str, bool]:
    """(worker_id, stable). Stable = derived from WORKER_ID, identical across restarts of
    the same instance, so startup recovery can reclaim exactly that instance's jobs."""
    host = hostname or socket.gethostname()
    if configured:
        return f"{host}:{configured}", True
    return f"{host}:{os.getpid()}-{time.time_ns() % 100000}", False


def is_sweep_leader(worker_id_setting: str, override: bool | None) -> bool:
    """The periodic sweeps (schedule backups/restarts, recheck domains, auto-sleep) are
    idempotent but not free; run them from one instance. Auto rule: the unnumbered dev
    worker or instance 1. WORKER_SWEEPS forces either way."""
    if override is not None:
        return override
    return worker_id_setting in ("", "1")


class Heartbeat:
    """Side thread that bumps job.locked_at every `interval` seconds while a handler
    runs, on its own DB session (the handler's session is never touched). Stops
    logging-but-not-raising on DB hiccups: a missed beat costs nothing until
    STALE_LOCK_SECONDS of misses, and the handler's own DB calls will surface a
    real outage."""

    def __init__(self, job_id: int, worker_id: str, interval: float = queue.HEARTBEAT_SECONDS):
        self.job_id = job_id
        self.worker_id = worker_id
        self.interval = interval
        self.beats = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{job_id}", daemon=True)

    def _beat(self) -> None:
        db = database.SessionLocal()
        try:
            if queue.heartbeat(db, self.job_id, self.worker_id):
                self.beats += 1
            else:
                log.warning("job %s is no longer owned by %s — heartbeat ignored", self.job_id, self.worker_id)
        except Exception:  # noqa: BLE001 — a missed beat is not a job failure
            log.exception("heartbeat for job %s failed", self.job_id)
            db.rollback()
        finally:
            db.close()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._beat()

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)


def run_once(worker_id: str, heartbeat_interval: float = queue.HEARTBEAT_SECONDS) -> bool:
    """Process at most one job. Returns True if a job was handled."""
    db = database.SessionLocal()
    try:
        job = queue.claim(db, worker_id)
        if job is None:
            return False
        handler = HANDLERS.get(job.type)
        if handler is None:
            queue.fail(db, job, f"no handler for job type {job.type}")
            return True
        log.info("job %s %s (instance=%s, attempt %s)", job.id, job.type, job.instance_id, job.attempts + 1)
        try:
            with Heartbeat(job.id, worker_id, interval=heartbeat_interval):
                handler(db, job)
            queue.succeed(db, job)
        except Exception as e:  # noqa: BLE001 — any handler error is a retryable job failure
            db.rollback()
            log.exception("job %s failed", job.id)
            queue.fail(db, job, f"{type(e).__name__}: {e}")
        return True
    finally:
        db.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)
    settings = get_settings()
    worker_id, stable = build_worker_id(settings.WORKER_ID)
    sweeps = is_sweep_leader(settings.WORKER_ID, settings.WORKER_SWEEPS)
    poll = settings.WORKER_POLL_SECONDS
    log.info("worker %s started (stable_id=%s, sweeps=%s)", worker_id, stable, sweeps)

    # On startup, reclaim jobs stranded 'running' by OUR previous incarnation (killed
    # mid-job by a redeploy restart). Only possible with a stable id — other instances'
    # jobs may be live, so they are left to the heartbeat-based stale sweep below.
    if stable:
        db = database.SessionLocal()
        try:
            recovered = queue.requeue_stale(db, older_than_seconds=0, locked_by=worker_id)
            if recovered:
                log.warning("recovered %d stranded job(s) from a previous %s", recovered, worker_id)
        finally:
            db.close()
    else:
        log.info("no WORKER_ID: stranded jobs (if any) are recovered by the stale sweep")

    ticks = 0
    while not _shutdown:
        if not run_once(worker_id):
            time.sleep(poll)
        ticks += 1
        if ticks % 60 == 0:
            db = database.SessionLocal()
            try:
                # safety net for jobs whose worker died mid-run: every instance runs it (cheap,
                # and a heartbeating job is never stolen — see queue.requeue_stale)
                if reclaimed := queue.requeue_stale(db):
                    log.warning("requeued %d stale job(s) with no heartbeat", reclaimed)
                if sweeps:
                    _run_sweeps(db, ticks)
            finally:
                db.close()
    log.info("worker %s stopped", worker_id)


def _run_sweeps(db, ticks: int) -> None:
    from app import maintenance, service

    # maintenance windows open and close on this tick; while one is active the scheduled
    # work below waits (the host may be down, and nothing should be queued against it)
    maintenance.reset()
    maintenance.tick(db)
    if maintenance.active_window(db) is not None:
        return
    # flip pending custom domains active once their DNS points at the edge
    if flipped := service.recheck_pending_domains(db):
        log.info("activated %d custom domain(s)", flipped)
    # nightly PBS backups for servers with the add-on enabled
    if queued := service.schedule_due_backups(db):
        log.info("scheduled %d nightly backup(s)", queued)
    # opted-in nightly game-server restarts (held while players are online)
    if restarted := service.schedule_due_restarts(db):
        log.info("scheduled %d nightly restart(s)", restarted)
    # stats add-on: drop self-reported samples past their retention, about hourly
    if ticks % 1800 == 0:
        from app import guest

        guest.prune(db)
    # Minecraft SRV records: reconcile when the DB says one is missing or left over, and
    # fully about hourly (catches a record changed by hand). Off without a Cloudflare token.
    from app import cfdns

    if cfdns.enabled() and (ticks % 1800 == 0 or service.srv_work_pending(db)):
        try:
            tally = service.sync_srv_records(db)
            if tally["created"] or tally["deleted"]:
                log.info("SRV records: %s", tally)
        except cfdns.DnsError as e:
            db.rollback()
            log.warning("SRV sync skipped: %s", e)
    # auto-sleep sweep ~hourly (one rrd read per opted-in server — a multi-day
    # idle window doesn't need re-judging every couple of minutes)
    if ticks % 1800 == 0:
        from app import autosleep

        if slept := autosleep.schedule_due_sleeps(db):
            log.info("put %d idle server(s) to sleep", slept)


if __name__ == "__main__":
    main()
