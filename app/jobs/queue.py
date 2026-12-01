"""Postgres-backed job queue.

Why not Redis/celery: enqueue + instance state transition must be one transaction,
and the reconciler needs to reason about jobs and instances in the same snapshot.
Workers claim with FOR UPDATE SKIP LOCKED on Postgres plus a compare-and-set UPDATE
that works on every dialect, so N workers never run the same job (SQLite tests are
single-threaded, but the CAS still guards them).

Liveness: a running job's `locked_at` is a heartbeat. The worker bumps it every
HEARTBEAT_SECONDS while the handler runs (app/jobs/worker.py); requeue_stale() only
reclaims jobs whose heartbeat is older than STALE_LOCK_SECONDS (or the per-type grace
in STALE_LOCK_OVERRIDES). A dead worker stops heartbeating; a live one running a
3600s backup does not.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import mailer, states
from app.config import get_settings
from app.models import Event, Instance, Job, utcnow

ACTIVE_JOB_STATUSES = ("queued", "running", "failed")  # failed = retry pending

BACKOFF_BASE_SECONDS = 30
# How often a live worker refreshes `locked_at` on the job it is running.
HEARTBEAT_SECONDS = 60
# A running job whose heartbeat is older than this lost its worker (crash, SIGKILL on
# redeploy, DB outage on the worker side). Handlers are idempotent, so re-queueing and
# re-running is safe. Must be comfortably above HEARTBEAT_SECONDS.
STALE_LOCK_SECONDS = 300
# Per-job-type grace override (seconds without a heartbeat before requeue_stale reclaims
# the job). The worker heartbeats from a side thread, so a blocking handler is normally
# still covered — this table is defense in depth for the types whose re-run would be
# expensive or would collide with a Proxmox/PBS task still running on the hypervisor
# (a second vzdump/restore/clone on the same guest). Values = handler wait timeout +
# STALE_LOCK_SECONDS. Types not listed use STALE_LOCK_SECONDS. Add an entry here for any
# new handler that cannot heartbeat (e.g. one that blocks in a call the side thread
# cannot outlive) rather than raising the global threshold.
STALE_LOCK_OVERRIDES: dict[str, int] = {
    "instance.backup": 3600 + STALE_LOCK_SECONDS,
    "instance.restore_backup": 1800 + STALE_LOCK_SECONDS,
    "image.save": 3600 + STALE_LOCK_SECONDS,
}


class JobConflict(Exception):
    """An active job already exists for this instance (one mutating job at a time)."""


class Protected(JobConflict):
    """The instance has delete protection on and the job would wipe it."""


# Jobs that erase a server's disk. A protected instance never gets one, whoever asks: the
# callers check first and say why (service.refuse_if_protected); this is the backstop for a
# caller that forgets.
PROTECTED_JOB_TYPES = frozenset({"instance.destroy", "instance.rebuild"})


def enqueue(
    db: Session,
    type_: str,
    instance_id: int | None = None,
    payload: dict | None = None,
    run_after: datetime | None = None,
) -> Job:
    """Create a job. Caller commits — so the instance state transition that goes
    with this job lands in the same transaction. Enforces one active mutating job
    per instance."""
    wipes = instance_id is not None and type_ in PROTECTED_JOB_TYPES
    if wipes and db.scalar(select(Instance.protected).where(Instance.id == instance_id)):
        raise Protected(f"instance {instance_id} has delete protection on")
    if instance_id is not None:
        active = db.scalar(
            select(Job.id).where(Job.instance_id == instance_id, Job.status.in_(ACTIVE_JOB_STATUSES)).limit(1)
        )
        if active is not None:
            raise JobConflict(f"instance {instance_id} already has active job {active}")
    job = Job(
        type=type_,
        instance_id=instance_id,
        payload=payload or {},
        run_after=run_after or utcnow(),
        max_attempts=get_settings().JOB_MAX_ATTEMPTS,
    )
    db.add(job)
    db.flush()
    return job


CLAIMABLE_STATUSES = ("queued", "failed")


def _pick(db: Session) -> Job | None:
    """Phase 1 of claim: the oldest runnable job. On Postgres the row is locked
    (FOR UPDATE SKIP LOCKED) so concurrent pickers get different rows."""
    stmt = select(Job).where(Job.status.in_(CLAIMABLE_STATUSES), Job.run_after <= utcnow()).order_by(Job.id).limit(1)
    if db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    return db.scalar(stmt)


def _take(db: Session, job: Job, worker_id: str) -> bool:
    """Phase 2 of claim: compare-and-set the row to running. The WHERE re-checks the
    status, so on a dialect without row locks two workers that picked the same row
    can't both win — exactly one UPDATE matches. Commits on success."""
    now = utcnow()
    res = db.execute(
        update(Job)
        .where(Job.id == job.id, Job.status.in_(CLAIMABLE_STATUSES))
        .values(status="running", locked_by=worker_id, locked_at=now)
    )
    if res.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    db.refresh(job)
    return True


def claim(db: Session, worker_id: str) -> Job | None:
    """Claim the oldest runnable job. Commits the claim immediately so other
    workers skip it even if the handler runs long. Returns None when nothing is
    runnable or another worker won the race for the candidate row."""
    job = _pick(db)
    if job is None:
        return None
    if not _take(db, job, worker_id):
        return None
    return job


def heartbeat(db: Session, job_id: int, worker_id: str) -> bool:
    """Refresh `locked_at` on a job this worker is running so requeue_stale() knows
    it is alive. Plain UPDATE guarded by owner + status: a job already reclaimed by
    another worker is never touched. Returns False when the job is no longer ours."""
    res = db.execute(
        update(Job)
        .where(Job.id == job_id, Job.status == "running", Job.locked_by == worker_id)
        .values(locked_at=utcnow())
    )
    db.commit()
    return res.rowcount == 1


def requeue_stale(db: Session, older_than_seconds: int = STALE_LOCK_SECONDS, locked_by: str | None = None) -> int:
    """Reclaim jobs stuck in 'running' whose worker died (crash or restart). Their
    lock is cleared and they go back to 'queued'. Handlers are idempotent, so the
    re-run resumes where the dead worker left off. Returns how many were recovered.

    `older_than_seconds` is the base grace since the last heartbeat; a larger per-type
    grace from STALE_LOCK_OVERRIDES wins. With `locked_by` set, only that worker's jobs
    are considered and the overrides are skipped — the caller (a worker instance
    restarting under a stable id) knows its previous incarnation is dead."""
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=older_than_seconds)
    stmt = select(Job).where(Job.status == "running", Job.locked_at < cutoff)
    if locked_by is not None:
        stmt = stmt.where(Job.locked_by == locked_by)
    candidates = db.scalars(stmt).all()
    stale = []
    for job in candidates:
        grace = 0 if locked_by is not None else STALE_LOCK_OVERRIDES.get(job.type, 0)
        if grace > older_than_seconds:
            locked_at = job.locked_at if job.locked_at.tzinfo else job.locked_at.replace(tzinfo=UTC)
            if locked_at >= now - timedelta(seconds=grace):
                continue  # long-running type, still inside its grace window
        stale.append(job)
    for job in stale:
        job.status = "queued"
        job.locked_by = None
        job.locked_at = None
    if stale:
        db.commit()
    return len(stale)


def succeed(db: Session, job: Job) -> None:
    job.status = "succeeded"
    job.error = None
    db.commit()


def fail(db: Session, job: Job, error: str) -> None:
    """Retry with exponential backoff; after max_attempts the job is dead and the
    instance goes to `error` (docs/VERBS.md: no limbo states)."""
    job.attempts += 1
    job.error = error[:4000]
    alert = None  # (to, label, hostname, instance_id, detail) captured pre-commit
    if job.attempts >= job.max_attempts:
        job.status = "dead"
        if job.instance_id is not None:
            instance = db.get(Instance, job.instance_id)
            if instance is not None and instance.status not in states.TERMINAL_STATES:
                old = instance.status
                instance.status = states.ERROR  # forced, not transition(): error is always reachable
                instance.error = f"job {job.type} dead after {job.attempts} attempts: {error[:500]}"
                db.add(
                    Event(
                        instance_id=instance.id,
                        user_id=instance.user_id,
                        action=job.type,
                        status="failed",
                        detail={"job_id": job.id, "error": error[:500]},
                    )
                )
                # edge-triggered owner alert: only on the transition INTO error, so an
                # already-errored instance whose retry dies again doesn't email twice
                if old != states.ERROR:
                    alert = (instance.user.email, instance.label, instance.hostname or "", instance.id, instance.error)
    else:
        job.status = "failed"
        backoff = timedelta(seconds=BACKOFF_BASE_SECONDS * (2 ** (job.attempts - 1)))
        job.run_after = datetime.now(UTC) + backoff
    db.commit()
    if alert:  # after the commit, so a mail hiccup can never roll back the state change
        to, label, hostname, instance_id, detail = alert
        mailer.send_server_alert(to, label, hostname, "error", detail=detail, server_id=instance_id)
