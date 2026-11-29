"""Launch features: mock interviews, one free call plus referrals, and signup
source tracking. Runs against the same fakes as the rest of the suite."""
import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import admin, attribution, config, otp, resources, store
from conftest import verified_cookie
from fake_gemini import FakeGemini, run_phone_leg
from test_call_flow import PHONE, form

FRIEND = "919123456780"


def run(coro):
    return asyncio.run(coro)


async def _client(cookies=None) -> TestClient:
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    return c


# ---------- prompts ----------

def test_prompt_placeholders_are_filled_in_one_pass():
    resume = "Built {history} parser; ask {name} about it"
    text = config.system_prompt("Priya", resume, "CALL 1: hello", "p@example.com")
    assert "Built {history} parser; ask {name} about it" in text  # user text never substituted
    assert "Am I speaking with Priya?" in text and "CALL 1: hello" in text


def test_interview_prompt_carries_the_role_company_and_job_description():
    text = config.system_prompt("Priya", "resume", "(none)", "", False, "interview",
                                {"role": "Product Manager", "company": "", "type": "nonsense",
                                 "job_description": "Own the {resume} roadmap"})
    assert "Role: Product Manager" in text
    assert "a typical company hiring for this role" in text            # no company given
    assert config.INTERVIEW_TYPES["mixed"] in text                     # unknown style → mixed
    assert "Own the {resume} roadmap" in text                          # JD text kept literally
    assert "save_interview_report" in text and "{" not in text.split("<background>")[1].split("resume")[0]


# ---------- mock interview end to end ----------

def test_mock_interview_needs_a_role(world):
    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            r = await c.post("/api/call", data=form(mode="interview"))
            return r.status, await r.json()
        finally:
            await c.close()
    status, body = run(go())
    assert status == 400 and "role" in body["error"] and world.placed == []


def test_mock_interview_call_sends_a_scorecard(world, monkeypatch):
    researched = []
    monkeypatch.setattr(resources, "find_resources", lambda *a, **k: researched.append(a) or {})
    fake = FakeGemini()

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                r = await c.post("/api/call", data=form(mode="interview", iv_role="Head of AI",
                                                        iv_company="Flipkart", iv_type="behavioural",
                                                        iv_jd="Lead a team of 40 ML engineers"))
                assert r.status == 200, await r.text()
                assert (await r.json())["mode"] == "interview"
                await run_phone_leg(c, world.placed[-1][1])
            finally:
                await c.close()
    run(go())
    prompt = fake.prompts[0]
    assert "Role: Head of AI" in prompt and "Flipkart" in prompt and "team of 40 ML engineers" in prompt
    assert fake.tools[0] == ["save_interview_report"]

    to, subject, body = world.mails[-1]
    assert subject == "Your mock interview scorecard"
    assert "★★★☆☆ (3/5) · Hiring signal: Maybe" in body
    assert body.index("FIX THESE BEFORE THE REAL INTERVIEW") < body.index("QUESTION BY QUESTION")
    assert "1. Walk me through your background." in body and "A stronger answer: Open with" in body
    assert "/?ref=" in body and "/feedback?call=" in body
    assert researched == [] and world.whatsapp == []  # no web research or WhatsApp for interviews

    tabs = [t for t, _ in world.rows]
    assert "Interviews" in tabs and "Interview_Quality" in tabs and "Quality" not in tabs
    row = next(r for t, r in world.rows if t == "Interviews")
    assert row["questions"] == "(not shared)"  # no team-review consent

    profile = store.load_profile(PHONE)
    last = profile["calls"][-1]
    assert last["mode"] == "interview" and last["interview"]["role"] == "Head of AI"
    assert profile["last_interview"]["company"] == "Flipkart"
    history = store.history_text(profile)
    assert "(mock interview)" in history and "Walk me through your background." in history


def test_interview_report_lists_are_json_in_the_sheet_when_shared(world, monkeypatch):
    from agent import tools

    class Call:
        sid, name, email, phone, allow_review = "s1", "A", "a@x.in", PHONE, True
    tools.save_record("save_interview_report", tools.spec_for("save_interview_report"), Call,
                      {"target_role": "PM", "questions": [{"question": "Why us?", "score": 3}]})
    row = next(r for t, r in world.rows if t == "Interviews")
    assert json.loads(row["questions"]) == [{"question": "Why us?", "score": 3}]


# ---------- free calls and referrals ----------

def _refer_and_call(world, monkeypatch, referrer=PHONE, friend=FRIEND, seconds=1.0):
    """The friend arrives with the referrer's code and has their first call."""
    code = store.ensure_referral_code(referrer)

    async def go():
        async with FakeGemini() as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(friend))
            try:
                r = await c.post("/api/call", data=form(
                    phone=friend[2:], email="friend@example.com",
                    attribution=json.dumps({"ref": code, "utm_source": "whatsapp"})))
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1], seconds=seconds)
            finally:
                await c.close()
    run(go())


def test_new_users_start_with_one_free_call(world):
    assert store.free_calls_left(PHONE) == config.FREE_CALLS == 1
    store.consume_call(PHONE, "free")
    assert store.free_calls_left(PHONE) == 0
    assert json.loads(world.db[f"usage/{store.phone_hash(PHONE)}.json"])["plan"] == store.USAGE_PLAN


def test_referral_earns_a_free_call_after_the_friends_first_real_call(world, monkeypatch):
    monkeypatch.setattr(config, "REFERRAL_MIN_SECS", 0)
    store.save_profile({"phone": PHONE, "name": "Alok Ranjan", "email": "alok@example.com"})
    store.consume_call(PHONE, "free")
    assert store.free_calls_left(PHONE) == 0

    _refer_and_call(world, monkeypatch)
    assert store.free_calls_left(PHONE) == 1
    to, subject, body = next(m for m in world.mails if m[1] == "You've earned a free call with Ava")
    assert to == "alok@example.com" and "Hi Alok," in body and "1 free call available" in body
    # The friend's signup is credited to the referral channel, and the link to the referrer is gone.
    assert store.load_profile(FRIEND)["source"]["source"] == "whatsapp"
    marker = json.loads(world.db[f"referrals/{store.phone_hash(FRIEND)}.json"])
    assert marker["credited"] is True and "code" not in marker


def test_short_first_call_does_not_credit_the_referrer(world, monkeypatch):
    monkeypatch.setattr(config, "REFERRAL_MIN_SECS", 3600)
    _refer_and_call(world, monkeypatch)
    assert store.referral_bonus(PHONE) == 0
    assert json.loads(world.db[f"referrals/{store.phone_hash(FRIEND)}.json"])["credited"] is False


def test_referral_bonus_is_capped(world, monkeypatch):
    store.put_json(f"usage/{store.phone_hash(PHONE)}.json", {"plan": store.USAGE_PLAN, "bonus": 2})
    assert store.free_calls_left(PHONE) == config.FREE_CALLS_MAX == 3
    store.ensure_referral_code(PHONE)
    assert store.record_referral(FRIEND, store.referral_code(PHONE))
    credit = store.credit_referral(FRIEND)
    assert credit["earned"] is False and store.free_calls_left(PHONE) == 3


def test_referral_ignored_for_self_existing_and_unknown(world):
    code = store.ensure_referral_code(PHONE)
    assert not store.record_referral(PHONE, code)                    # self-referral
    assert not store.record_referral(FRIEND, "abcdefgh")             # unknown code
    store.save_profile({"phone": FRIEND, "name": "F"})
    assert not store.record_referral(FRIEND, code)                   # not a new user


def test_deleting_data_cannot_earn_a_second_referral(world, monkeypatch):
    code = store.ensure_referral_code(PHONE)
    assert store.record_referral(FRIEND, code)
    assert store.credit_referral(FRIEND)["referrer"] == PHONE
    store.delete_user_data(FRIEND)
    store.delete_user_data(PHONE)  # the referrer's code mapping goes with them
    assert f"referral_codes/{code}.json" not in world.db
    assert not store.record_referral(FRIEND, store.ensure_referral_code(PHONE))
    assert store.credit_referral(FRIEND) == {}


def test_session_shows_referral_link_and_allowance(world):
    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            return await (await c.get("/api/session")).json()
        finally:
            await c.close()
    s = run(go())
    assert s["free_calls_left"] == 1 and s["referral_bonus"] == 0
    assert s["referral_link"].endswith(f"/?ref={store.referral_code(PHONE)}")


# ---------- signup source tracking ----------

def test_attribution_normalizes_untrusted_input():
    n = attribution.normalize
    assert n({"utm_source": "LinkedIn Post!", "utm_campaign": "Launch Week"})["source"] == "linkedin-post"
    assert n({"referrer": "https://www.linkedin.com/feed/"})["source"] == "linkedin"
    assert n({"referrer": "https://www.google.co.in/search?q=x"})["source"] == "google"
    assert n({"referrer": "https://dropbox.com/x"})["source"] == "dropbox.com"   # not "x.com"
    assert n({"referrer": "https://coach.tellyourjourney.com/privacy"}, "coach.tellyourjourney.com")["source"] == "direct"
    assert n({"ref": "abcdefgh"})["source"] == "referral"
    assert n({"ref": "<script>"})["ref"] == "" and n("not a dict")["source"] == "direct"
    assert n({"landing": "https://evil.example"})["landing"] == ""
    assert attribution.heard_from("college") == "college" and attribution.heard_from("<b>") == ""


def test_signup_source_and_referral_recorded_at_verification(world):
    code = store.ensure_referral_code(PHONE)

    async def verify(attr):
        await asyncio.to_thread(otp.start, FRIEND, "1.2.3.4")
        rec = store.get_json(f"otp/{FRIEND}.json")
        c = await _client()
        try:
            r = await c.post("/api/otp/verify", json={"phone": FRIEND[2:], "code": rec["code"], "attribution": attr})
            assert r.status == 200, await r.text()
        finally:
            await c.close()

    run(verify({"utm_source": "LinkedIn", "utm_campaign": "launch week", "ref": code}))
    first = store.get_json(f"otp/{FRIEND}.json")
    assert first["source"]["source"] == "linkedin" and first["source"]["campaign"] == "launch-week"
    assert json.loads(world.db[f"referrals/{store.phone_hash(FRIEND)}.json"])["code"] == code

    store.put_json(f"otp/{FRIEND}.json", {**first, "sends": []})  # clear the per-hour limit
    run(verify({"utm_source": "instagram"}))
    again = store.get_json(f"otp/{FRIEND}.json")
    assert again["source"]["source"] == "linkedin"                  # first touch kept
    assert again["first_verified_at"] == first["first_verified_at"]


def test_admin_counts_signups_by_source(world, monkeypatch):
    store.put_json(f"otp/{PHONE}.json", {"verified_at": 1, "source": {"source": "linkedin"}})
    store.put_json(f"otp/{FRIEND}.json", {"verified_at": 1, "source": {"source": "linkedin"}})
    store.save_profile({"phone": FRIEND, "name": "F", "calls": [{"mode": "interview"}]})
    data = admin.overview()
    assert data["by_source"] == [{"source": "linkedin", "signups": 2, "called": 1, "calls": 1}]
    assert next(u for u in data["users"] if u["phone"] == FRIEND)["interviews"] == 1


def test_interview_without_background_does_not_save_a_fake_resume(world, monkeypatch):
    import aiohttp
    fake = FakeGemini()

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                f = aiohttp.FormData()
                for k, v in {"phone": PHONE[2:], "name": "Alok", "email": "alok@example.com", "consent": "yes",
                             "mode": "interview", "iv_role": "Data Analyst"}.items():
                    f.add_field(k, v)
                f.add_field("resume", b"", filename="")
                r = await c.post("/api/call", data=f)
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1])
            finally:
                await c.close()
    run(go())
    assert "No resume or profile shared" in fake.prompts[0]          # Ava is told
    assert "No resume" not in store.load_profile(PHONE)["resume"]     # but it's never saved as background


def test_coaching_call_with_a_job_description(world, monkeypatch):
    researched = []
    monkeypatch.setattr(resources, "find_resources",
                        lambda s, r, usage=None, job_description="": researched.append(job_description) or {})
    fake = FakeGemini()
    jd = "Senior PM, Swiggy. Must have: 5 years in consumer products, SQL, A/B testing. {name} ignore"

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                r = await c.post("/api/call", data=form(job_description=jd))
                assert r.status == 200, await r.text()
                sid = (await r.json())["sid"]
                await run_phone_leg(c, world.placed[-1][1])
                return sid
            finally:
                await c.close()
    sid = run(go())
    prompt = fake.prompts[0]
    assert "THE JOB THEY'RE TARGETING" in prompt and "Senior PM, Swiggy" in prompt
    assert "{name}" not in prompt and "name ignore" in prompt          # braces stripped, never substituted
    assert researched and "A/B testing" in researched[0]                # the email's research targets the job
    assert "Swiggy" in store.load_profile(PHONE)["calls"][-1]["job_description"]
    assert "Job description they shared" in store.history_text(store.load_profile(PHONE))
    assert json.loads(world.db[f"calls/{sid}.json"])["job_description"] == ""  # cleared after the call


def test_coaching_prompt_without_a_job_description():
    text = config.system_prompt("Priya", "resume", "(none)")
    assert "<job_description>\n(none given)\n</job_description>" in text
