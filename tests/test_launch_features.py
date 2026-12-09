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
    assert "Company: (read it from the job description, if named)" in text  # no company typed
    no_jd = config.system_prompt("Priya", "r", "(none)", "", False, "interview", {"role": "PM"})
    assert "Company: a typical company hiring for this role" in no_jd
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


def test_interview_practice_sends_notes_with_study_links(world, monkeypatch):
    researched, link_topics = [], []
    monkeypatch.setattr(resources, "find_resources", lambda *a, **k: researched.append(a) or {})
    monkeypatch.setattr(resources, "find_interview_links", lambda topics, role, usage=None: link_topics.append(
        (topics, role)) or {t: {"title": "ROI explained", "url": "https://youtu.be/x", "kind": "video"} for t in topics})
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
    assert subject == "Your interview practice notes"
    assert "💪 Your rollout story already sounds like a Head of AI talking." in body
    assert "score" not in body.lower() and "★" not in body                 # notes, not a scorecard
    assert body.index("WHAT YOU DID WELL") < body.index("QUESTION BY QUESTION")
    assert "1. Walk me through your background." in body and "A great answer: Open with" in body
    assert "Ava's take: Didn't know yet" in body
    assert "Learn more (video): ROI explained\n   https://youtu.be/x" in body
    assert "/?ref=" in body and "/feedback?call=" in body
    assert link_topics == [(["AI ROI measurement"], "Head of AI")]     # one search, weak topics only
    assert researched == [] and world.whatsapp == []  # no full research or WhatsApp for interviews

    tabs = [t for t, _ in world.rows]
    assert "Interviews" in tabs and "Interview_Quality" in tabs and "Quality" not in tabs
    row = next(r for t, r in world.rows if t == "Interviews")
    assert row["questions"] == "(not shared)"  # no team-review consent

    profile = store.load_profile(PHONE)
    last = profile["calls"][-1]
    assert last["mode"] == "interview" and last["interview"]["role"] == "Head of AI"
    assert profile["last_interview"]["company"] == "Flipkart"
    history = store.history_text(profile)
    assert "(interview practice)" in history and "Walk me through your background." in history
    assert "ROI explained" in " ".join(last["resources_sent"])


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


def test_new_users_start_with_two_free_calls(world):
    assert store.free_calls_left(PHONE) == config.FREE_CALLS == 2
    store.consume_call(PHONE, "free")
    assert store.free_calls_left(PHONE) == 1
    store.consume_call(PHONE, "free")
    assert store.free_calls_left(PHONE) == 0
    assert json.loads(world.db[f"usage/{store.phone_hash(PHONE)}.json"])["plan"] == store.USAGE_PLAN


def test_referral_earns_a_free_call_after_the_friends_first_real_call(world, monkeypatch):
    monkeypatch.setattr(config, "REFERRAL_MIN_SECS", 0)
    store.save_profile({"phone": PHONE, "name": "Alok Ranjan", "email": "alok@example.com"})
    store.consume_call(PHONE, "free")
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
    assert s["free_calls_left"] == 2 and s["referral_bonus"] == 0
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


JD = ("Head of AI, Marico, Mumbai. Must have: 12+ years in data and AI, 4+ leading teams of 20+; shipped GenAI "
      "products across sales or supply chain; owned an AI budget and showed ROI to the CXO team.")


def _interview_request(world, **fields):
    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            r = await c.post("/api/call", data=form(mode="interview", **fields))
            return r.status, await r.json()
        finally:
            await c.close()
    return run(go())


def test_mock_interview_from_a_job_description_alone(world):
    status, body = _interview_request(world, job_description=JD)
    assert status == 200, body
    rec = json.loads(world.db[f"calls/{body['sid']}.json"])
    assert rec["interview"]["role"] == "" and "Marico" in rec["interview"]["job_description"]
    prompt = config.system_prompt("Alok", "resume", "(none)", "", False, "interview", rec["interview"])
    assert "Role: (read it from the job description)" in prompt
    assert "WHEN THERE IS A JOB DESCRIPTION" in prompt and "owned an AI budget" in prompt


def test_mock_interview_rejects_a_too_short_job_description_without_a_role(world):
    status, body = _interview_request(world, job_description="Head of AI")
    assert status == 400 and "very short" in body["error"]


def test_notes_show_what_each_question_tested(world, monkeypatch):
    fake = FakeGemini()

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                r = await c.post("/api/call", data=form(mode="interview", job_description=JD))
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1])
            finally:
                await c.close()
    run(go())
    _, subject, body = world.mails[-1]
    assert subject == "Your interview practice notes" and "for Head of AI at Flipkart" in body
    assert body.index("HOW YOU MATCH THE JOB DESCRIPTION") < body.index("QUESTION BY QUESTION")
    assert "   Tests: Shipped GenAI products at scale" in body


def test_notes_fall_back_to_a_search_hint_without_a_verified_link():
    from agent import pipeline

    class Call:
        sid, name, phone, interview = "s1", "Alok", "919876543210", {}
        summary = {"target_role": "PM", "questions": [
            {"question": "Q?", "assessment": "Needs work", "model_answer": "A.", "learn_topic": "PM metrics"}]}
    body = pipeline._interview_email(Call, {})
    assert 'Learn more: search for "PM metrics" on YouTube' in body


def test_interview_prompt_coaches_every_answer():
    text = config.system_prompt("Alok", "resume", "(none)", "", False, "interview", {"role": "PM"})
    for must in ("GIVE FEEDBACK straight away", "STAR method", "WHEN THEY DON'T KNOW",
                 "WHEN THEY ASK YOU SOMETHING", "try that answer again", "confident"):
        assert must in text, must


def test_study_links_keep_only_links_the_search_backed(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(resources, "_grounded_json", lambda prompt, usage=None: ({"links": [
        {"topic": "AI ROI measurement", "title": "ROI talk", "url": "https://example.com/roi"},
        {"topic": "STAR method", "title": "Made up", "url": "https://made-up.example/star"},
        {"topic": "Not asked", "title": "x", "url": "https://example.com/x"}]},
        {"https://example.com/roi"}, ""))
    links = resources.find_interview_links(["AI ROI measurement", "STAR method"], "Head of AI")
    assert links == {"AI ROI measurement": {"title": "ROI talk", "url": "https://example.com/roi", "kind": "article"}}
    assert resources.find_interview_links([], "x") == {}


def test_job_description_upload_returns_its_text(world):
    import io

    import aiohttp
    from docx import Document

    async def upload(name=None, data=b""):
        c = await _client()
        try:
            f = aiohttp.FormData()
            f.add_field("x", "1")
            if name:
                f.add_field("file", data, filename=name)
            r = await c.post("/api/jd/parse", data=f)
            return r.status, await r.json()
        finally:
            await c.close()

    doc, buf = Document(), io.BytesIO()
    doc.add_paragraph(JD)
    doc.save(buf)
    for name, data in (("jd.txt", JD.encode()), ("jd.docx", buf.getvalue())):
        status, body = run(upload(name, data))
        assert status == 200 and body == {"text": JD, "truncated": False}, name

    status, body = run(upload("long.txt", b"Own the roadmap. " * 800))
    assert status == 200 and body["truncated"] and len(body["text"]) == config.MAX_JOB_DESCRIPTION_CHARS
    assert run(upload("jd.png", b"x" * 500))[0] == 422
    assert run(upload("jd.pdf", b"%PDF broken"))[0] == 422
    assert run(upload())[0] == 400
    assert world.db == {}  # nothing stored


# ---------- notes for a call that ended before Ava saved them ----------

def test_dropped_interview_call_still_gets_notes_written_from_the_transcript(world, monkeypatch):
    from agent import recovery
    monkeypatch.setattr(config, "MIN_COUNTED_CALL_SECS", 0)
    monkeypatch.setattr(recovery, "caller_turns", lambda transcript: 3)  # a real conversation
    asked = []
    monkeypatch.setattr(recovery, "notes_from_transcript", lambda t, mode, *a: asked.append((t, mode)) or {
        "target_role": "SDET", "strengths": "Clear on Karate and CI/CD.",
        "questions": [{"question": "How do you validate REST API responses?",
                       "answer_summary": "Not answered: the call ended here", "assessment": "Didn't know yet",
                       "model_answer": "Start with schema checks, then...", "learn_topic": "API contract testing"}]})

    async def go():
        async with FakeGemini(drop=True) as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                r = await c.post("/api/call", data=form(mode="interview", iv_role="SDET"))
                assert r.status == 200, await r.text()
                await run_phone_leg(c, world.placed[-1][1], seconds=1.0)
            finally:
                await c.close()
    run(go())
    assert asked and asked[0][1] == "interview" and "Caller: I want to lead AI teams" in asked[0][0]
    to, subject, body = world.mails[-1]
    assert subject == "Your interview practice notes"
    assert "Your call ended before Ava could wrap up" in body
    assert "How do you validate REST API responses?" in body and "A great answer: Start with schema" in body
    assert any(t == "Interviews" for t, _ in world.rows)  # the usual Sheet row too
    sid = world.placed[-1][1].split("sid=")[1].split("&")[0]
    assert store.load(sid)["status"] == "completed"


def test_a_call_with_no_real_conversation_gets_no_made_up_notes(world, monkeypatch):
    from agent import recovery
    monkeypatch.setattr(config, "MIN_COUNTED_CALL_SECS", 0)
    called = []
    monkeypatch.setattr(recovery, "notes_from_transcript", lambda *a: called.append(a) or {"goal": "x"})

    async def go():
        async with FakeGemini(drop=True) as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                assert (await c.post("/api/call", data=form())).status == 200
                await run_phone_leg(c, world.placed[-1][1], seconds=1.0)
            finally:
                await c.close()
    run(go())
    assert called == [] and world.mails == []  # one caller line isn't a conversation


def test_recovered_notes_keep_only_the_tools_fields(monkeypatch):
    from agent import recovery

    class Resp:
        def raise_for_status(self): pass
        def json(self):
            return {"usageMetadata": {}, "candidates": [{"content": {"parts": [{"text": json.dumps(
                {"target_role": "SDET", "questions": [], "made_up_field": "x"})}]}}]}
    sent = []
    monkeypatch.setattr(recovery.requests, "post", lambda url, **kw: sent.append(kw) or Resp())
    notes = recovery.notes_from_transcript("Coach: Hi\nCaller: Hello", "interview", "resume", "jd")
    assert notes == {"target_role": "SDET", "questions": []}
    prompt = sent[0]["json"]["contents"][0]["parts"][0]["text"]
    assert "Never invent" in prompt and '"answer_summary"' in prompt and "Caller: Hello" in prompt
    assert recovery.caller_turns(["Coach: Hi", "Caller: Yes, yes.", "Caller: b?n", "Caller: My name is Amrita"]) == 2


# ---------- long calls: resumed Gemini sessions and time signals ----------

def test_call_continues_on_a_resumed_gemini_connection_after_goaway(world, monkeypatch):
    fake = FakeGemini(go_away=True)

    async def go():
        async with fake as url:
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                assert (await c.post("/api/call", data=form())).status == 200
                await run_phone_leg(c, world.placed[-1][1])
            finally:
                await c.close()
    run(go())
    assert len(fake.setups) == 2                                   # one switch
    assert fake.setups[0]["sessionResumption"] == {}               # asked for handles
    assert fake.setups[0]["contextWindowCompression"] == {"slidingWindow": {}}
    assert fake.setups[1]["sessionResumption"] == {"handle": "handle-1"}
    # The save and goodbye happened on the resumed connection: the summary email went out.
    assert world.mails and world.mails[-1][1] == "Your career coaching summary and resources"


def test_interview_calls_get_thirty_minutes_and_coaching_keeps_ten():
    assert config.call_limits("interview") == (1500, 1800)
    assert config.call_limits("coaching") == (config.WRAP_UP_SECS, config.MAX_CALL_SECS)


def test_vobiz_line_limit_follows_the_mode(world, monkeypatch):
    limits = []
    from agent import vobiz_api
    monkeypatch.setattr(vobiz_api, "place_call", lambda to, a, h, time_limit=0: limits.append(time_limit) or "req")

    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            assert (await c.post("/api/call", data=form(mode="interview", iv_role="SDET"))).status == 200
            monkeypatch.setattr(store, "check_and_record_call", lambda phone: None)
            monkeypatch.setattr(store, "entitlement", lambda phone, profile: "free")
            assert (await c.post("/api/call", data=form())).status == 200
        finally:
            await c.close()
    run(go())
    assert limits == [1800 + 60, config.MAX_CALL_SECS + 60]


def test_time_signals_tell_ava_to_close_then_save(world, monkeypatch):
    from agent import pipeline
    sent = []

    class Gem:
        async def send(self, msg):
            sent.append(json.loads(msg)["realtimeInput"]["text"])

    class WS:
        closed = False

    call = pipeline.Call({"sid": "s", "name": "A", "email": "", "phone": PHONE, "resume": "r", "mode": "interview"})
    monkeypatch.setattr(config, "INTERVIEW_WRAP_UP_SECS", 1)
    monkeypatch.setattr(config, "INTERVIEW_MAX_CALL_SECS", 3)
    monkeypatch.setattr(config, "FINAL_MINUTE_SECS", 1)
    run(pipeline._watchdog(WS(), Gem(), call))
    assert sent[0].startswith("[TIME_CHECK]") and "Do NOT ask any new interview question" in sent[0]
    assert sent[1].startswith("[FINAL_MINUTE]") and call.end_reason == "time limit"


def test_interview_prompt_paces_eight_to_ten_questions_over_thirty_minutes():
    text = config.system_prompt("Priya", "resume", "(none)", "", False, "interview",
                                {"role": "PM", "company": "", "type": "mixed", "job_description": ""})
    assert "EIGHT to TEN questions" in text and "about thirty minutes" in text
    assert "[FINAL_MINUTE]" in text and "do NOT ask any new interview question" in text


def test_long_interview_notes_are_rebuilt_when_the_transcript_covers_more(world, monkeypatch):
    from agent import pipeline, recovery
    monkeypatch.setattr(pipeline, "LONG_CALL_SECS", -1)  # treat this call as long
    three = [{"question": f"Question {i}", "model_answer": "..."} for i in (1, 2, 3)]
    monkeypatch.setattr(recovery, "notes_from_transcript", lambda *a: {"target_role": "Head of AI", "questions": three})

    async def go():
        async with FakeGemini() as url:  # Ava saves 2 questions
            monkeypatch.setattr(config, "GEMINI_WS_URL", url)
            c = await _client(verified_cookie(PHONE))
            try:
                assert (await c.post("/api/call", data=form(mode="interview", iv_role="Head of AI"))).status == 200
                await run_phone_leg(c, world.placed[-1][1])
            finally:
                await c.close()
    run(go())
    body = world.mails[-1][2]
    assert "3. Question 3" in body and "Your call ended before" not in body
