"""Calls booked for later. All blocking.

People often find the site when they can't talk (at work, commuting), so they can
book Ava for a time that suits them. A booking is a record plus a Cloud Tasks task
that POSTs /internal/scheduled/<id> at that time, signed with the scheduler
service account's OIDC token (the same identity the cron jobs use). The task wakes
the service only when it is due; nothing polls.

  schedules/<id>.json   phone, mode, interview, job description, time, status
  profile["scheduled"]  {"id", "at", "mode"} of the one upcoming booking per number

A booking is "scheduled" until its task fires, then "calling" while the call is
placed; the handler claims it first, so a repeated task delivery never rings twice.
Finished, missed and cancelled bookings are deleted (the logs keep the history), so
a late duplicate delivery finds nothing and does nothing.
"""
import secrets
import time
from datetime import datetime, timedelta, timezone

from agent import config, obs, store

IST = timezone(timedelta(hours=5, minutes=30))
MIN_LEAD_SECS = 10 * 60          # far enough ahead to be worth booking
MAX_AHEAD_DAYS = 7
CALL_HOURS = (8, 22)             # IST: first call at 8:00, last start before 22:00
LATE_GRACE_SECS = 30 * 60        # a delivery later than this is not placed: a surprise call is worse
API = "https://cloudtasks.googleapis.com/v2"


def enabled() -> bool:
    return bool(config.TASKS_QUEUE and config.PUBLIC_URL)


def label(at: float) -> str:
    """'Tue 3 Dec, 8:00 pm' in IST."""
    t = datetime.fromtimestamp(at, IST)
    return f"{t:%a} {t.day} {t:%b}, {t.hour % 12 or 12}:{t:%M} {'am' if t.hour < 12 else 'pm'}"


def problem(at: float, now: float | None = None) -> str:
    """Why this time can't be booked, or ""."""
    now = time.time() if now is None else now
    if at < now + MIN_LEAD_SECS:
        return "Please pick a time at least 10 minutes from now, or choose 'Call me now'."
    if at > now + MAX_AHEAD_DAYS * 86400:
        return f"Please pick a time within the next {MAX_AHEAD_DAYS} days."
    hour = datetime.fromtimestamp(at, IST).hour
    if not CALL_HOURS[0] <= hour < CALL_HOURS[1]:
        return "Ava calls between 8 am and 10 pm. Please pick a time in that window."
    return ""


# ---------- Cloud Tasks ----------

def _session():
    from google.auth.transport.requests import AuthorizedSession
    from agent.integrations import google_credentials
    creds, _ = google_credentials(["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


def _queue() -> str:
    return f"projects/{config.GCP_PROJECT}/locations/{config.TASKS_LOCATION}/queues/{config.TASKS_QUEUE}"


def _enqueue(booking_id: str, at: float) -> str:
    """Create the task that fires at `at`; returns its name."""
    body = {"task": {
        "scheduleTime": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "httpRequest": {
            "httpMethod": "POST", "url": f"{config.PUBLIC_URL}/internal/scheduled/{booking_id}",
            "oidcToken": {"serviceAccountEmail": config.SCHEDULER_SA, "audience": config.PUBLIC_URL}}}}
    r = _session().post(f"{API}/{_queue()}/tasks", json=body, timeout=20)
    r.raise_for_status()
    return r.json().get("name", "")


def _delete_task(name: str) -> None:
    """Best effort: the handler ignores cancelled bookings anyway."""
    if not name:
        return
    try:
        _session().delete(f"{API}/{name}", timeout=20)
    except Exception as e:
        obs.log("schedule_task_delete_failed", repr(e), severity="WARNING")


# ---------- bookings ----------

def _path(booking_id: str) -> str:
    return f"schedules/{booking_id}.json"


def load(booking_id: str):
    return store.get_json(_path(booking_id)) if booking_id.isalnum() else None


def active(profile: dict):
    """The upcoming booking shown on the page, if any."""
    s = profile.get("scheduled") or {}
    return s if s.get("at", 0) > time.time() - LATE_GRACE_SECS else None


def _set_status(rec: dict, status: str, **fields) -> dict:
    rec.update(status=status, updated=time.time(), **fields)
    store.put_json(_path(rec["id"]), rec)
    return rec


def _close(rec: dict, status: str) -> None:
    """A booking is over: forget it and take it off the profile."""
    store._delete(_path(rec["id"]))
    _clear_profile(rec["phone"], rec["id"])
    obs.log("schedule_closed", f"booking {status}", booking=rec["id"], status=status,
            phone_last4=rec["phone"][-4:], mode=rec.get("mode"))


def _clear_profile(phone: str, booking_id: str) -> None:
    profile = store.load_profile(phone)
    if (profile.get("scheduled") or {}).get("id") == booking_id:
        profile.pop("scheduled", None)
        store.save_profile(profile)


def book(phone: str, at: float, mode: str, interview: dict, job_description: str, no_background: bool) -> dict:
    """Book a call; replaces this number's previous booking. The profile must already be saved."""
    cancel(phone)
    rec = {"id": secrets.token_hex(8), "phone": phone, "at": at, "mode": mode, "interview": interview,
           "job_description": job_description, "no_background": no_background,
           "created": time.time(), "status": "scheduled", "task": ""}
    store.put_json(_path(rec["id"]), rec)
    try:
        rec["task"] = _enqueue(rec["id"], at)
    except Exception:
        store._delete(_path(rec["id"]))
        raise
    store.put_json(_path(rec["id"]), rec)
    profile = store.load_profile(phone)
    profile["scheduled"] = {"id": rec["id"], "at": at, "mode": mode}
    store.save_profile(profile)
    return rec


def cancel(phone: str) -> bool:
    """Cancel this number's upcoming booking. True if there was one."""
    profile = store.load_profile(phone)
    upcoming = profile.get("scheduled") or {}
    if not upcoming.get("id"):
        return False
    rec = load(upcoming["id"])
    profile.pop("scheduled", None)
    store.save_profile(profile)
    if rec and rec.get("status") == "scheduled":
        store._delete(_path(rec["id"]))
        _delete_task(rec.get("task", ""))
        obs.log("schedule_closed", "booking cancelled", booking=rec["id"], status="cancelled",
                phone_last4=phone[-4:])
    return bool(rec)


def claim(booking_id: str, now: float | None = None):
    """Take a due booking for placing: (record, None), or (record or None, reason it won't be placed)."""
    now = time.time() if now is None else now
    rec = load(booking_id)
    if not rec:
        return None, "unknown"
    if rec.get("status") != "scheduled":
        return rec, f"already {rec.get('status')}"
    if now > rec["at"] + LATE_GRACE_SECS:
        _close(rec, "missed")
        return rec, "too late"
    return _set_status(rec, "calling"), None


def finish(rec: dict, status: str) -> None:
    _close(rec, status)
