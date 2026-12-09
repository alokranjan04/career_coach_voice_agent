"""Free calls, day passes, Razorpay signature checks, and returning-caller memory."""
import asyncio
import hashlib
import hmac
import json

from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import config, payments, store
from conftest import verified_cookie
from fake_gemini import FakeGemini, run_phone_leg
from test_call_flow import PHONE, form


def run(coro):
    return asyncio.run(coro)


async def _client(cookies=None):
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    return c


def _sig(secret: str, msg: bytes) -> str:
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def _use_free_calls(world, monkeypatch, n: int, min_secs: int = 0):
    """Place and connect n short calls, then try one more: returns (status, body) of that one.
    min_secs is MIN_COUNTED_CALL_SECS: 0 makes even these short calls count."""
    monkeypatch.setattr(config, "MIN_COUNTED_CALL_SECS", min_secs)

    async def go():
        async with FakeGemini(drop=True) as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                for i in range(n):
                    monkeypatch.setattr(store, "check_and_record_call", lambda phone: None)  # no cooldown here
                    r = await c.post("/api/call", data=form())
                    assert r.status == 200, await r.text()
                    await run_phone_leg(c, world.placed[-1][1], call_uuid=f"u{i}", seconds=1.5)
                r = await c.post("/api/call", data=form())
                return r.status, await r.json()
            finally:
                await c.close()
    return run(go())


def test_new_user_gets_two_free_calls_then_payment_required(world, monkeypatch):
    status, body = _use_free_calls(world, monkeypatch, config.FREE_CALLS)
    assert config.FREE_CALLS == 2
    assert status == 402 and body["payment_required"] and "Invite a friend" in body["error"]
    assert store.free_calls_used(PHONE) == 2 and store.free_calls_left(PHONE) == 0


def test_a_call_dropped_in_the_first_minute_gives_the_free_call_back(world, monkeypatch):
    # Picked up (say, while still on the code call) and hung up within seconds, nothing saved:
    # the free call comes back, so the next request places a call instead of asking for payment.
    status, body = _use_free_calls(world, monkeypatch, 1, min_secs=60)
    assert status == 200, body


def test_refund_gives_back_a_free_call_or_a_day_pass_call(world):
    store.consume_call(PHONE, "free")
    assert store.refund_call(PHONE, "free") and store.free_calls_left(PHONE) == 2
    assert not store.refund_call(PHONE, "free")  # never below zero
    store.save_profile({"phone": PHONE, "passes": [{"expires_at": 4e9, "calls_used": 1}]})
    assert store.refund_call(PHONE, "pass")
    assert store.load_profile(PHONE)["passes"][0]["calls_used"] == 0
    assert not store.refund_call(PHONE, "pass")


def test_users_from_the_three_free_calls_offer_keep_them(world, monkeypatch):
    # A usage record without "plan" was written when everyone got three free calls.
    store.put_json(f"usage/{store.phone_hash(PHONE)}.json", {"free_calls_used": 1})
    assert store.free_calls_left(PHONE) == 2
    status, _ = _use_free_calls(world, monkeypatch, 2)
    assert status == 402 and store.free_calls_used(PHONE) == 3


def test_unanswered_call_does_not_use_a_free_call(world):
    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            await c.post("/api/call", data=form())
        finally:
            await c.close()
    run(go())
    assert store.free_calls_used(PHONE) == 0  # counted only when the call connects


def test_day_pass_via_checkout(world, monkeypatch):
    store._write(f"usage/{store.phone_hash(PHONE)}.json", {"free_calls_used": 3})
    monkeypatch.setattr(payments, "create_order", lambda phone: {"id": "order_1", "amount": 49900})
    monkeypatch.setattr(payments, "fetch_payment", lambda pid: {"status": "captured", "order_id": "order_1",
                                                                "amount": 49900, "method": "upi"})

    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            order = await (await c.post("/api/pay/order")).json()
            bad = await c.post("/api/pay/verify", json={"razorpay_order_id": "order_1",
                                                        "razorpay_payment_id": "pay_1", "razorpay_signature": "x"})
            good = await c.post("/api/pay/verify", json={
                "razorpay_order_id": "order_1", "razorpay_payment_id": "pay_1",
                "razorpay_signature": _sig(config.RAZORPAY_KEY_SECRET, b"order_1|pay_1")})
            session = await (await c.get("/api/session")).json()
            call = await c.post("/api/call", data=form())
            return order, bad.status, good.status, session, call.status
        finally:
            await c.close()
    order, bad, good, session, call = run(go())
    assert order["order_id"] == "order_1" and order["amount"] == 49900
    assert bad == 400 and good == 200
    assert session["pass_calls_left"] == config.DAY_PASS_CALLS
    assert call == 200
    assert json.loads(world.db["payments/pay_1.json"])["phone_last4"] == PHONE[-4:]


def test_webhook_grants_pass_once(world):
    store.save_order("order_2", PHONE, 49900)
    body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": "pay_2", "order_id": "order_2", "amount": 49900, "method": "upi"}}}}).encode()

    async def go():
        c = await _client()
        try:
            bad = await c.post("/api/razorpay/webhook", data=body, headers={"X-Razorpay-Signature": "nope"})
            sig = _sig(config.RAZORPAY_WEBHOOK_SECRET, body)
            for _ in range(2):  # Razorpay retries: must not grant twice
                ok = await c.post("/api/razorpay/webhook", data=body, headers={"X-Razorpay-Signature": sig})
            return bad.status, ok.status
        finally:
            await c.close()
    assert run(go()) == (400, 200)
    assert len(store.load_profile(PHONE)["passes"]) == 1


def test_returning_caller_needs_only_number(world, monkeypatch):
    monkeypatch.setattr(config, "FREE_CALLS", 3)  # this test is about memory, not plans
    fake = FakeGemini()

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                assert (await c.post("/api/call", data=form())).status == 200
                await run_phone_leg(c, world.placed[-1][1], seconds=2)
                import aiohttp
                f = aiohttp.FormData()
                for k, v in {"phone": "9876543210", "consent": "yes"}.items():
                    f.add_field(k, v)
                f.add_field("resume", b"", filename="")  # what a browser sends with no file chosen
                r = await c.post("/api/call", data=f)
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1], call_uuid="u2", seconds=2)
            finally:
                await c.close()
    run(go())
    second = fake.prompts[1]
    assert "Statusneo" in second                       # resume remembered
    assert "CALL 1" in second and "Head of AI" in second  # previous call remembered


def test_profile_details_instead_of_resume(world, monkeypatch):
    import aiohttp
    fake = FakeGemini()

    def details_form(**fields):
        f = aiohttp.FormData()
        for k, v in {"phone": "9123456789", "name": "Neha", "email": "neha@example.com", "consent": "yes", **fields}.items():
            f.add_field(k, v)
        f.add_field("resume", b"", filename="")  # no file chosen
        return f

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie("919123456789"))
            try:
                empty = await c.post("/api/call", data=details_form())
                r = await c.post("/api/call", data=details_form(
                    current_role="Senior Data Engineer, Infosys", experience="7 years",
                    target_role="Engineering Manager", skills="Spark, Python, mentoring"))
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1], seconds=2)
                return empty.status, (await empty.json())["error"]
            finally:
                await c.close()
    status, error = run(go())
    assert status == 400 and "resume" in error
    prompt = fake.prompts[0]
    assert "PROFILE FROM WEBSITE FORM" in prompt and "Engineering Manager" in prompt and "RESUME:" not in prompt
    profile = store.load_profile("919123456789")
    assert profile["details"]["target_role"] == "Engineering Manager" and profile["resume_doc"] == ""
