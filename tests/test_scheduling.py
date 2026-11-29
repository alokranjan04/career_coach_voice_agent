"""Booking a call for later: validation, the Cloud Tasks task, placing the call
when it fires (exactly once), cancelling, and the emails when it can't go ahead."""
import asyncio
import json
import time
from datetime import datetime, timedelta

import pytest
from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import config, scheduling, store
from conftest import verified_cookie
from test_call_flow import PHONE, form


def run(coro):
    return asyncio.run(coro)


def ist_epoch(days: int, hour: int, minute: int = 0) -> float:
    now = datetime.now(scheduling.IST)
    day = (now + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return day.timestamp()


@pytest.fixture
def tasks(monkeypatch):
    """Cloud Tasks stand-in: records tasks created and deleted."""
    t = {"created": [], "deleted": []}
    monkeypatch.setattr(config, "TASKS_QUEUE", "scheduled-calls")
    monkeypatch.setattr(config, "PUBLIC_URL", "https://svc.run.app")
    monkeypatch.setattr(scheduling, "_enqueue", lambda booking_id, at: t["created"].append((booking_id, at))
                        or f"projects/p/locations/l/queues/q/tasks/{booking_id}")
    monkeypatch.setattr(scheduling, "_delete_task", lambda name: t["deleted"].append(name))
    return t


async def _post(path, cookies=None, **kw):
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    try:
        r = await c.post(path, **kw)
        return r.status, await r.json() if r.content_type == "application/json" else {}
    finally:
        await c.close()


def _book(at, **fields):
    return run(_post("/api/call", verified_cookie(PHONE), data=form(schedule_at=str(at), **fields)))


def _fire(booking_id, monkeypatch, allowed=True):
    monkeypatch.setattr(appmod, "_scheduler_ok", lambda request: allowed)
    return run(_post(f"/internal/scheduled/{booking_id}"))


def test_booking_a_call_for_later(world, tasks):
    at = ist_epoch(1, 10)
    status, body = _book(at, mode="interview", job_description="x" * 200)
    assert status == 200 and body["scheduled"]["at"] == at and "10:00 am" in body["scheduled"]["label"]
    assert world.placed == []                                    # nothing rings now
    [(booking_id, task_at)] = tasks["created"]
    assert task_at == at
    rec = store.get_json(f"schedules/{booking_id}.json")
    assert rec["mode"] == "interview" and rec["phone"] == PHONE and len(rec["job_description"]) == 200
    assert store.load_profile(PHONE)["scheduled"]["id"] == booking_id
    run(asyncio.sleep(0.2))
    to, subject, mail = world.mails[-1]
    assert to == "alok@example.com" and subject.startswith("Ava will call you on") and "interview practice" in mail

    async def session():
        c = TestClient(TestServer(appmod.make_app()), cookies=verified_cookie(PHONE))
        await c.start_server()
        try:
            return await (await c.get("/api/session")).json()
        finally:
            await c.close()
    assert run(session())["scheduled"]["id"] == booking_id


@pytest.mark.parametrize("at, message", [
    (lambda: time.time() + 120, "at least 10 minutes"),
    (lambda: ist_epoch(1, 23), "between 8 am and 10 pm"),
    (lambda: ist_epoch(1, 6), "between 8 am and 10 pm"),
    (lambda: time.time() + 9 * 86400, "within the next 7 days"),
])
def test_booking_time_rules(world, tasks, at, message):
    status, body = _book(at())
    assert status == 400 and message in body["error"] and tasks["created"] == []


def test_booking_is_off_without_a_queue(world, tasks, monkeypatch):
    monkeypatch.setattr(config, "TASKS_QUEUE", "")
    status, body = _book(ist_epoch(1, 10))
    assert status == 503 and tasks["created"] == []


def test_booked_call_is_placed_once_when_it_fires(world, tasks, monkeypatch):
    _book(ist_epoch(1, 10))
    [(booking_id, _)] = tasks["created"]
    assert _fire(booking_id, monkeypatch, allowed=False)[0] == 403
    monkeypatch.setattr(scheduling.time, "time", lambda: ist_epoch(1, 10, 1))  # a minute after the time
    status, body = _fire(booking_id, monkeypatch)
    assert status == 200 and body["placed"] and len(world.placed) == 1 and world.placed[0][0] == PHONE
    rec = json.loads(world.db[f"calls/{body['sid']}.json"])
    assert rec["mode"] == "coaching" and "Statusneo" in rec["resume"]
    assert f"schedules/{booking_id}.json" not in world.db and "scheduled" not in store.load_profile(PHONE)
    # Cloud Tasks may deliver twice: the second delivery does nothing.
    status, body = _fire(booking_id, monkeypatch)
    assert status == 200 and not body["placed"] and len(world.placed) == 1


def test_cancelled_booking_never_rings(world, tasks, monkeypatch):
    _book(ist_epoch(1, 10))
    [(booking_id, _)] = tasks["created"]
    status, body = run(_post("/api/schedule/cancel", verified_cookie(PHONE)))
    assert status == 200 and body["cancelled"] and tasks["deleted"]
    assert _fire(booking_id, monkeypatch)[1]["placed"] is False and world.placed == []


def test_a_new_booking_replaces_the_old_one(world, tasks, monkeypatch):
    _book(ist_epoch(1, 10))
    _book(ist_epoch(2, 18))
    (first, _), (second, _) = tasks["created"]
    assert tasks["deleted"] == [f"projects/p/locations/l/queues/q/tasks/{first}"]
    assert store.load_profile(PHONE)["scheduled"]["id"] == second
    assert _fire(first, monkeypatch)[1]["placed"] is False


def test_booked_call_that_cant_go_ahead_is_explained_by_email(world, tasks, monkeypatch):
    _book(ist_epoch(1, 10))
    [(booking_id, _)] = tasks["created"]
    monkeypatch.setattr(store, "entitlement", lambda phone, profile: "payment_required")
    monkeypatch.setattr(scheduling.time, "time", lambda: ist_epoch(1, 10))
    status, body = _fire(booking_id, monkeypatch)
    assert status == 200 and not body["placed"] and world.placed == []
    to, subject, mail = world.mails[-1]
    assert subject == "Your call with Ava didn't go ahead" and "free calls" in mail


def test_late_delivery_does_not_surprise_the_user(world, tasks, monkeypatch):
    _book(ist_epoch(1, 10))
    [(booking_id, _)] = tasks["created"]
    monkeypatch.setattr(scheduling.time, "time", lambda: ist_epoch(1, 11))  # an hour late
    status, body = _fire(booking_id, monkeypatch)
    assert body == {"placed": False, "reason": "too late"} and world.placed == []
    assert "30 minutes past" in world.mails[-1][2]


def test_payment_required_is_checked_when_booking(world, tasks, monkeypatch):
    monkeypatch.setattr(store, "entitlement", lambda phone, profile: "payment_required")
    status, body = _book(ist_epoch(1, 10))
    assert status == 402 and body["payment_required"] and tasks["created"] == []


def test_deleting_my_data_removes_bookings(world, tasks):
    _book(ist_epoch(1, 10))
    store.delete_user_data(PHONE)
    assert not [k for k in world.db if k.startswith("schedules/")]
