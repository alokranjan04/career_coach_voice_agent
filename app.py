"""HTTP entry point.

Pages:  GET / · /privacy · /terms · /my-data · /feedback · /admin
User API (the verified-phone cookie comes from OTP sign-in):
  GET  /api/config               public settings for the page (Firebase, Razorpay key, prices)
  GET  /api/session              which number this browser has verified, and its plan
  POST /api/verify               exchange a Firebase ID token for the verified-phone cookie
  POST /api/logout
  POST /api/resume/parse         resume file → name, email and phone found in it (nothing stored)
  POST /api/jd/parse             job description file → its text, for the box on the page (nothing stored)
  POST /api/call                 form + resume → consent record → entitlement → Vobiz call,
                                 or with schedule_at: a booking for later (agent/scheduling.py)
  POST /api/schedule/cancel      cancel this number's booked call
  GET  /api/call/{sid}           call status for the page to poll
  POST /api/pay/order            Razorpay order for a day pass
  POST /api/pay/verify           checkout result → signature check → day pass
  GET  /api/my-data              download everything stored for the verified number
  POST /api/my-data/delete       erase it
  POST /api/feedback             stars, issues and ideas (anyone; linked to the number when verified)
Admin API (verified number listed in ADMIN_PHONES):
  GET  /api/admin/overview       counts, users and feedback
  GET  /api/admin/user/{phone}   one user; resume and transcripts only if they allowed team review
  GET  /api/admin/analytics      website visits per day, by city, source, page, device (?days=7|30|90)
Webhooks: POST /answer, /hangup (Vobiz) · POST /api/razorpay/webhook
Scheduled (Cloud Scheduler, OIDC-authenticated): POST /internal/cron/{hourly,daily,weekly}
Booked calls (Cloud Tasks, same OIDC identity): POST /internal/scheduled/{id}
Other: GET /stream (media WebSocket) · GET /health
"""
import asyncio
import json
import re
import sys
import time
import traceback
from datetime import datetime

from aiohttp import web

from agent import admin, analytics, attribution, auth, config, scheduling, integrations, obs, otp, payments, quality, store, telephony, vobiz_api
from agent import whatsapp as wa
from agent.pipeline import call_handler, check_balances
from agent.resume import ResumeError, extract_contacts, extract_text, indian_mobile

# Windows consoles default to cp1252 and crash on non-ASCII log lines.
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

STATIC = config.ROOT / "static"
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


def _base_url(request: web.Request) -> str:
    if config.PUBLIC_URL:
        return config.PUBLIC_URL
    # Behind Cloud Run / ngrok the app sees plain HTTP; trust the proxy headers.
    proto = request.headers.get("X-Forwarded-Proto", "https" if request.secure else "http")
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{proto}://{host}"


_indian_mobile = indian_mobile


def _mask_email(email: str) -> str:
    """pr•••@gmail.com: enough for the user to recognise the address on file."""
    local, _, domain = email.partition("@")
    return f"{local[:2]}•••@{domain}" if domain else ""


# Optional profile fields for users who'd rather not upload a resume: (label, max length).
DETAIL_FIELDS = {
    "current_role": ("Current role and company", 160),
    "experience": ("Years of experience", 40),
    "education": ("Education", 200),
    "skills": ("Key skills", 300),
    "target_role": ("Role they're aiming for", 160),
    "about": ("In their own words", 1500),
}


def _own_host(request: web.Request) -> str:
    return (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()


def _attribution(raw, request: web.Request) -> dict:
    """First-touch source data sent by the browser (a dict, or JSON text from a form)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw[:2000])
        except ValueError:
            raw = {}
    return attribution.normalize(raw, _own_host(request))


def _job_description(form) -> str:
    """Optional job description for either mode ("iv_jd" is the older field name)."""
    return _clean_text(form.get("job_description") or form.get("iv_jd"), config.MAX_JOB_DESCRIPTION_CHARS)


def _interview_fields(form) -> tuple:
    """(interview dict, error message) for a mock-interview request."""
    role = re.sub(r"\s+", " ", _clean_text(form.get("iv_role"), 100))
    jd = _job_description(form)
    # The job description makes the interview real; the role alone is the fallback.
    if len(jd) < config.MIN_JOB_DESCRIPTION_CHARS and len(role) < 2:
        return {}, ("Please paste the job description, or at least tell us the role you're interviewing for."
                    if not jd else "That job description is very short. Paste the full one, or add the role.")
    kind = str(form.get("iv_type", "mixed"))
    return {"role": role if len(role) >= 2 else "", "company": re.sub(r"\s+", " ", _clean_text(form.get("iv_company"), 100)),
            "type": kind if kind in config.INTERVIEW_TYPES else "mixed", "job_description": jd}, ""


def _clean_text(value, limit: int) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f<>{}]", "", str(value or "")).strip()[:limit]


def _background(doc: str, details: dict, uploaded_at: float = 0) -> str:
    """What the coach knows about the user: resume text and/or the typed profile."""
    parts = []
    if doc:
        when = f", uploaded {datetime.fromtimestamp(uploaded_at, store.IST):%d %b %Y}" if uploaded_at else ""
        parts.append(f"RESUME (latest version{when}; it replaces any older resume mentioned in previous calls):\n"
                     + doc)
    if details:
        parts.append("PROFILE FROM WEBSITE FORM:\n" + "\n".join(
            f"{DETAIL_FIELDS[k][0]}: {v}" for k, v in details.items() if k in DETAIL_FIELDS))
    return "\n\n".join(parts)[:config.MAX_RESUME_CHARS]


def _client_ip(request: web.Request) -> str:
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()) or (request.remote or "")


def _error(message: str, status: int = 400, **extra) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


def _page(name: str):
    async def handler(request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / name)
    return handler


# ---------- session and verification ----------

async def public_config(request: web.Request) -> web.Response:
    return web.json_response({
        "firebase": {"apiKey": config.FIREBASE_WEB_API_KEY,
                     "authDomain": f"{config.GCP_PROJECT}.firebaseapp.com", "projectId": config.GCP_PROJECT},
        "razorpay_key_id": config.RAZORPAY_KEY_ID,
        "free_calls": config.FREE_CALLS, "free_calls_max": config.FREE_CALLS_MAX,
        "referral_bonus_calls": config.REFERRAL_BONUS_CALLS, "day_pass_rupees": config.DAY_PASS_PAISE // 100,
        "min_job_description_chars": config.MIN_JOB_DESCRIPTION_CHARS,
        "scheduling_available": scheduling.enabled(),
        "day_pass_calls": config.DAY_PASS_CALLS, "day_pass_hours": config.DAY_PASS_HOURS,
        "whatsapp_available": bool(wa.enabled()), "consent_version": config.CONSENT_VERSION})


async def session(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    if not phone:
        return web.json_response({"phone": ""})
    profile = await asyncio.to_thread(store.load_profile, phone)
    p = store.active_pass(profile)
    code = await asyncio.to_thread(store.ensure_referral_code, phone)
    return web.json_response({
        "phone": "+" + phone, "is_admin": admin.is_admin(phone),
        "referral_link": f"{config.SITE_URL or _base_url(request)}/?ref={code}",
        "referral_bonus": await asyncio.to_thread(store.referral_bonus, phone),
        "last_interview": {k: v for k, v in (profile.get("last_interview") or {}).items() if k != "job_description"},
        "scheduled": ({**s, "label": scheduling.label(s["at"])} if (s := scheduling.active(profile)) else None),
        "allow_review": bool(profile.get("allow_review")), "has_profile": bool(profile.get("resume")),
        "first_name": profile.get("name", "").split(" ")[0],
        "has_name": bool(profile.get("name")), "email_hint": _mask_email(profile.get("email", "")),
        "resume_name": profile.get("resume_filename", "") if profile.get("resume_doc") else "",
        "resume_uploaded_at": profile.get("resume_uploaded_at") if profile.get("resume_doc") else None,
        "free_calls_left": await asyncio.to_thread(store.free_calls_left, phone),
        "pass_calls_left": (config.DAY_PASS_CALLS - p.get("calls_used", 0)) if p else 0,
        "pass_expires_at": p.get("expires_at") if p else None})


async def verify(request: web.Request) -> web.Response:
    body = await request.json()
    try:
        e164 = await asyncio.to_thread(auth.verify_id_token, str(body.get("idToken", "")))
    except Exception as e:
        obs.log("otp_failed", f"ID token rejected: {e!r}", severity="WARNING")
        return _error("Verification failed. Please request a new code.", 401)
    phone = _indian_mobile(e164)
    if not phone:
        return _error("Only Indian mobile numbers are supported.", 400)
    profile = await asyncio.to_thread(store.load_profile, phone)
    if profile:
        profile["verified_at"] = profile.get("verified_at") or time.time()
        await asyncio.to_thread(store.save_profile, profile)
    obs.log("otp_verified", "phone verified", phone_last4=phone[-4:])
    resp = web.json_response({"phone": "+" + phone})
    auth.set_cookie(resp, phone)
    return resp


# ---------- voice OTP (Ava's number calls and reads the code) ----------

async def otp_send(request: web.Request) -> web.Response:
    body = await request.json()
    phone = _indian_mobile(str(body.get("phone", "")))
    if not phone:
        return _error("Please enter a valid 10-digit Indian mobile number.")
    if await asyncio.to_thread(store.spend_today) >= config.DAILY_SPEND_CAP_INR:
        return _error("Verification is busy right now. Please try again later.", 503)
    try:
        token = await asyncio.to_thread(otp.start, phone, _client_ip(request))
    except otp.OtpError as e:
        obs.log("otp_limited", str(e), severity="WARNING", phone_last4=phone[-4:])
        return _error(str(e), e.status)
    base = config.PUBLIC_URL or _base_url(request)
    try:
        await asyncio.to_thread(vobiz_api.place_call, phone, f"{base}/otp/answer?k={token}",
                                f"{base}/otp/hangup", 90)
    except vobiz_api.CallError as e:
        obs.log("otp_call_failed", str(e), severity="ERROR", phone_last4=phone[-4:])
        return _error("We couldn't call you with a code. Please try again.", 502)
    await asyncio.to_thread(store.add_spend, {"vobiz_otp": config.VOBIZ_RATE_PER_MIN_INR})
    obs.log("otp_sent", "voice OTP call placed", phone_last4=phone[-4:])
    return web.json_response({"ok": True, "phone": "+" + phone})


async def otp_verify(request: web.Request) -> web.Response:
    body = await request.json()
    phone = _indian_mobile(str(body.get("phone", "")))
    if not phone:
        return _error("Please enter a valid 10-digit Indian mobile number.")
    source = _attribution(body.get("attribution"), request)
    source.update(analytics.place(request.headers))  # approximate city of a new signup
    try:
        first = await asyncio.to_thread(otp.verify, phone, str(body.get("code", "")), source)
    except otp.OtpError as e:
        obs.log("otp_failed", str(e), severity="WARNING", phone_last4=phone[-4:])
        return _error(str(e), e.status)
    profile = await asyncio.to_thread(store.load_profile, phone)
    if profile:
        profile["verified_at"] = profile.get("verified_at") or time.time()
        await asyncio.to_thread(store.save_profile, profile)
    referred = bool(source["ref"]) and await asyncio.to_thread(store.record_referral, phone, source["ref"])
    obs.log("otp_verified", "phone verified by voice OTP", phone_last4=phone[-4:], new_signup=first,
            source=source["source"], campaign=source["campaign"], referred=referred)
    resp = web.json_response({"phone": "+" + phone})
    auth.set_cookie(resp, phone)
    return resp


async def otp_answer(request: web.Request) -> web.Response:
    code = await asyncio.to_thread(otp.code_for_call, request.query.get("k", ""))
    xml = otp.answer_xml(code) if code else \
        '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
    return web.Response(text=xml, content_type="text/xml")


async def otp_hangup(request: web.Request) -> web.Response:
    return web.Response(text="OK")


async def logout(request: web.Request) -> web.Response:
    resp = web.json_response({"ok": True})
    resp.del_cookie(auth.COOKIE, path="/")
    return resp


# ---------- calls ----------

def _read_upload(form) -> tuple:
    """(filename, resume text) for a chosen file, ("", "") when none. Raises ResumeError."""
    upload = form.get("resume")
    if isinstance(upload, web.FileField) and upload.filename:
        return _clean_text(upload.filename, 120), extract_text(upload.filename, upload.file.read())
    return "", ""


async def parse_resume(request: web.Request) -> web.Response:
    """Read the contact details from a resume so the page can fill in the form.
    Nothing is stored: the file is sent again with the call request."""
    try:
        form = await request.post()
        filename, text = await asyncio.to_thread(_read_upload, form)
    except web.HTTPRequestEntityTooLarge:
        return _error("That file is too large (max 5 MB).", 413)
    except ResumeError as e:
        return _error(str(e), 422)
    if not text:
        return _error("Please choose a resume file.")
    found = extract_contacts(text)
    return web.json_response({**found, "phone": found["phone"][2:]})  # 10 digits, as typed on the form


async def parse_job_description(request: web.Request) -> web.Response:
    """Text of an uploaded job description, which the page puts in the box for the
    user to check and edit. Nothing is stored."""
    try:
        form = await request.post()
        upload = form.get("file")
        if not (isinstance(upload, web.FileField) and upload.filename):
            return _error("Please choose a job description file.")
        text = await asyncio.to_thread(lambda: extract_text(upload.filename, upload.file.read()))
    except web.HTTPRequestEntityTooLarge:
        return _error("That file is too large (max 5 MB).", 413)
    except ResumeError as e:
        return _error(str(e), 422)
    limit = config.MAX_JOB_DESCRIPTION_CHARS
    text = _clean_text(text, limit + 1)
    return web.json_response({"text": text[:limit], "truncated": len(text) > limit})


class CallRefused(Exception):
    """A call that can't be placed: message for the user, HTTP status, extra JSON."""

    def __init__(self, message: str, status: int, **extra):
        super().__init__(message)
        self.status, self.extra = status, extra


NO_BACKGROUND = "(No resume or profile shared. Ask general questions for the role.)"


def _place_call(phone: str, profile: dict, call_background: str, mode: str, interview: dict,
                job_description: str, base: str) -> dict:
    """Guardrails, then the outbound call. Blocking. Raises CallRefused.
    Used for calls placed now and for calls booked for later."""
    spent = store.spend_today()
    if spent >= config.DAILY_SPEND_CAP_INR:
        obs.log("spend_cap_refused", "call refused: daily spend cap reached", severity="WARNING", spent_inr=spent)
        raise CallRefused("Ava is fully booked for today. Please try again tomorrow.", 503)
    kind = store.entitlement(phone, profile)
    if kind == "payment_required":
        raise CallRefused(PAYMENT_REQUIRED, 402, payment_required=True)
    try:
        store.check_and_record_call(phone)
    except store.RateLimited as e:
        raise CallRefused(str(e), 429)
    rec = store.create({**profile, "resume": call_background}, kind, mode, interview, job_description)
    try:
        vobiz_api.place_call(phone, f"{base}/answer?sid={rec['sid']}&token={rec['token']}",
                             f"{base}/hangup?sid={rec['sid']}",
                             time_limit=config.call_limits(mode)[1] + 60)  # Ava ends it first
    except vobiz_api.CallError as e:
        store.update(rec["sid"], status="failed", resume="", token="")
        obs.log("call_place_failed", str(e), severity="ERROR", call_id=rec["sid"])
        raise CallRefused(str(e), 502)
    obs.log("call_placed", "outbound call placed", call_id=rec["sid"], phone_last4=phone[-4:],
            mode=mode, source=(profile.get("source") or {}).get("source", ""), entitlement=kind,
            resume_chars=len(call_background), previous_calls=len(profile.get("calls", [])))
    return rec


PAYMENT_REQUIRED = (f"You've used your free calls. Invite a friend to earn another one, or get a day "
                    f"pass: ₹{config.DAY_PASS_PAISE // 100} for up to {config.DAY_PASS_CALLS} calls.")


async def request_call(request: web.Request) -> web.Response:
    try:
        form = await request.post()
        filename, new_doc = await asyncio.to_thread(_read_upload, form)
    except web.HTTPRequestEntityTooLarge:
        return _error("That file is too large (max 5 MB).", 413)
    except ResumeError as e:
        return _error(str(e), 422)
    found = extract_contacts(new_doc) if new_doc else {"name": "", "email": "", "phone": ""}

    # Phone: typed on the form, else this browser's verified number, else the one in the resume.
    raw_phone = str(form.get("phone", "")).strip()
    phone = _indian_mobile(raw_phone) if raw_phone else (auth.verified_phone(request) or found["phone"])
    if not phone:
        return _error("Please enter a valid 10-digit Indian mobile number.")
    if auth.verified_phone(request) != phone:
        return _error("Please verify your number with the OTP first.", 401, needs_verification=True)
    if form.get("consent") != "yes":
        return _error("Please tick the consent box.")
    mode = str(form.get("mode") or config.DEFAULT_MODE)
    if mode not in config.MODES:
        return _error("Please choose a coaching call or interview practice.")
    interview, problem = _interview_fields(form) if mode == "interview" else ({}, "")
    if problem:
        return _error(problem)

    # Returning users only give their number: everything else falls back to the
    # latest resume, then their saved profile. The call only goes to the verified number.
    profile = await asyncio.to_thread(store.load_profile, phone)
    name = re.sub(r"\s+", " ", _clean_text(form.get("name"), 80)) or profile.get("name", "") or found["name"]
    email = str(form.get("email", "")).strip()[:120] or found["email"] or profile.get("email", "")
    # Background = an uploaded resume, a short profile typed on the form, or both.
    # Older profiles only have "resume"; treat that as the resume document.
    doc = profile.get("resume_doc", profile.get("resume", "") if "details" not in profile else "")
    details = profile.get("details", {})
    uploaded_at = profile.get("resume_uploaded_at", 0)
    if new_doc:
        # A new upload always replaces the old resume, and the profile typed
        # alongside the old one, so Ava works from the latest version only.
        doc, details, uploaded_at = new_doc, {}, time.time()
        profile.update(resume_filename=filename, resume_uploaded_at=uploaded_at)
    typed = {key: _clean_text(form.get(key), limit) for key, (_, limit) in DETAIL_FIELDS.items()}
    typed = {k: v for k, v in typed.items() if v}
    if typed:
        details = typed
    resume = _background(doc, details, uploaded_at)
    call_background = resume  # what Ava gets on this call; only real background is saved
    if len(resume.strip()) < 40:
        if mode == "coaching":
            return _error("Please upload your resume, or tell us a little about yourself: "
                          "your current role and the role you're aiming for.")
        # Interview practice works from the role alone; the background only sharpens it.
        call_background = NO_BACKGROUND
    if not name:
        return _error("Please enter your name.")
    if not EMAIL_RE.match(email):
        return _error("Please enter a valid email address.")

    # Where this user came from (first touch only) and who referred them, recorded
    # before their first call so the referrer can be credited after it.
    source = _attribution(form.get("attribution"), request)
    heard = attribution.heard_from(form.get("heard_from"))
    if source["ref"]:
        await asyncio.to_thread(store.record_referral, phone, source["ref"])

    # A call booked for later: check the time now, and that a free call or pass is
    # there (so they can pay first); the other guardrails run when it is placed.
    schedule_at = 0.0
    if str(form.get("schedule_at", "")).strip():
        if not scheduling.enabled():
            return _error("Booking a call for later isn't available right now. Please choose 'Call me now'.", 503)
        try:
            schedule_at = float(form.get("schedule_at"))
        except ValueError:
            return _error("Please pick a time for your call.")
        if (problem := scheduling.problem(schedule_at)):
            return _error(problem)
        if await asyncio.to_thread(store.entitlement, phone, profile) == "payment_required":
            return _error(PAYMENT_REQUIRED, 402, payment_required=True)

    whatsapp = form.get("whatsapp") == "yes" and bool(wa.enabled())  # off unless Twilio is fully set up
    allow_review = form.get("allow_review") == "yes"  # optional: lets the team read resume and transcripts
    purposes = ([f"{mode}_call", "resume_and_call_memory", "email_summary"]
                + (["whatsapp_summary"] if whatsapp else []) + (["team_review"] if allow_review else []))
    await asyncio.to_thread(store.record_consent, phone, purposes, _client_ip(request),
                            request.headers.get("User-Agent", ""))
    if resume != profile.get("resume"):
        profile["resume_updated"] = time.time()
    profile.update(phone=phone, name=name, email=email, resume=resume, resume_doc=doc, details=details,
                   whatsapp_opt_in=whatsapp, allow_review=allow_review)
    profile.setdefault("source", source)  # first touch wins
    if heard and not profile.get("heard_from"):
        profile["heard_from"] = heard
    if interview:
        profile["last_interview"] = interview
    await asyncio.to_thread(store.save_profile, profile)

    if schedule_at:
        try:
            booking = await asyncio.to_thread(scheduling.book, phone, schedule_at, mode, interview,
                                              _job_description(form), call_background == NO_BACKGROUND)
        except Exception as e:
            obs.log("schedule_failed", repr(e), severity="ERROR", phone_last4=phone[-4:])
            return _error("We couldn't book that time just now. Please try again, or choose 'Call me now'.", 502)
        obs.log("call_scheduled", "call booked for later", booking=booking["id"], phone_last4=phone[-4:],
                mode=mode, minutes_ahead=round((schedule_at - time.time()) / 60))
        asyncio.get_running_loop().run_in_executor(None, _booking_email, name, email, schedule_at, mode)
        return web.json_response({"scheduled": {"at": schedule_at, "label": scheduling.label(schedule_at),
                                                "mode": mode}})

    try:
        rec = await asyncio.to_thread(_place_call, phone, profile, call_background, mode, interview,
                                      _job_description(form), _base_url(request))
    except CallRefused as e:
        return _error(str(e), e.status, **e.extra)
    return web.json_response({"sid": rec["sid"], "mode": mode})


def _booking_email(name: str, email: str, at: float, mode: str) -> None:
    what = "interview practice" if mode == "interview" else "coaching call"
    body = "\n".join([
        f"Hi {name.split(' ')[0] or 'there'},", "",
        f"You're booked. Ava will call you on {scheduling.label(at)} (IST) for your {what}.",
        f"The call comes from +91 80654 81243 and takes about {30 if mode == 'interview' else 10} minutes. "
        "Keep your phone close!", "",
        f"To change or cancel, open {config.SITE_URL}/#start on the phone or computer you booked from.", "",
        "See you then,", "Ava"])
    try:
        integrations.send_email(email, f"Ava will call you on {scheduling.label(at)}", body)
    except Exception as e:
        obs.log("booking_email_failed", repr(e), severity="WARNING")


def _booking_problem_email(rec: dict, profile: dict, reason: str) -> None:
    """A booked call that couldn't be placed: say why, and how to book again."""
    if not profile.get("email"):
        return
    body = "\n".join([
        f"Hi {(profile.get('name') or 'there').split(' ')[0]},", "",
        f"We're sorry: Ava couldn't make the call you booked for {scheduling.label(rec['at'])}.", reason, "",
        f"You can book another time or call now: {config.SITE_URL}/#start", "", "Ava"])
    try:
        integrations.send_email(profile["email"], "Your call with Ava didn't go ahead", body)
    except Exception as e:
        obs.log("booking_email_failed", repr(e), severity="WARNING")


async def cancel_schedule(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    if not phone:
        return _error("Please verify your number first.", 401, needs_verification=True)
    cancelled = await asyncio.to_thread(scheduling.cancel, phone)
    return web.json_response({"cancelled": cancelled})


def _run_booking(booking_id: str, base: str) -> dict:
    """Place a booked call when its task fires. Blocking. Always ends the task
    (a retried delivery must never ring twice), so problems are emailed instead."""
    rec, skipped = scheduling.claim(booking_id)
    if skipped:
        if skipped == "too late" and rec:
            _booking_problem_email(rec, store.load_profile(rec["phone"]),
                                   "It was more than 30 minutes past the time, so we didn't call unexpectedly.")
        return {"placed": False, "reason": skipped}
    profile = store.load_profile(rec["phone"])
    if not profile:
        scheduling.finish(rec, "failed")
        return {"placed": False, "reason": "no profile"}
    background = NO_BACKGROUND if rec.get("no_background") else profile.get("resume", "")
    try:
        call = _place_call(rec["phone"], profile, background, rec["mode"], rec.get("interview") or {},
                           rec.get("job_description", ""), base)
    except CallRefused as e:
        scheduling.finish(rec, "failed")
        _booking_problem_email(rec, profile, str(e))
        return {"placed": False, "reason": str(e)}
    scheduling.finish(rec, "called")
    return {"placed": True, "sid": call["sid"]}


async def run_booking(request: web.Request) -> web.Response:
    if not _scheduler_ok(request):
        return web.Response(status=403)
    result = await asyncio.to_thread(_run_booking, request.match_info["id"], _base_url(request))
    obs.log("schedule_fired", "booked call due", booking=request.match_info["id"], **result)
    return web.json_response(result)


async def call_status(request: web.Request) -> web.Response:
    rec = await asyncio.to_thread(store.load, request.match_info["sid"])
    if not rec:
        return _error("Unknown call.", 404)
    return web.json_response({k: rec.get(k) for k in ("status", "ended_reason", "summary_saved")})


async def answer(request: web.Request) -> web.Response:
    phone = telephony.get_provider()
    form = await request.post()
    sid, token = request.query.get("sid", ""), request.query.get("token", "")
    rec = await asyncio.to_thread(store.load, sid) if sid else None
    if not rec or not token or rec.get("token") != token:
        obs.log("answer_rejected", f"unknown call sid={sid!r}, hanging up", severity="WARNING")
        return web.Response(text='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
                            content_type="text/xml")
    await asyncio.to_thread(store.update, sid, status="answered", call_uuid=str(form.get("CallUUID", "")))
    obs.log("call_answered", "call answered", call_id=sid)
    ws_url = re.sub(r"^http", "ws", _base_url(request)) + "/stream"
    return web.Response(text=phone.answer_xml(ws_url, {"sid": sid, "token": token}), content_type="text/xml")


async def hangup(request: web.Request) -> web.Response:
    form = await request.post()
    sid = request.query.get("sid", "")
    rec = await asyncio.to_thread(store.load, sid) if sid else None
    cause = str(form.get("HangupCause", ""))
    if rec and rec.get("status") in ("calling", "answered"):
        # The stream never started: unanswered, rejected, or busy.
        await asyncio.to_thread(store.update, sid, status="no_answer", resume="", token="", ended_reason=cause)
        obs.log("call_not_connected", f"call not connected: {cause}", call_id=sid, hangup_cause=cause)
    return web.Response(text="OK")


# ---------- payments ----------

async def pay_order(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    if not phone:
        return _error("Please verify your number first.", 401, needs_verification=True)
    if not payments.enabled():
        return _error("Payments aren't set up yet.", 503)
    try:
        order = await asyncio.to_thread(payments.create_order, phone)
    except payments.PaymentError as e:
        obs.log("payment_order_failed", str(e), severity="ERROR")
        return _error("Couldn't start the payment. Please try again.", 502)
    await asyncio.to_thread(store.save_order, order["id"], phone, order["amount"])
    profile = await asyncio.to_thread(store.load_profile, phone)
    return web.json_response({"order_id": order["id"], "amount": order["amount"], "currency": "INR",
                              "key_id": config.RAZORPAY_KEY_ID,
                              "prefill": {"name": profile.get("name", ""), "email": profile.get("email", ""),
                                          "contact": "+" + phone}})


async def pay_verify(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    body = await request.json()
    order_id = str(body.get("razorpay_order_id", ""))
    payment_id = str(body.get("razorpay_payment_id", ""))
    if not payments.checkout_signature_ok(order_id, payment_id, str(body.get("razorpay_signature", ""))):
        obs.log("payment_signature_bad", "checkout signature mismatch", severity="WARNING")
        return _error("Payment couldn't be verified.", 400)
    order = await asyncio.to_thread(store.load_order, order_id)
    if not order or order["phone"] != phone:
        return _error("Payment doesn't match this number.", 400)
    payment = await asyncio.to_thread(payments.fetch_payment, payment_id)
    if payment.get("status") not in ("captured", "authorized") or payment.get("order_id") != order_id:
        return _error("Payment isn't complete yet.", 402)
    if await asyncio.to_thread(store.grant_day_pass, phone, order_id, payment_id, int(payment.get("amount", 0))):
        obs.log("payment_captured", "day pass bought", phone_last4=phone[-4:], amount_paise=payment.get("amount"),
                method=payment.get("method"), source="checkout")
    return web.json_response({"ok": True})


async def razorpay_webhook(request: web.Request) -> web.Response:
    raw = await request.read()
    if not payments.webhook_signature_ok(raw, request.headers.get("X-Razorpay-Signature", "")):
        obs.log("webhook_signature_bad", "Razorpay webhook signature mismatch", severity="WARNING")
        return web.Response(status=400)
    event = json.loads(raw)
    if event.get("event") in ("payment.captured", "order.paid"):
        payment = event.get("payload", {}).get("payment", {}).get("entity", {})
        order = await asyncio.to_thread(store.load_order, str(payment.get("order_id", "")))
        if order and await asyncio.to_thread(store.grant_day_pass, order["phone"], order["order_id"],
                                             payment.get("id", ""), int(payment.get("amount", 0))):
            obs.log("payment_captured", "day pass bought", phone_last4=order["phone"][-4:],
                    amount_paise=payment.get("amount"), method=payment.get("method"), source="webhook")
    return web.Response(text="OK")


# ---------- data rights (DPDP Act) ----------

async def my_data(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    if not phone:
        return _error("Please verify your number first.", 401, needs_verification=True)
    data = await asyncio.to_thread(store.export_user_data, phone)
    obs.log("data_exported", "user downloaded their data", phone_last4=phone[-4:])
    return web.Response(text=json.dumps(data, ensure_ascii=False, indent=2, default=str),
                        content_type="application/json",
                        headers={"Content-Disposition": "attachment; filename=disha-my-data.json"})


def _erase_sheet_rows(phone: str) -> int:
    if not config.SPREADSHEET_ID:
        return 0
    call_ids = {r.get("Call") for r in integrations.read_rows(config.CALL_LOG_TAB) if r.get("Phone") == phone}
    n = integrations.delete_rows_where(config.CALL_LOG_TAB, lambda r: r.get("Phone") != phone)
    n += integrations.delete_rows_where("Sessions", lambda r: r.get("Phone") != phone)
    n += integrations.delete_rows_where("Feedback", lambda r: r.get("Phone") != phone)
    n += integrations.delete_rows_where("Quality", lambda r: r.get("Call") not in call_ids)
    return n


async def my_data_delete(request: web.Request) -> web.Response:
    phone = auth.verified_phone(request)
    if not phone:
        return _error("Please verify your number first.", 401, needs_verification=True)
    result = await asyncio.to_thread(store.delete_user_data, phone)
    result["sheet_rows_deleted"] = await asyncio.to_thread(_erase_sheet_rows, phone)
    obs.log("data_erased", "user data erased on request", phone_last4=phone[-4:], **result)
    resp = web.json_response({"ok": True, **result})
    resp.del_cookie(auth.COOKIE, path="/")
    return resp


# ---------- feedback ----------

FEEDBACK_ISSUES = {
    "no_call": "I didn't receive the call",
    "call_quality": "The call dropped or the audio was poor",
    "understanding": "Ava didn't understand me well",
    "not_my_question": "Ava didn't answer what I asked",
    "too_basic": "The advice was too basic for me",
    "too_advanced": "The advice was too advanced for me",
    "no_email": "I didn't get the summary email",
    "email_not_helpful": "The email was poor or not helpful",
    "website": "Problem with the website",
}
EXPECTATIONS = {"below": "Below what I expected", "met": "About what I expected", "above": "Better than I expected"}


def _feedback_alert(entry: dict) -> None:
    """Email the admin about a low rating or a missed call, so it gets a quick reply."""
    lines = [f"Rating: {entry.get('rating') or 'none'}", f"Issues: {', '.join(entry['issue_labels']) or 'none'}",
             f"Expectation: {EXPECTATIONS.get(entry.get('expectation'), 'not given')}",
             f"Number: {'+' + entry['phone'] if entry.get('phone') else 'not verified'}",
             f"Contact given: {entry.get('contact') or 'none'}", f"Call: {entry.get('call') or 'none'}",
             "", entry.get("comment") or "(no comment)", "", f"All feedback: {config.SITE_URL}/admin"]
    try:
        integrations.send_email(config.ADMIN_EMAIL, "Ava feedback needs a look", "\n".join(lines))
    except Exception as e:
        obs.log("feedback_alert_failed", repr(e), severity="WARNING")


async def submit_feedback(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _error("Please send the form again.")
    try:
        rating = int(body.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    rating = rating if 1 <= rating <= 5 else 0
    issues = [k for k in dict.fromkeys(body.get("issues") or []) if k in FEEDBACK_ISSUES]
    expectation = body.get("expectation") if body.get("expectation") in EXPECTATIONS else ""
    comment = _clean_text(body.get("comment"), 2000)
    if not (rating or issues or comment):
        return _error("Please pick a star rating, tick an issue, or write a few words.")

    # Link it to a number only when we know it: this browser's verified number,
    # else the number of the call it is about.
    call = str(body.get("call", ""))[:16]
    call = call if call.isalnum() else ""
    phone = auth.verified_phone(request)
    if not phone and call:
        phone = ((await asyncio.to_thread(store.load, call)) or {}).get("phone", "")
    entry = {"rating": rating, "expectation": expectation, "issues": issues,
             "issue_labels": [FEEDBACK_ISSUES[k] for k in issues], "comment": comment,
             "contact": "" if phone else _clean_text(body.get("contact"), 120),
             "call": call, "phone": phone, "source": _clean_text(body.get("source"), 20) or "web"}
    try:
        entry = await asyncio.to_thread(store.save_feedback, entry, _client_ip(request))
    except store.RateLimited as e:
        return _error(str(e), 429)
    obs.log("feedback", f"feedback {rating or '-'}★ {','.join(issues)}", rating=rating, issues=issues,
            expectation=expectation, call_id=call, phone_last4=phone[-4:] if phone else "")
    if config.SPREADSHEET_ID:
        await asyncio.to_thread(_step_safe, integrations.append_row, "Feedback",
                                ["Timestamp", "Feedback", "Phone", "Call", "Rating", "Expectation",
                                 "Issues", "Comment", "Contact", "Source"],
                                [datetime.fromtimestamp(entry["at"], store.IST).strftime("%Y-%m-%d %H:%M:%S"),
                                 entry["id"], phone, call, rating or "", expectation,
                                 " | ".join(entry["issue_labels"]), comment, entry["contact"], entry["source"]])
    if (rating and rating <= 2) or "no_call" in issues:
        asyncio.get_running_loop().run_in_executor(None, _feedback_alert, entry)
    return web.json_response({"ok": True})


def _step_safe(fn, *args) -> None:
    try:
        fn(*args)
    except Exception as e:
        obs.log("sheet_write_failed", repr(e), severity="WARNING")


# ---------- website analytics ----------

_VISIT_TIMES: dict = {}  # IP -> recent page-view times, in memory only: a flood guard


async def visit(request: web.Request) -> web.Response:
    """A page view from static/visit.js. Always 204: analytics never gets in a visitor's way."""
    done = web.Response(status=204)
    if (request.content_length or 0) > 2000:
        return done
    try:
        body = await request.json()
    except ValueError:
        return done
    if not isinstance(body, dict) or admin.is_admin(auth.verified_phone(request)):
        return done  # the admin's own visits aren't counted
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _VISIT_TIMES.get(ip, []) if now - t < 60]
    if len(recent) >= 30:
        return done
    if len(_VISIT_TIMES) > 5000:
        _VISIT_TIMES.clear()
    _VISIT_TIMES[ip] = recent + [now]
    try:
        await asyncio.to_thread(analytics.record, body, request.headers.get("User-Agent", ""),
                                request.headers, _own_host(request))
    except Exception as e:
        obs.log("visit_failed", f"page view not counted: {e!r}", severity="WARNING")
    return done


# ---------- admin ----------

def _admin_phone(request: web.Request) -> str:
    phone = auth.verified_phone(request)
    return phone if admin.is_admin(phone) else ""


async def admin_overview(request: web.Request) -> web.Response:
    who = _admin_phone(request)
    if not who:
        return _error("Admins only.", 403)
    data = await asyncio.to_thread(admin.overview)
    obs.log("admin_view", "admin opened the overview", admin_last4=who[-4:])
    return web.json_response({**data, "issue_labels": FEEDBACK_ISSUES, "expectations": EXPECTATIONS,
                              "heard_from_labels": attribution.HEARD_FROM})


async def admin_analytics(request: web.Request) -> web.Response:
    if not _admin_phone(request):
        return _error("Admins only.", 403)
    days = request.query.get("days", "30")
    days = int(days) if days in ("7", "30", "90") else 30
    return web.json_response(await asyncio.to_thread(analytics.report, days))


async def admin_user(request: web.Request) -> web.Response:
    who = _admin_phone(request)
    if not who:
        return _error("Admins only.", 403)
    phone = _indian_mobile(request.match_info["phone"])
    data = await asyncio.to_thread(admin.user_detail, phone) if phone else {}
    if not data:
        return _error("No such user.", 404)
    # Every look at a user's record is logged (DPDP accountability).
    obs.log("admin_view", "admin opened a user record", admin_last4=who[-4:], phone_last4=phone[-4:],
            content_shown=data["review_allowed"])
    return web.json_response(data)


# ---------- scheduled jobs ----------

def _scheduler_ok(request: web.Request) -> bool:
    """Only Cloud Scheduler's service account (OIDC token) may run jobs."""
    import google.auth.transport.requests
    from google.oauth2 import id_token as gid
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    try:
        claims = gid.verify_oauth2_token(token, google.auth.transport.requests.Request(),
                                         audience=config.PUBLIC_URL)
        return claims.get("email") == config.SCHEDULER_SA and claims.get("email_verified")
    except Exception:
        return False


def _retention_job() -> dict:
    result = store.retention_cleanup()
    if config.SPREADSHEET_ID:
        cutoff = time.time() - config.RETENTION_DAYS * 86400
        old = lambda r, col: quality._ts(r.get(col, "")) and quality._ts(r.get(col, "")) < cutoff
        result["sheet_rows_deleted"] = sum([
            integrations.delete_rows_where(config.CALL_LOG_TAB, lambda r: not old(r, "Start")),
            integrations.delete_rows_where("Sessions", lambda r: not old(r, "Timestamp")),
            integrations.delete_rows_where("Quality", lambda r: not old(r, "Timestamp"))])
    return result


async def cron(request: web.Request) -> web.Response:
    if not _scheduler_ok(request):
        return web.Response(status=403)
    job = request.match_info["job"]
    if job == "hourly":
        await asyncio.to_thread(check_balances)
        result = {"spend_today_inr": await asyncio.to_thread(store.spend_today)}
    elif job == "daily":
        result = await asyncio.to_thread(_retention_job)
    elif job == "weekly":
        result = await asyncio.to_thread(quality.weekly_review)
    else:
        return web.Response(status=404)
    obs.log("cron_done", f"{job} job done", job=job, result=result)
    return web.json_response(result)


async def health(request: web.Request) -> web.Response:
    return web.json_response({
        "status": "ok",
        "agent": config.AGENT.get("name"),
        "model": config.AGENT.get("model"),
        "gemini_key_set": bool(config.GEMINI_API_KEY),
        "vobiz_set": bool(config.VOBIZ_AUTH_ID and config.VOBIZ_AUTH_TOKEN and config.VOBIZ_FROM_NUMBER),
        "sessions_bucket_set": bool(config.SESSIONS_BUCKET),
        "sheet_set": bool(config.SPREADSHEET_ID),
        "email_set": bool(config.GMAIL_USER and config.GMAIL_APP_PASSWORD),
        "otp_set": bool(config.SESSION_SECRET and config.VOBIZ_AUTH_ID and config.VOBIZ_FROM_NUMBER),
        "payments_set": payments.enabled(),
        "whatsapp_set": bool(wa.enabled()),
    })


@web.middleware
async def api_errors(request: web.Request, handler):
    """An unexpected failure in the API: log it in full, answer with JSON the page can show."""
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except Exception:
        if not request.path.startswith("/api/"):
            raise
        obs.log("api_error", f"{request.method} {request.path} failed:\n{traceback.format_exc()}", severity="ERROR")
        if not config.SESSIONS_BUCKET:
            return _error("This copy of the site isn't connected to its storage (SESSIONS_BUCKET is not set), "
                          "so it can't verify numbers or place calls. Use the live site, or fill in .env.", 503)
        return _error("Something went wrong on our side. Please try again in a minute.", 500)


@web.middleware
async def security_headers(request: web.Request, handler):
    resp = await handler(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    # Pages, CSS and JS: always revalidate (cheap 304s via ETag), so a deploy shows up at
    # once instead of a new page running on a cached old stylesheet or script.
    if request.method == "GET" and not request.path.startswith(("/api/", "/internal/")):
        resp.headers.setdefault("Cache-Control", "no-cache")
    return resp


def make_app() -> web.Application:
    app = web.Application(client_max_size=config.MAX_RESUME_BYTES + 64 * 1024,
                          middlewares=[security_headers, api_errors])
    app.router.add_get("/", _page("index.html"))
    app.router.add_get("/privacy", _page("privacy.html"))
    app.router.add_get("/terms", _page("terms.html"))
    app.router.add_get("/my-data", _page("my-data.html"))
    app.router.add_get("/feedback", _page("feedback.html"))
    app.router.add_get("/admin", _page("admin.html"))
    app.router.add_get("/api/config", public_config)
    app.router.add_get("/api/session", session)
    app.router.add_post("/api/verify", verify)
    app.router.add_post("/api/otp/send", otp_send)
    app.router.add_post("/api/otp/verify", otp_verify)
    app.router.add_post("/otp/answer", otp_answer)
    app.router.add_post("/otp/hangup", otp_hangup)
    app.router.add_post("/api/logout", logout)
    app.router.add_post("/api/resume/parse", parse_resume)
    app.router.add_post("/api/jd/parse", parse_job_description)
    app.router.add_post("/api/call", request_call)
    app.router.add_post("/api/schedule/cancel", cancel_schedule)
    app.router.add_post("/internal/scheduled/{id}", run_booking)
    app.router.add_get("/api/call/{sid}", call_status)
    app.router.add_post("/api/pay/order", pay_order)
    app.router.add_post("/api/pay/verify", pay_verify)
    app.router.add_post("/api/razorpay/webhook", razorpay_webhook)
    app.router.add_get("/api/my-data", my_data)
    app.router.add_post("/api/my-data/delete", my_data_delete)
    app.router.add_post("/api/feedback", submit_feedback)
    app.router.add_get("/api/admin/overview", admin_overview)
    app.router.add_get("/api/admin/user/{phone}", admin_user)
    app.router.add_get("/api/admin/analytics", admin_analytics)
    app.router.add_post("/api/visit", visit)
    app.router.add_post("/answer", answer)
    app.router.add_post("/hangup", hangup)
    app.router.add_get("/stream", call_handler)
    app.router.add_post("/internal/cron/{job}", cron)
    app.router.add_get("/health", health)
    app.router.add_static("/static", STATIC)
    return app


if __name__ == "__main__":
    obs.log("startup", f"{config.AGENT.get('name')} listening on :{config.PORT}")
    web.run_app(make_app(), port=config.PORT, print=None)
