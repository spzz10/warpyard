def test_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_legacy_instances_router_is_gone(client, seeded):
    """The header-trusting /instances API (identity = X-User-Id) was removed 2026-11-13:
    nothing may answer there, with or without the header."""
    hdr = {"X-User-Id": str(seeded["user"].id)}
    assert client.get("/instances", headers=hdr).status_code == 404
    body = {"label": "web1", "plan": "wy-1-1", "image": "ubuntu-24.04"}
    assert client.post("/instances", json=body, headers=hdr).status_code in (403, 404, 405)
    assert client.post("/instances/1/actions/destroy", headers=hdr).status_code in (403, 404, 405)


def test_service_create_rejects_taken_name_and_frees_after_destroy(db, seeded):
    """Name collision is caught up front (422, not a provision-job crash), and destroying
    a server releases its hostname so the name can be reused."""
    import pytest

    from app import service, states
    from app.models import Instance

    user = seeded["user"]
    first = service.create_server(db, user, "dupname", "wy-1-1", "ubuntu-24.04")
    with pytest.raises(service.ServiceError) as e:
        service.create_server(db, user, "dupname", "wy-1-1", "ubuntu-24.04")
    assert e.value.status == 422 and "taken" in e.value.message
    # destroy releases the name (the handler also nulls hostname; emulate its terminal state)
    i = db.get(Instance, first["id"])
    i.hostname = None
    i.status = states.DESTROYED
    for r in list(i.http_routes):
        db.delete(r)
    db.commit()
    again = service.create_server(db, user, "dupname", "wy-1-1", "ubuntu-24.04")
    assert again["id"] != first["id"]
