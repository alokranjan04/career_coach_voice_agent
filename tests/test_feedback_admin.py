"""Feedback form, admin panel access, and what admins may see."""
import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import config, store
from conftest import verified_cookie

USER, ADMIN, OTHER = "919812345678", "919000000001", "919000000002"


def run(coro):
    return asyncio.run(coro)


async def _call(method: str, path: str, cookies=None, **kw):
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    try:
        r = await getattr(c, method)(path, **kw)
        return r.status, await r.json()
    finally:
        await c.close()


def _profile(phone: str, allow_review: bool) -> None:
    store.save_profile({
        "phone": phone, "name": "Priya Sharma", "email": "priya@example.com", "allow_review": allow_review,
        "resume": "RESUME:\nSenior Data Engineer at Infosys", "resume_doc": "Senior Data Engineer at Infosys",
        "calls": [{"date": "29 Nov 2026", "duration": 420, "ended": "completed", "ended_at": 1,
                   "summary": {"todays_ask": "project ideas", "answer": "1. Vendor agent"},
                   "transcript": "Caller: give me project ideas"}]})


def test_feedback_anonymous_needs_something_and_is_stored(world):
    status, body = run(_call("post", "/api/feedback", json={"comment": "  "}))
    assert status == 400

    status, body = run(_call("post", "/api/feedback", json={
        "rating": 5, "expectation": "above", "issues": ["too_basic", "bogus"],
        "comment": "Great call. Idea: <b>WhatsApp</b> reminders", "contact": "me@example.com"}))
    assert status == 200 and body == {"ok": True}
    [f] = store.list_feedback()
    assert f["rating"] == 5 and f["issues"] == ["too_basic"] and f["phone"] == ""
    assert f["contact"] == "me@example.com" and "<b>" not in f["comment"]
    assert world.mails == []  # 5 stars: no alert
    [row] = [r for t, r in world.rows if t == "Feedback"]
    assert row["Rating"] == 5 and row["Issues"] == "The advice was too basic for me"


def test_low_rating_links_number_and_alerts_admin(world):
    store.put_json("calls/abc123.json", {"sid": "abc123", "phone": USER})
    status, _ = run(_call("post", "/api/feedback", json={
        "rating": 1, "issues": ["no_call"], "call": "abc123", "contact": "ignored"}))
    assert status == 200
    [f] = store.list_feedback()
    assert f["phone"] == USER and f["call"] == "abc123" and f["contact"] == ""
    run(asyncio.sleep(0.2))
    assert world.mails and world.mails[-1][0] == config.ADMIN_EMAIL


def test_admin_only_and_content_needs_consent(world, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_PHONES", {ADMIN})
    _profile(USER, allow_review=False)
    _profile(OTHER, allow_review=True)
    store.put_json(f"otp/{ADMIN}.json", {"sends": [], "verified_at": 5})
    store.save_feedback({"rating": 2, "issues": [], "issue_labels": [], "comment": "meh", "phone": USER}, "1.2.3.4")

    assert run(_call("get", "/api/admin/overview"))[0] == 403
    assert run(_call("get", "/api/admin/overview", verified_cookie(USER)))[0] == 403

    status, data = run(_call("get", "/api/admin/overview", verified_cookie(ADMIN)))
    assert status == 200
    assert data["counts"]["signed_in"] == 3 and data["counts"]["requested_a_call"] == 2
    assert data["counts"]["review_allowed"] == 1 and data["counts"]["avg_rating"] == 2
    assert data["feedback"][0]["name"] == "Priya Sharma"
    assert "Infosys" not in json.dumps(data["users"])  # no content in the list

    status, hidden = run(_call("get", f"/api/admin/user/{USER}", verified_cookie(ADMIN)))
    assert status == 200 and hidden["review_allowed"] is False and hidden["background"] == ""
    assert "transcript" not in hidden["calls_detail"][0] and "summary" not in hidden["calls_detail"][0]
    assert hidden["feedback"][0]["comment"] == "meh"

    status, shown = run(_call("get", f"/api/admin/user/{OTHER}", verified_cookie(ADMIN)))
    assert "Infosys" in shown["background"]
    assert shown["calls_detail"][0]["summary"]["answer"] == "1. Vendor agent"
    assert run(_call("get", "/api/admin/user/919999999999", verified_cookie(ADMIN)))[0] == 404


def test_deleting_my_data_removes_my_feedback(world):
    _profile(USER, allow_review=False)
    store.save_feedback({"rating": 3, "issues": [], "comment": "", "phone": USER}, "1.1.1.1")
    store.save_feedback({"rating": 4, "issues": [], "comment": "", "phone": OTHER}, "1.1.1.1")
    store.delete_user_data(USER)
    assert [f["phone"] for f in store.list_feedback()] == [OTHER]


def test_feedback_rate_limited_per_network(world):
    for _ in range(store.FEEDBACK_PER_IP_HOUR):
        assert run(_call("post", "/api/feedback", json={"rating": 4}))[0] == 200
    assert run(_call("post", "/api/feedback", json={"rating": 4}))[0] == 429


def test_unexpected_api_failure_returns_a_clear_json_error(world, monkeypatch):
    def broken():
        raise RuntimeError("storage unreachable")
    monkeypatch.setattr(store, "spend_today", broken)
    monkeypatch.setattr(config, "SESSIONS_BUCKET", "")
    status, body = run(_call("post", "/api/otp/send", json={"phone": "9812345678"}))
    assert status == 503 and "isn't connected to its storage" in body["error"]
    monkeypatch.setattr(config, "SESSIONS_BUCKET", "bucket")
    status, body = run(_call("post", "/api/otp/send", json={"phone": "9812345678"}))
    assert status == 500 and body["error"].startswith("Something went wrong on our side")
