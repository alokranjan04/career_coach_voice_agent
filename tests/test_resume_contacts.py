"""Contact details read from the resume, optional phone/email for returning users,
and a new upload always replacing the resume on file."""
import asyncio

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

import app as appmod
from agent import store
from agent.resume import extract_contacts
from conftest import verified_cookie

PHONE = "919812345678"
BODY = "Senior Data Engineer at Infosys. Built Spark pipelines and led a team of five. " * 3
RESUME_V1 = ("PRIYA SHARMA\nBengaluru | priya.sharma@example.com | +91 98123-45678\n" + BODY).encode()
RESUME_V2 = ("Priya Sharma\nEmail: priya.new@example.in  Mobile: 098123 45678\n"
             "Engineering Manager at Flipkart, owns the payments platform. " * 3).encode()


def run(coro):
    return asyncio.run(coro)


async def _client(cookies=None) -> TestClient:
    c = TestClient(TestServer(appmod.make_app()), cookies=cookies or {})
    await c.start_server()
    return c


def _form(resume: bytes = b"", **fields) -> aiohttp.FormData:
    f = aiohttp.FormData()
    for k, v in {"consent": "yes", **fields}.items():
        f.add_field(k, v)
    f.add_field("resume", resume, filename="cv.txt" if resume else "")
    return f


def test_extract_contacts_from_resume_text():
    assert extract_contacts(RESUME_V1.decode()) == {
        "name": "Priya Sharma", "email": "priya.sharma@example.com", "phone": PHONE}
    assert extract_contacts(RESUME_V2.decode())["phone"] == PHONE
    assert extract_contacts("Worked 2019 - 2023 at ACME. Call 12345 67890.")["phone"] == ""


def test_parse_endpoint_returns_form_ready_contacts(world):
    async def go():
        c = await _client()
        try:
            f = aiohttp.FormData()
            f.add_field("resume", RESUME_V1, filename="cv.txt")
            r = await c.post("/api/resume/parse", data=f)
            return r.status, await r.json()
        finally:
            await c.close()
    status, body = run(go())
    assert status == 200
    assert body == {"name": "Priya Sharma", "email": "priya.sharma@example.com", "phone": "9812345678"}
    assert not world.db  # nothing stored


def test_resume_contacts_used_and_new_upload_replaces_old(world):
    async def go():
        c = await _client(verified_cookie(PHONE))
        try:
            # First call: only the resume, no phone, name or email typed.
            r1 = await c.post("/api/call", data=_form(RESUME_V1))
            assert r1.status == 200, await r1.text()
            first = store.load_profile(PHONE)
            # Returning user: nothing but consent; everything comes from the profile.
            r2 = await c.post("/api/call", data=_form())
            assert r2.status == 200, await r2.text()
            # Details typed, then a new resume: the latest resume wins and the old details go.
            r3 = await c.post("/api/call", data=_form(target_role="Director"))
            assert r3.status == 200, await r3.text()
            r4 = await c.post("/api/call", data=_form(RESUME_V2))
            assert r4.status == 200, await r4.text()
            session = await (await c.get("/api/session")).json()
            return first, session
        finally:
            await c.close()
    first, session = run(go())
    assert first["name"] == "Priya Sharma" and first["email"] == "priya.sharma@example.com"
    assert [p[0] for p in world.placed] == [PHONE] * 4
    profile = store.load_profile(PHONE)
    assert "Flipkart" in profile["resume"] and "Infosys" not in profile["resume"]
    assert "latest version" in profile["resume"] and profile["details"] == {}
    assert profile["resume_filename"] == "cv.txt" and profile["resume_uploaded_at"]
    assert profile["name"] == "Priya Sharma"            # saved name kept
    assert profile["email"] == "priya.new@example.in"   # email from the latest resume
    assert session["resume_name"] == "cv.txt" and session["email_hint"] == "pr•••@example.in"


def test_resume_phone_still_needs_verification(world):
    async def go():
        c = await _client()
        try:
            r = await c.post("/api/call", data=_form(RESUME_V1))
            return r.status, await r.json()
        finally:
            await c.close()
    status, body = run(go())
    assert status == 401 and body["needs_verification"] and world.placed == []
