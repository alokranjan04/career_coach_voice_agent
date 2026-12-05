"""Private website analytics: how many people visit, from where, and how they found us.

The browser (static/visit.js) reports each page view: the page, how this visit
arrived (UTM tags or referring site) and whether it's the first visit today. Google's
load balancer adds the visitor's approximate country, state and city as request
headers (X-Client-Country / -Region / -City, set on the backend service). Only
counts per IST day are stored, in visits/<YYYY-MM-DD>.json: no IP address, no
cookie, no visitor ID, so nothing here is personal data. Bots and the admin's own
visits are not counted.
"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from agent import attribution, store

BOTS = re.compile(r"bot|crawl|spider|slurp|preview|facebookexternalhit|whatsapp|curl|wget|python|go-http|"
                  r"headless|lighthouse|monitor|scan", re.I)
PAGES = {"/", "/privacy", "/terms", "/my-data", "/feedback"}
DIMENSIONS = ("pages", "sources", "countries", "cities", "devices", "hours")
MAX_KEYS = 60  # distinct values kept per dimension per day; the rest count as "(other)"
_PLACE = re.compile(r"[^\w .'-]+", re.UNICODE)


def device(user_agent: str) -> str:
    if re.search(r"iPad|Tablet", user_agent, re.I):
        return "Tablet"
    return "Mobile" if re.search(r"Mobi|Android|iPhone", user_agent, re.I) else "Desktop"


def place(headers) -> dict:
    """Approximate location from the load balancer's headers ("" when unknown)."""
    def clean(name, limit):
        value = _PLACE.sub("", headers.get(name, "")).strip()[:limit]
        return "" if value.lower() in ("", "null", "unknown") else value
    country = clean("X-Client-Country", 2).upper()
    region = clean("X-Client-Region", 10).upper()
    if country and region.startswith(country):
        region = region[len(country):]  # "INDL" → "DL"
    return {"country": country, "region": region, "city": clean("X-Client-City", 60)}


def city_label(where: dict) -> str:
    if not where["city"]:
        return ""
    return ", ".join(p for p in (where["city"], where["region"], where["country"]) if p)


def _bump(counter: dict, key: str) -> None:
    if key not in counter and len(counter) >= MAX_KEYS:
        key = "(other)"
    counter[key] = counter.get(key, 0) + 1


def _empty() -> dict:
    return {"views": 0, "visitors": 0, "returning": 0, **{d: {} for d in DIMENSIONS}}


def record(body: dict, user_agent: str, headers, own_host: str = "") -> bool:
    """Count one page view. False if it isn't counted (bot, unknown page)."""
    if not user_agent or BOTS.search(user_agent):
        return False
    path = str(body.get("path", "")).split("?")[0][:40].rstrip("/") or "/"
    if path not in PAGES:
        return False
    source = attribution.normalize({k: body.get(k) for k in ("utm_source", "utm_medium", "utm_campaign",
                                                             "ref", "referrer")}, own_host)["source"]
    where = place(headers)
    first_today, returning = bool(body.get("first_today")), bool(body.get("returning"))
    now = datetime.now(store.IST)

    def change(day):
        day = day or _empty()
        day["views"] += 1
        if first_today:
            day["visitors"] += 1
            day["returning"] += int(returning)
            # Places, sources and devices count people (first view of the day), not page loads.
            _bump(day["sources"], source)
            _bump(day["countries"], where["country"] or "Unknown")
            _bump(day["cities"], city_label(where) or "Unknown")
            _bump(day["devices"], device(user_agent))
            _bump(day["hours"], f"{now.hour:02d}")
        _bump(day["pages"], path)
        return day
    store.update_json(f"visits/{now:%Y-%m-%d}.json", change)
    return True


def report(days: int = 30) -> dict:
    """Totals, one row per day (oldest first) and each breakdown, over the last `days` IST days."""
    today = datetime.now(store.IST).date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        loaded = list(pool.map(lambda d: store.get_json(f"visits/{d}.json") or _empty(), dates))
    out = {"days": [], "views": 0, "visitors": 0, "returning": 0, **{d: {} for d in DIMENSIONS}}
    for date, day in zip(dates, loaded):
        out["days"].append({"date": date, "views": day.get("views", 0), "visitors": day.get("visitors", 0)})
        for k in ("views", "visitors", "returning"):
            out[k] += day.get(k, 0)
        for dim in DIMENSIONS:
            for key, n in (day.get(dim) or {}).items():
                out[dim][key] = out[dim].get(key, 0) + n
    for dim in DIMENSIONS:
        ordered = sorted(out[dim].items(), key=lambda kv: (kv[0] if dim == "hours" else -kv[1], kv[0]))
        out[dim] = [{"key": k, "count": n} for k, n in ordered]
    return out
