from tests.test_view_model import _login


def test_handbook_renders_new_sections(client, db, seeded):
    _login(client, db, seeded["user"])
    r = client.get("/docs/platform")
    assert r.status_code == 200
    assert "ssh -J ssh.warpyard.test:2222" in r.text and "Maintenance and status" in r.text
    assert "https://status.warpyard.test" in r.text
    assert client.get("/docs").status_code == 200
