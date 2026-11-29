"""Where a signup came from: first-touch UTM tags, referral link and referring site.

The browser keeps what it saw on the first visit (static/attribution.js) and sends
it with the verification and the call request. Everything here is untrusted input:
values are cut down to a short, safe alphabet before they are stored, and the
source is reduced to one label so the admin panel can count signups by channel.
"""
import re
from urllib.parse import urlsplit

_SAFE = re.compile(r"[^a-z0-9._-]+")
REFERRAL_CODE = re.compile(r"^[a-z2-7]{8}$")

# Referring site → channel, for visits without UTM tags. Matched on whole domain
# suffixes, so "dropbox.com" never counts as "x.com".
_DOMAINS = {
    "linkedin.com": "linkedin", "lnkd.in": "linkedin", "whatsapp.com": "whatsapp", "wa.me": "whatsapp",
    "instagram.com": "instagram", "facebook.com": "facebook", "fb.com": "facebook", "t.co": "twitter",
    "twitter.com": "twitter", "x.com": "twitter", "youtube.com": "youtube", "youtu.be": "youtube",
    "reddit.com": "reddit", "bing.com": "bing", "t.me": "telegram", "telegram.org": "telegram",
}


def _channel(host: str) -> str:
    if not host:
        return "direct"
    for domain, channel in _DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return channel
    if "google" in host.split("."):  # google.com, google.co.in, www.google.com
        return "google"
    return host


# "How did you hear about us?" answers offered on the form.
HEARD_FROM = {
    "linkedin": "LinkedIn", "friend": "A friend or colleague", "whatsapp": "WhatsApp group",
    "college": "College or placement cell", "instagram": "Instagram", "youtube": "YouTube",
    "reddit": "Reddit", "search": "Google search", "other": "Other",
}


def _token(value, limit: int = 60) -> str:
    return _SAFE.sub("-", str(value or "").strip().lower())[:limit].strip("-")


def _host(url) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "")[:80].lower()
    except ValueError:
        return ""


def referral_code(value) -> str:
    code = str(value or "").strip().lower()
    return code if REFERRAL_CODE.match(code) else ""


def normalize(raw, own_host: str = "") -> dict:
    """Clean first-touch data from the browser into {source, medium, campaign, ref,
    referrer, landing}. `source` is always set: a UTM source, "referral", a channel
    guessed from the referring site, or "direct"."""
    raw = raw if isinstance(raw, dict) else {}
    referrer = _host(raw.get("referrer"))
    own_host = own_host.split(":")[0].lower()
    if referrer and own_host and (referrer == own_host or referrer.endswith("." + own_host)):
        referrer = ""  # moving between our own pages isn't a source
    ref = referral_code(raw.get("ref"))
    source = _token(raw.get("utm_source"), 40)
    if not source:
        source = "referral" if ref else _channel(referrer)
    landing = str(raw.get("landing") or "")[:120]
    return {
        "source": source[:40], "medium": _token(raw.get("utm_medium"), 40),
        "campaign": _token(raw.get("utm_campaign")), "ref": ref, "referrer": referrer,
        "landing": landing if landing.startswith("/") else "",
    }


def heard_from(value) -> str:
    value = str(value or "").strip()
    return value if value in HEARD_FROM else ""
