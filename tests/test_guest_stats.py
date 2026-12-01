"""Stats add-on: a server's own memory/disk reports, their charts, and the disk-full email."""

from datetime import UTC, datetime, timedelta

import pytest

from app import guest, service
from app.models import Event, GuestSample, Instance
from tests.test_view_model import _login

GB = 1024**3
T0 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _server(db, seeded, label="box", status="running"):
    vmid = 90001 + db.query(Instance).count()
    i = Instance(
        user_id=seeded["user"].id, plan_id=seeded["plan"].id, image_id=seeded["image"].id, label=label, vmid=vmid
    )
    i.status = status
    db.add(i)
    db.commit()
    return i


def _report(host="box", used=10 * GB, avail=30 * GB, **kw):
    r = {
        "v": 1,
        "host": host,
        "mem_total": 4 * GB,
        "mem_avail": 3 * GB,
        "swap_total": 0,
        "swap_free": 0,
        "load1": 0.25,
        "cpus": 2,
        "uptime": 1234,
        "disks": [
            {"mount": "/", "used": used, "avail": avail},
            {"mount": "/boot/efi", "used": 6_000_000, "avail": 100_000_000},
        ],
    }
    r.update(kw)
    return r


def test_token_is_per_server_and_tamper_proof(db, seeded):
    a, b = _server(db, seeded, "a"), _server(db, seeded, "b")
    ta = guest.token_for(a)
    assert ta != guest.token_for(b) and guest.instance_id_from_token(ta) == a.id
    assert guest.instance_id_from_token(ta.replace(f"_{a.id}_", f"_{b.id}_")) is None
    assert guest.instance_id_from_token("wyg_1_nope") is None and guest.instance_id_from_token("") is None


def test_ingest_stores_latest_and_sample(db, seeded):
    i = _server(db, seeded)
    out = guest.ingest(db, guest.token_for(i), _report(), now=T0)
    assert out == {"stored": True, "alert": None}
    st = guest.status(i, now=T0 + timedelta(seconds=30))
    assert st["installed"] and st["live"]
    assert st["memory"] == {"used": GB, "total": 4 * GB, "pct": 25.0}
    # the tiny EFI partition is ignored
    assert st["disks"] == [{"mount": "/", "used": 10 * GB, "total": 40 * GB, "free": 30 * GB, "pct": 25.0}]
    s = db.query(GuestSample).one()
    assert (s.mem_used, s.disk_used, s.disk_total) == (GB, 10 * GB, 40 * GB)
    assert not guest.status(i, now=T0 + timedelta(minutes=10))["live"]


def test_ingest_rejects_wrong_host_bad_token_and_destroyed(db, seeded):
    i = _server(db, seeded)
    tok = guest.token_for(i)
    with pytest.raises(guest.GuestError) as e:
        guest.ingest(db, tok, _report(host="clone-of-box"), now=T0)
    assert e.value.status == 403
    with pytest.raises(guest.GuestError) as e:
        guest.ingest(db, "wyg_999_" + "0" * 40, _report(), now=T0)
    assert e.value.status == 401
    with pytest.raises(guest.GuestError) as e:
        guest.ingest(db, tok, {"host": "box", "mem_total": "lots"}, now=T0)
    assert e.value.status == 422
    i.status = "destroyed"
    db.commit()
    with pytest.raises(guest.GuestError) as e:
        guest.ingest(db, tok, _report(), now=T0)
    assert e.value.status == 401
    assert db.query(GuestSample).count() == 0


def test_reports_faster_than_the_floor_are_dropped(db, seeded):
    i = _server(db, seeded)
    tok = guest.token_for(i)
    assert guest.ingest(db, tok, _report(), now=T0)["stored"]
    assert not guest.ingest(db, tok, _report(), now=T0 + timedelta(seconds=5))["stored"]
    assert guest.ingest(db, tok, _report(), now=T0 + timedelta(seconds=61))["stored"]
    assert db.query(GuestSample).count() == 2


def test_disk_alert_fires_once_and_rearms(db, seeded):
    i = _server(db, seeded)
    tok = guest.token_for(i)
    full = _report(used=37 * GB, avail=3 * GB)  # 92.5%
    a = guest.ingest(db, tok, full, now=T0)["alert"]
    assert a["mount"] == "/" and a["pct"] == 92 and a["to"] == seeded["user"].email and a["server_id"] == i.id
    assert "/ is 92% full" in guest.alert_detail(a) and "3.0 GB free" in guest.alert_detail(a)
    assert db.query(Event).filter_by(action="guest.disk-full").count() == 1
    assert guest.status(i, now=T0)["disk_alert"]
    # still full: no second email; dipping to 88% is not enough to re-arm
    assert guest.ingest(db, tok, full, now=T0 + timedelta(minutes=2))["alert"] is None
    assert guest.ingest(db, tok, _report(used=35 * GB, avail=5 * GB), now=T0 + timedelta(minutes=4))["alert"] is None
    assert i.guest_disk_alerted_at is not None
    # back under 85% re-arms, and the next crossing alerts again
    guest.ingest(db, tok, _report(used=20 * GB, avail=20 * GB), now=T0 + timedelta(minutes=6))
    assert i.guest_disk_alerted_at is None
    assert guest.ingest(db, tok, full, now=T0 + timedelta(minutes=8))["alert"] is not None


def test_series_buckets_and_gaps(db, seeded):
    i = _server(db, seeded)
    tok = guest.token_for(i)
    for m in (0, 1, 2, 3, 30):
        guest.ingest(db, tok, _report(used=(10 + m) * GB, avail=(30 - m) * GB), now=T0 + timedelta(minutes=m))
    out = guest.series(db, i, "hour", now=T0 + timedelta(minutes=31))
    pts = out["points"]
    assert len(pts) == 30 and pts[0]["t"] < pts[-1]["t"]
    filled = [p for p in pts if p["mem"] is not None]
    assert len(filled) == 3 and any(p["mem"] is None for p in pts)  # two 2-minute buckets + the late one
    assert out["now"]["disk"] == 40 * GB and out["now"]["maxdisk"] == 40 * GB and out["agent"]["installed"]
    with pytest.raises(ValueError):
        guest.series(db, i, "decade")


def test_prune_drops_old_samples(db, seeded):
    i = _server(db, seeded)
    tok = guest.token_for(i)
    guest.ingest(db, tok, _report(), now=T0)
    guest.ingest(db, tok, _report(), now=T0 + timedelta(days=9))
    assert guest.prune(db, now=T0 + timedelta(days=9, minutes=1)) == 1
    assert db.query(GuestSample).count() == 1


def test_report_endpoint_and_disk_email(client, db, seeded, monkeypatch):
    from app.routes import api_v1

    sent = []
    monkeypatch.setattr(api_v1.mailer, "send_server_alert", lambda *a, **k: sent.append(a))
    i = _server(db, seeded)
    hdr = {"Authorization": f"Bearer {guest.token_for(i)}"}
    assert client.post("/api/v1/agent/report", json=_report()).status_code == 401
    assert (
        client.post("/api/v1/agent/report", json=_report(), headers={"Authorization": "Bearer wyg_1_bad"}).status_code
        == 401
    )
    assert client.post("/api/v1/agent/report", json=_report(host="other"), headers=hdr).status_code == 403
    assert client.post("/api/v1/agent/report", content=b"x" * 9000, headers=hdr).status_code == 413
    r = client.post("/api/v1/agent/report", json=_report(used=38 * GB, avail=2 * GB), headers=hdr)
    assert r.status_code == 200 and r.json() == {"ok": True, "stored": True}
    assert len(sent) == 1 and sent[0][3] == "disk-full" and "95% full" in sent[0][4]
    assert client.post("/api/v1/agent/report", json=_report(), headers=hdr).json()["stored"] is False


def test_service_stats_and_setup_command(db, seeded):
    i = _server(db, seeded)
    out = service.guest_stats(db, seeded["user"], i.id)
    assert out["agent"] == {"installed": False, "live": False, "seen_at": None}
    assert f"WY_STATS_TOKEN={guest.token_for(i)} bash -s stats" in out["setup_command"]
    with pytest.raises(service.ServiceError):
        service.guest_stats(db, seeded["user"], i.id, "decade")
    other = seeded.get("other")
    if other is not None:
        with pytest.raises(service.ServiceError):
            service.guest_stats(db, other, i.id)


def test_metrics_tab_shows_setup_then_charts(client, db, seeded):
    _login(client, db, seeded["user"])
    i = _server(db, seeded)
    page = client.get(f"/servers/{i.id}").text
    assert "Memory and disk, reported by the server" in page and "bash -s stats" in page
    assert 'data-chart="gmem"' not in page
    guest.ingest(db, guest.token_for(i), _report(used=37 * GB, avail=3 * GB))
    page = client.get(f"/servers/{i.id}").text
    assert 'data-chart="gmem"' in page and 'data-chart="gdisk"' in page and "92% full" in page
    assert "A disk is at 90% or more" in page
    r = client.get(f"/servers/{i.id}/guest.json?timeframe=day")
    assert r.status_code == 200 and r.json()["agent"]["live"] is True


def test_setup_script_ships_the_stats_addon(client):
    sh = client.get("/setup.sh").text
    assert "stats_addon()" in sh and "/api/v1/agent/report" in sh and "stats-remove" in sh
