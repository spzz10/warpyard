"""Multi-worker safety: heartbeat, stale-lock reclaim, claim races, deploy units."""

import re
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.jobs import queue, worker
from app.models import Instance, Job

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def instance(db, seeded):
    i = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="web1")
    db.add(i)
    db.commit()
    return i


def _age(db, job: Job, seconds: int) -> None:
    """Pretend the last heartbeat was `seconds` ago."""
    job.locked_at = datetime.now(UTC) - timedelta(seconds=seconds)
    db.commit()


# ── heartbeat ─────────────────────────────────────────────────────────────────


def test_heartbeat_bumps_locked_at(db, instance):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    _age(db, job, 240)
    old = db.get(Job, job.id).locked_at
    assert queue.heartbeat(db, job.id, "w1") is True
    db.expire_all()
    assert db.get(Job, job.id).locked_at > old


def test_heartbeat_refuses_foreign_or_finished_job(db, instance):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    assert queue.heartbeat(db, job.id, "w2") is False  # not ours
    queue.succeed(db, job)
    assert queue.heartbeat(db, job.id, "w1") is False  # not running any more


def test_requeue_stale_ignores_heartbeating_job(db, instance):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    _age(db, job, 10_000)  # would be stale...
    queue.heartbeat(db, job.id, "w1")  # ...but the worker is alive
    assert queue.requeue_stale(db) == 0
    db.expire_all()
    assert db.get(Job, job.id).status == "running"


def test_requeue_stale_reclaims_silent_job(db, instance):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    _age(db, job, queue.STALE_LOCK_SECONDS + 5)
    assert queue.requeue_stale(db) == 1
    db.expire_all()
    j = db.get(Job, job.id)
    assert j.status == "queued" and j.locked_by is None and j.locked_at is None


# ── per-type grace (STALE_LOCK_OVERRIDES) ──────────────────────────────────────


def test_long_running_type_gets_longer_grace(db, instance):
    queue.enqueue(db, "instance.backup", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    grace = queue.STALE_LOCK_OVERRIDES["instance.backup"]
    assert grace > queue.STALE_LOCK_SECONDS
    _age(db, job, queue.STALE_LOCK_SECONDS + 60)  # past the global threshold...
    assert queue.requeue_stale(db) == 0  # ...still inside the backup grace
    _age(db, job, grace + 60)
    assert queue.requeue_stale(db) == 1


def test_override_ignored_for_owner_scoped_reclaim(db, instance):
    """A restarting instance knows its previous incarnation is dead: reclaim at once."""
    queue.enqueue(db, "instance.backup", instance_id=instance.id)
    db.commit()
    queue.claim(db, "cp:1")
    assert queue.requeue_stale(db, older_than_seconds=0, locked_by="cp:1") == 1


def test_owner_scoped_reclaim_leaves_other_instances_alone(db, seeded, instance):
    other = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="web2")
    db.add(other)
    db.commit()
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    queue.enqueue(db, "instance.create", instance_id=other.id)
    db.commit()
    mine = queue.claim(db, "cp:1")
    theirs = queue.claim(db, "cp:2")
    assert {mine.id, theirs.id} != {None}
    # instance 1 restarts: only its own job comes back, instance 2's live job is untouched
    assert queue.requeue_stale(db, older_than_seconds=0, locked_by="cp:1") == 1
    db.expire_all()
    assert db.get(Job, mine.id).status == "queued"
    assert db.get(Job, theirs.id).status == "running"


# ── claim: two workers never get the same job ──────────────────────────────────


def test_two_sequential_claims_return_different_jobs(db, seeded, instance):
    other = Instance(user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label="web2")
    db.add(other)
    db.commit()
    a = queue.enqueue(db, "instance.create", instance_id=instance.id)
    b = queue.enqueue(db, "instance.create", instance_id=other.id)
    db.commit()
    c1 = queue.claim(db, "w1")
    c2 = queue.claim(db, "w2")
    assert {c1.id, c2.id} == {a.id, b.id}
    assert queue.claim(db, "w3") is None


def test_claim_race_loser_gets_nothing(db, instance, monkeypatch):
    """Simulate the window between SELECT and UPDATE: both workers picked the same row
    (no row lock, e.g. SQLite). The compare-and-set lets exactly one win."""
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    picked = queue._pick(db)  # w1 picks…
    assert picked is not None
    assert queue._take(db, picked, "w2") is True  # …w2 sneaks in and takes it first
    assert queue._take(db, picked, "w1") is False  # w1's CAS fails: status is no longer claimable
    db.expire_all()
    assert db.get(Job, picked.id).locked_by == "w2"
    # and through the public API the loser simply sees "nothing to do"
    monkeypatch.setattr(queue, "_pick", lambda _db: picked)
    assert queue.claim(db, "w1") is None


# ── worker: stable ids, sweep leader, heartbeat thread ─────────────────────────


def test_worker_id_stable_only_when_configured():
    wid, stable = worker.build_worker_id("2", hostname="cp")
    assert (wid, stable) == ("cp:2", True)
    wid, stable = worker.build_worker_id("", hostname="cp")
    assert wid.startswith("cp:") and stable is False


def test_sweep_leader_rule():
    assert worker.is_sweep_leader("", None) is True
    assert worker.is_sweep_leader("1", None) is True
    assert worker.is_sweep_leader("2", None) is False
    assert worker.is_sweep_leader("2", True) is True
    assert worker.is_sweep_leader("1", False) is False


def test_run_once_heartbeats_while_handler_runs(db, instance, monkeypatch):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job_id = db.scalar(select(Job.id))
    seen = {}

    def slow_handler(session, job):
        # while we "work", the side thread must have bumped locked_at at least twice
        before = session.get(Job, job.id).locked_at
        time.sleep(0.35)
        session.expire_all()
        seen["before"] = before
        seen["during"] = session.get(Job, job.id).locked_at

    monkeypatch.setitem(worker.HANDLERS, "instance.create", slow_handler)
    assert worker.run_once("w1", heartbeat_interval=0.05) is True
    assert seen["during"] > seen["before"]
    db.expire_all()
    assert db.get(Job, job_id).status == "succeeded"


def test_heartbeat_thread_stops_with_handler(db, instance):
    queue.enqueue(db, "instance.create", instance_id=instance.id)
    db.commit()
    job = queue.claim(db, "w1")
    with worker.Heartbeat(job.id, "w1", interval=0.02) as hb:
        time.sleep(0.15)
    beats = hb.beats
    assert beats >= 2
    time.sleep(0.1)
    assert hb.beats == beats  # no beats after exit


# ── deploy artifacts ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "script", ["deploy/warpyard-dbbackup.sh", "deploy/provision-cp.sh", "deploy/redeploy.sh", "deploy/wy-deploy"]
)
def test_deploy_scripts_parse(script):
    subprocess.run(["/bin/bash", "-n", str(REPO / script)], check=True)  # noqa: S603


def test_dbbackup_script_is_executable():
    # systemd ExecStart runs it directly (no interpreter), so the mode bit must be in git
    assert (REPO / "deploy/warpyard-dbbackup.sh").stat().st_mode & 0o111


def test_dbbackup_script_fails_loudly_without_env(tmp_path):
    env = {"WARPYARD_ENV_FILE": str(tmp_path / "missing.env"), "PATH": "/usr/bin:/bin"}
    r = subprocess.run(  # noqa: S603
        ["/bin/bash", str(REPO / "deploy/warpyard-dbbackup.sh")], env=env, capture_output=True, text=True
    )
    assert r.returncode == 1
    assert "ERROR" in r.stderr


def test_unit_files_are_consistent():
    tmpl = (REPO / "deploy/warpyard-worker@.service").read_text()
    assert "Environment=WORKER_ID=%i" in tmpl
    assert "PartOf=warpyard-workers.target" in tmpl
    timer = (REPO / "deploy/warpyard-dbbackup.timer").read_text()
    assert "OnCalendar=*-*-* 03:30:00 UTC" in timer and "Persistent=true" in timer
    svc = (REPO / "deploy/warpyard-dbbackup.service").read_text()
    assert "ExecStart=/opt/warpyard/deploy/warpyard-dbbackup.sh" in svc and "User=warpyard" in svc
    # nothing may still restart the retired single-instance unit
    # (CI itself only sends `deploy <sha>`; the unit handling lives in deploy/wy-deploy)
    ci = REPO / ".gitlab-ci.yml"  # private deploy pipeline; not shipped in the public repo
    if ci.exists():
        assert "deploy $CI_COMMIT_SHA" in ci.read_text()
    for f in ("deploy/wy-deploy", "deploy/redeploy.sh", "deploy/provision-cp.sh"):
        text = (REPO / f).read_text()
        assert re.search(r"warpyard-worker(?=[\s'\"]|$)", text, re.M) is None, f"{f} still names the legacy unit"
        assert "warpyard-worker@" in text


def test_alembic_has_a_single_head():
    """`alembic upgrade head` (the deploy) refuses to run with two heads; a migration that
    hangs off a stale revision must fail here, not in production (2026-11-13)."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini"))).get_heads()
    assert len(heads) == 1, heads
