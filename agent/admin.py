"""Data for the admin panel (/admin). All blocking.

Who may look: numbers in config.ADMIN_PHONES, after the usual voice-code sign-in.
What they see: everyone's contact details and call dates, which running the
service needs. A user's resume, summaries and transcripts only when that user
ticked "let the team review my resume and calls" (profile["allow_review"]).
"""
import time

from agent import config, store


def is_admin(phone: str) -> bool:
    return bool(phone) and phone in config.ADMIN_PHONES


def _user_row(phone: str, profile: dict, otp: dict) -> dict:
    calls = profile.get("calls", [])
    source = otp.get("source") or profile.get("source") or {}
    return {
        "phone": phone, "name": profile.get("name", ""), "email": profile.get("email", ""),
        "verified_at": otp.get("first_verified_at") or otp.get("verified_at") or profile.get("verified_at"),
        "source": source.get("source") or "unknown", "campaign": source.get("campaign", ""),
        "city": ", ".join(p for p in (source.get("city"), source.get("region"), source.get("country")) if p)
                if source.get("city") else source.get("country", ""),
        "heard_from": profile.get("heard_from", ""),
        "interviews": sum(1 for c in calls if c.get("mode") == "interview"),
        "last_active": profile.get("last_active"),
        "calls": len(calls), "summaries": sum(1 for c in calls if c.get("summary")),
        "last_call": calls[-1].get("date", "") if calls else "",
        "allow_review": bool(profile.get("allow_review")),
        "has_resume": bool(profile.get("resume_doc") or profile.get("resume")),
        "resume_filename": profile.get("resume_filename", ""),
    }


def overview() -> dict:
    """Counts, every known user, and all feedback."""
    profiles = {p["phone"]: p for p in (store.get_json(x) for x in store._list("profiles/"))
                if p and p.get("phone")}
    verified = {}
    for path in store._list("otp/"):
        rec = store.get_json(path) or {}
        if rec.get("verified_at"):
            verified[path.split("/")[-1].removesuffix(".json")] = rec
    users = [_user_row(ph, profiles.get(ph, {}), verified.get(ph, {}))
             for ph in set(profiles) | set(verified)]
    users.sort(key=lambda u: u["last_active"] or u["verified_at"] or 0, reverse=True)

    feedback = store.list_feedback()
    names = {ph: p.get("name", "") for ph, p in profiles.items()}
    for f in feedback:
        f["name"] = names.get(f.get("phone", ""), "")
    rated = [f["rating"] for f in feedback if f.get("rating")]
    week_ago = time.time() - 7 * 86400
    all_calls = [c for p in profiles.values() for c in p.get("calls", [])]
    return {
        "counts": {
            "signed_in": len(users),
            "requested_a_call": len(profiles),
            "calls": len(all_calls),
            "calls_7d": sum(1 for c in all_calls if c.get("ended_at", 0) >= week_ago),
            "summaries": sum(1 for c in all_calls if c.get("summary")),
            "review_allowed": sum(1 for p in profiles.values() if p.get("allow_review")),
            "feedback": len(feedback),
            "avg_rating": round(sum(rated) / len(rated), 1) if rated else None,
        },
        "users": users,
        "by_source": _by_source(users),
        "feedback": feedback,
    }


def _by_source(users: list) -> list:
    """Signups per channel, and how many of them went on to a call."""
    table = {}
    for u in users:
        row = table.setdefault(u["source"], {"source": u["source"], "signups": 0, "called": 0, "calls": 0})
        row["signups"] += 1
        row["called"] += 1 if u["calls"] else 0
        row["calls"] += u["calls"]
    return sorted(table.values(), key=lambda r: r["signups"], reverse=True)


def user_detail(phone: str) -> dict:
    """One user's record. Resume, summaries and transcripts only with their permission."""
    profile = store.load_profile(phone)
    otp = store.get_json(f"otp/{phone}.json") or {}
    if not profile and not otp.get("verified_at"):
        return {}
    row = _user_row(phone, profile, otp)
    allowed = row["allow_review"]
    calls = []
    for c in profile.get("calls", []):
        call = {"date": c.get("date", ""), "duration": c.get("duration", 0), "ended": c.get("ended", ""),
                "summary_saved": bool(c.get("summary")), "mode": c.get("mode", "coaching")}
        if allowed:
            call.update(role=(c.get("interview") or {}).get("role", ""),
                        summary=c.get("summary") or {}, transcript=c.get("transcript", ""),
                        resources_sent=c.get("resources_sent", []))
        calls.append(call)
    return {
        **row, "review_allowed": allowed,
        "background": profile.get("resume", "") if allowed else "",
        "calls_detail": calls,
        "feedback": [f for f in store.list_feedback() if f.get("phone") == phone],
    }
