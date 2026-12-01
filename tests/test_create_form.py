"""The create-server page (uplift 04): plans as comparable rows, the account's quota in the
summary, and the same request as an API call. The quota display is advisory; these tests also
prove the server still refuses an over-quota request and that the numbers are the caller's own."""

import re

from sqlalchemy import func, select

from app import security
from app.models import Instance, User


def _login(client, db, user):
    user.password_hash = security.hash_password("pw12345678")
    db.commit()
    assert client.post("/login", data={"email": user.email, "password": "pw12345678"}).status_code in (200, 303)


def _server(db, user, plan, image, label, vmid):
    i = Instance(
        user_id=user.id,
        plan_id=plan.id,
        image_id=image.id,
        label=label,
        hostname=f"{label}.warpyard.test",
        status="running",
        vmid=vmid,
    )
    db.add(i)
    db.commit()
    return i


def test_plans_render_as_rows_with_their_numbers(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/new").text
    plans = re.findall(r'<input type="radio" class="wy-option__input" name="plan" value="([^"]+)"[^>]*>', html)
    assert plans == ["wy-1-1", "wy-4-8"]
    big = html[html.index('name="plan" value="wy-4-8"') :]
    big = big[: big.index("</label>")]
    assert 'data-vcpus="4"' in big and 'data-disk="80"' in big
    # the one-line text the summary reads is still there, next to the four cells
    assert "4 vCPU · 8 GB RAM · 80 GB disk · 2 TB transfer" in big
    assert re.findall(r'<span class="wy-plan-list__cell" aria-hidden="true">([^<]+)</span>', big) == [
        "4",
        "8 GB",
        "80 GB",
        "2 TB",
    ]
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids))


def test_summary_shows_the_callers_own_usage(client, db, seeded):
    user = seeded["user"]
    _server(db, user, seeded["plan"], seeded["image"], "mine", 92001)
    other = User(email="someone-else@example.com", max_instances=5, max_vcpus=16, max_disk_gb=500)
    db.add(other)
    db.commit()
    _server(db, other, seeded["big_plan"], seeded["image"], "theirs", 92002)
    _login(client, db, user)
    html = client.get("/new").text
    quota = html[html.index('id="sum-quota"') - 40 :]
    quota = quota[: quota.index('</div>\n<div class="wy-notice')] if '<div class="wy-notice' in quota else quota[:1500]
    assert 'data-servers="1" data-vcpus="1" data-disk="20"' in quota  # one server of mine, none of theirs
    assert "1 of 2" in quota and "1 of 4" in quota and "20 of 80 GB" in quota
    assert "theirs" not in html
    assert 'id="sum-over"' in html and "hidden" in html[html.index('id="sum-over"') : html.index('id="sum-over"') + 40]


def test_api_equivalent_names_the_documented_endpoint(client, db, seeded):
    _login(client, db, seeded["user"])
    html = client.get("/new").text
    api = html[html.index('id="sum-api"') :]
    api = api[: api.index("</pre>")]
    assert "/api/v1/servers" in api and "Authorization: Bearer $WY_KEY" in api
    assert "&#34;plan&#34;:&#34;wy-1-1&#34;" in api or '"plan":"wy-1-1"' in api


def test_over_quota_request_is_still_refused_by_the_server(client, db, seeded):
    user = seeded["user"]  # quota: 2 servers, 4 vCPUs, 80 GB
    _server(db, user, seeded["plan"], seeded["image"], "first", 92003)
    _login(client, db, user)
    before = db.scalar(select(func.count(Instance.id)))
    r = client.post("/new", data={"label": "toobig", "plan": "wy-4-8", "image": "ubuntu-24.04"}, follow_redirects=False)
    assert r.status_code != 303 and "quota would be exceeded" in r.text
    assert db.scalar(select(func.count(Instance.id))) == before
    assert db.scalar(select(Instance.id).where(Instance.label == "toobig")) is None
