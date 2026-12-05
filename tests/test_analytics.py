"""Website analytics: page views counted per IST day with approximate location,
no IP addresses or visitor IDs stored, bots and the admin's own visits skipped."""
import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import analytics, config, store
from conftest import verified_cookie

CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
ANDROID = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
GEO = {"X-Client-Country": "IN", "X-Client-Region": "INUP", "X-Client-City": "Ghaziabad"}
ADMIN = "917042915552"


def run(coro):
    return asyncio.run(coro)


async def _post_visits(visits, cookies=None):
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    try:
        for body, headers in visits:
            r = await c.post("/api/visit", json=body, headers=headers)
            assert r.status == 204
    finally:
        await c.close()


def _today(world):
    return next(json.loads(v) for k, v in world.db.items() if k.startswith("visits/"))


def test_visits_are_counted_with_city_source_and_device(world):
    run(_post_visits([
        ({"path": "/", "first_today": True, "utm_source": "linkedin"}, {"User-Agent": CHROME, **GEO}),
        ({"path": "/privacy", "first_today": False}, {"User-Agent": CHROME, **GEO}),
        ({"path": "/", "first_today": True, "returning": True, "referrer": "https://www.google.com/"},
         {"User-Agent": ANDROID, "X-Client-Country": "AE", "X-Client-Region": "AEDU", "X-Client-City": "Dubai"}),
        ({"path": "/", "first_today": True}, {"User-Agent": "LinkedInBot/1.0", **GEO}),          # bot
        ({"path": "/admin", "first_today": True}, {"User-Agent": CHROME, **GEO}),                # not a public page
        ({"path": "/", "first_today": True}, {"User-Agent": CHROME}),                            # no location
    ]))
    day = _today(world)
    assert day["views"] == 4 and day["visitors"] == 3 and day["returning"] == 1
    assert day["cities"] == {"Ghaziabad, UP, IN": 1, "Dubai, DU, AE": 1, "Unknown": 1}
    assert day["countries"] == {"IN": 1, "AE": 1, "Unknown": 1}
    assert day["sources"] == {"linkedin": 1, "google": 1, "direct": 1}
    assert day["devices"] == {"Desktop": 2, "Mobile": 1}
    assert day["pages"] == {"/": 3, "/privacy": 1}
    stored = json.dumps(world.db)
    assert "127.0.0.1" not in stored and "Mozilla" not in stored  # no IPs or browser strings kept


def test_the_admins_own_visits_are_not_counted(world, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PHONES", {ADMIN})
    run(_post_visits([({"path": "/", "first_today": True}, {"User-Agent": CHROME, **GEO})], verified_cookie(ADMIN)))
    assert not any(k.startswith("visits/") for k in world.db)


def test_bad_or_huge_beacons_are_ignored_quietly(world):
    async def go():
        c = TestClient(TestServer(appmod.make_app()))
        await c.start_server()
        try:
            assert (await c.post("/api/visit", data="not json", headers={"User-Agent": CHROME})).status == 204
            assert (await c.post("/api/visit", json={"path": "/", "x": "y" * 3000}, headers={"User-Agent": CHROME})).status == 204
        finally:
            await c.close()
    run(go())
    assert not any(k.startswith("visits/") for k in world.db)


def test_location_headers_are_cleaned():
    where = analytics.place({"X-Client-Country": "in", "X-Client-Region": "INDL", "X-Client-City": "New Delhi<script>"})
    assert where == {"country": "IN", "region": "DL", "city": "New Delhiscript"}
    assert analytics.place({}) == {"country": "", "region": "", "city": ""}


def test_report_adds_up_days_and_sorts_breakdowns(world):
    store.put_json(f"visits/{store.today_ist()}.json", {"views": 5, "visitors": 3, "returning": 1,
        "pages": {"/": 5}, "sources": {"linkedin": 2, "direct": 1}, "countries": {"IN": 3},
        "cities": {"Pune, MH, IN": 1, "Ghaziabad, UP, IN": 2}, "devices": {"Mobile": 3}, "hours": {"21": 2, "09": 1}})
    r = analytics.report(7)
    assert len(r["days"]) == 7 and r["days"][-1] == {"date": store.today_ist(), "views": 5, "visitors": 3}
    assert r["visitors"] == 3 and r["views"] == 5
    assert r["cities"][0] == {"key": "Ghaziabad, UP, IN", "count": 2}
    assert [h["key"] for h in r["hours"]] == ["09", "21"]  # hours in clock order


def test_analytics_api_is_for_admins_only(world, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PHONES", {ADMIN})

    async def go():
        out = []
        for phone in ("919999441386", ADMIN):
            c = TestClient(TestServer(appmod.make_app()), cookies=verified_cookie(phone))
            await c.start_server()
            try:
                r = await c.get("/api/admin/analytics?days=7")
                out.append((r.status, await r.json()))
            finally:
                await c.close()
        return out
    (s1, _), (s2, body) = run(go())
    assert s1 == 403 and s2 == 200 and len(body["days"]) == 7


def test_signup_keeps_the_approximate_city(world, monkeypatch):
    from agent import otp
    seen = {}
    monkeypatch.setattr(otp, "verify", lambda phone, code, source=None: seen.update(source) or True)

    async def go():
        c = TestClient(TestServer(appmod.make_app()))
        await c.start_server()
        try:
            r = await c.post("/api/otp/verify", json={"phone": "+919999441386", "code": "123456"}, headers=GEO)
            assert r.status == 200
        finally:
            await c.close()
    run(go())
    assert seen["city"] == "Ghaziabad" and seen["region"] == "UP" and seen["country"] == "IN"
