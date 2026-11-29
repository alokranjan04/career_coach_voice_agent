"""After the call: research shareable resources for the user's goal with Gemini +
Google Search, and keep only links that are real.

Spoken links are useless on a phone call, so resources go in the summary email.
The model's own URLs are never trusted on their own:
- a link is kept if it came from the search results (grounding sources or
  grounding redirect links, resolved to the real page);
- a YouTube link is also kept if YouTube confirms the video exists;
- a person is kept only if the search results support their name. If their exact
  profile URL isn't confirmed, they get a LinkedIn search link for name + company,
  which always resolves to the right person.
Tracking parameters (utm_* etc.) are stripped. All blocking.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit, urlunsplit

import requests

from agent import config, obs

API ="https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
REDIRECT_HOST = "vertexaisearch.cloud.google.com"

CLIENT = """You are a senior career coach preparing follow-up resources for a client after a coaching call.
Use Google Search. Only give URLs that appeared in your search results; never construct or guess a URL.

CLIENT
What they asked for on this call: {ask}
The coach's answer on the call: {answer}
Current situation: {situation}
Goal agreed on the call: {goal}
Target role: {target_role}
Skill gaps: {gaps}
Obstacles: {obstacles}
Agreed next steps: {next_steps}
Resume excerpt: {resume}
Job description they're targeting (may be "none"): {job_description}

Focus first on what they asked for on this call and the coach's answer: resources that help them act on
that answer (e.g. build the projects the coach suggested) come before resources for the general goal.
"""

TASKS = {
    "watch": """FIND 2 to 4 YouTube videos (talks, tutorials or interviews by credible practitioners) and 0 to 2 practical articles
that directly help this client act on the coach's answer to today's ask, then reach the goal or close a skill gap. Prefer recent ones.
Return ONLY JSON: {{"videos":[{{"title":"","url":"","why":""}}],"reading":[{{"title":"","url":"","why":""}}]}}
"why" is one sentence tying the item to THIS client's ask, the coach's answer, or their goal or gap.""",
    "learning": """FIND courses, certifications, executive programmes or degrees ONLY if a skill gap above clearly needs one (0 to 3 items).
Prefer universities, IIM/IIT/ISB executive programmes, Coursera, edX, or official vendor certifications, available to someone in India.
If nothing is clearly needed, return an empty list. Never suggest a course just to have one.
Return ONLY JSON: {{"learning":[{{"title":"","provider":"","url":"","why":""}}]}}
"why" names the exact gap it closes.""",
    "people": """FIND 3 to 5 real senior people who already hold the client's target role (or one level above), ideally in India and in the
client's industry or at companies the client would target. Search LinkedIn and company or news pages.
Return ONLY JSON: {{"people":[{{"name":"","headline":"","company":"","url":"","why":"","connect_note":""}}]}}
"url" is their public LinkedIn profile (linkedin.com/in/...) if you found it, else "".
"why" says what the client can learn from this person. "connect_note" is a LinkedIn connection note under 280
characters the client could send, specific to that person and the client's goal; it asks one thoughtful question, never for a job.""",
}

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|ref_|trk|si$|feature$)")


def _clean(url: str) -> str:
    """Drop tracking parameters, keep functional ones (e.g. YouTube's v)."""
    parts = urlsplit(url.strip())
    query = {k: v for k, v in parse_qs(parts.query).items() if not _TRACKING.match(k)}
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), ""))


def _norm(url: str) -> str:
    """Comparable form: https, no www/in./m., no query or fragment, no trailing slash."""
    parts = urlsplit(url.strip())
    host = parts.netloc.lower()
    for prefix in ("www.", "in.", "m."):
        host = host.removeprefix(prefix)
    return urlunsplit(("https", host, parts.path.rstrip("/"), "", "")).lower()


def _resolve(uri: str) -> str:
    """Real URL behind a grounding redirect link ("" if it can't be resolved)."""
    try:
        r = requests.head(uri, allow_redirects=False, timeout=8)
        return r.headers.get("Location", "")
    except requests.RequestException:
        return ""


def _youtube_exists(url: str) -> bool:
    m = re.search(r"(?:youtube\.com/watch\?(?:.*&)?v=|youtu\.be/|youtube\.com/shorts/)([\w-]{11})", url)
    if not m:
        return False
    r = requests.get("https://www.youtube.com/oembed", timeout=8,
                     params={"url": f"https://www.youtube.com/watch?v={m.group(1)}", "format": "json"})
    return r.status_code == 200


def _parse_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        return {}


def _grounded(prompt: str, usage, timeout: int = 150) -> dict:
    """One Gemini request with Google Search; records tokens and searches in usage."""
    r = requests.post(API.format(model=config.RESEARCH_MODEL), timeout=timeout,
                      headers={"x-goog-api-key": config.GEMINI_API_KEY},
                      json={"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                            "tools": [{"google_search": {}}]})
    r.raise_for_status()
    data = r.json()
    candidate = data["candidates"][0]
    if usage is not None:
        queries = candidate.get("groundingMetadata", {}).get("webSearchQueries", [])
        usage.add_flash(data.get("usageMetadata", {}), searches=len(queries))
    return candidate


def _search(task: str, context: str, usage=None) -> tuple:
    """One grounded request → (parsed JSON, resolved source URLs, supported text)."""
    return _grounded_json(context + "\n" + TASKS[task], usage)


def _grounded_json(prompt: str, usage=None) -> tuple:
    candidate = _grounded(prompt, usage)
    text = "".join(p.get("text", "") for p in candidate.get("content", {}).get("parts", []))
    gm = candidate.get("groundingMetadata", {})
    sources = {_norm(u) for u in (_resolve(c.get("web", {}).get("uri", ""))
                                  for c in gm.get("groundingChunks", [])) if u}
    supported = " ".join(s.get("segment", {}).get("text", "") for s in gm.get("groundingSupports", []))
    supported += " " + " ".join(c.get("web", {}).get("title", "") for c in gm.get("groundingChunks", []))
    return _parse_json(text), sources, supported.lower()


# Plain-language question on purpose: asked for JSON only, the model tends to
# answer from memory without searching, which leaves nothing to verify against.
VERIFY_PERSON = """Search the web to find out: is {name} currently (or very recently) {headline} at {company}?
Answer in two or three plain sentences saying what the search results show, and where.
Then end with exactly three lines:
VERDICT: yes or no
TITLE: their current title according to the search results
LINKEDIN: their linkedin.com/in/ profile URL if it appeared in the search results, else none"""


def _verify_person(p: dict, usage=None):
    """Confirm a suggested person with their own grounded search. The bulk people
    search sometimes answers from memory without search sources, so every person
    needs this check. Returns the person with a usable URL, or None."""
    name = str(p.get("name", "")).strip()
    if not name:
        return None
    candidate = _grounded(VERIFY_PERSON.format(name=name, headline=p.get("headline", ""),
                                               company=p.get("company", "")), usage, timeout=90)
    chunks = candidate.get("groundingMetadata", {}).get("groundingChunks", [])
    text = "".join(x.get("text", "") for x in candidate.get("content", {}).get("parts", []))
    field = lambda key: (re.findall(rf"^\W*{key}:\s*(.+?)\s*$", text, re.M | re.I) or [""])[-1]
    if not chunks or not field("VERDICT").lower().startswith("yes"):
        return None  # no search evidence: don't risk sending a made-up person
    sources = {_norm(u) for u in (_resolve(c.get("web", {}).get("uri", "")) for c in chunks) if u}
    linkedin = re.search(r"https?://\S*linkedin\.com/in/[\w%-]+", field("LINKEDIN"))
    url = ""
    for candidate_url in (linkedin.group(0) if linkedin else "", p.get("url")):
        url = _verified_url(candidate_url, sources)
        if "linkedin.com/in/" in url:
            break
        url = ""
    if not url:
        url = _people_search_link(name, p.get("company", ""))
    headline = field("TITLE").strip("*` ") or p.get("headline", "")
    return {**p, "headline": headline, "url": url}


def _verified_url(url: str, sources: set, youtube: bool = False) -> str:
    """The real, cleaned URL if it is backed by the search, else ""."""
    url = str(url or "").strip()
    if not url.startswith("http"):
        return ""
    if urlsplit(url).netloc == REDIRECT_HOST:
        url = _resolve(url)  # a grounding redirect: came from the search by definition
        return _clean(url) if url else ""
    if _norm(url) in sources or (youtube and _youtube_exists(url)):
        return _clean(url)
    return ""


def _safe(fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        obs.log("research_error", f"{fn.__name__} failed: {e!r}", severity="WARNING")
        return None


def _people_search_link(*terms: str) -> str:
    return "https://www.linkedin.com/search/results/people/?keywords=" + quote_plus(" ".join(t for t in terms if t)[:120])


def find_resources(summary: dict, resume: str, usage=None, job_description: str = "") -> dict:
    """Return {"videos","learning","people","reading","people_search"} with verified links only.
    Gemini tokens and search queries are added to `usage` (costs.Usage) if given."""
    target = summary.get("target_role") or summary.get("goal", "")
    out = {"videos": [], "learning": [], "people": [], "reading": [],
           "people_search": _people_search_link(target)}
    if not (config.GEMINI_API_KEY and config.RESEARCH_ENABLED and target):
        return out
    context = CLIENT.format(
        ask=summary.get("todays_ask", "") or "not stated",
        answer=summary.get("answer", "") or "not stated",
        situation=summary.get("current_situation", ""), goal=summary.get("goal", ""),
        target_role=target, gaps=summary.get("skill_gaps", "") or "not stated",
        obstacles=summary.get("obstacles", ""), next_steps=summary.get("next_steps", ""),
        resume=re.sub(r"\s+", " ", resume)[:3000],
        job_description=re.sub(r"\s+", " ", job_description)[:1500] or "none")

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {task: pool.submit(_search, task, context, usage) for task in TASKS}
    results = {}
    for task, job in jobs.items():
        try:
            results[task] = job.result()
        except Exception as e:  # one failed search shouldn't lose the others
            obs.log("research_error", f"{task} search failed: {e!r}", severity="WARNING")

    if "watch" in results:
        found, sources, _ = results["watch"]
        for v in found.get("videos", []) or []:
            if (url := _verified_url(v.get("url"), sources, youtube=True)):
                out["videos"].append({**v, "url": url})
        for a in found.get("reading", []) or []:
            if (url := _verified_url(a.get("url"), sources)):
                out["reading"].append({**a, "url": url})
    if "learning" in results:
        found, sources, _ = results["learning"]
        for c in found.get("learning", []) or []:
            if (url := _verified_url(c.get("url"), sources)):
                out["learning"].append({**c, "url": url})
    if "people" in results:
        candidates = (results["people"][0].get("people", []) or [])[:5]
        with ThreadPoolExecutor(max_workers=5) as pool:
            checks = list(pool.map(lambda p: _safe(_verify_person, p, usage), candidates))
        out["people"] = [p for p in checks if p]
    obs.log("research_done", "resources researched",
            **{k: len(v) for k, v in out.items() if isinstance(v, list)})
    return out


INTERVIEW_LINKS = """You are preparing study links for a candidate after an interview practice call.
Use Google Search. Only give URLs that appeared in your search results; never construct or guess a URL.
They are preparing for: {role}
For EACH topic below, find the single best free resource to learn it for this role: prefer a clear,
recent YouTube video by a credible practitioner or teacher; otherwise a well-known article or official documentation.
TOPICS:
{topics}
Return ONLY JSON: {{"links":[{{"topic":"<the topic exactly as given>","title":"","url":"","kind":"video or article"}}]}}"""


def find_interview_links(topics: list, role: str, usage=None) -> dict:
    """{topic: {"title", "url", "kind"}} with verified links only, for the topics the
    candidate should brush up on after interview practice. One grounded search."""
    topics = list(dict.fromkeys(t.strip()[:80] for t in topics if str(t or "").strip()))[:5]
    if not (topics and config.GEMINI_API_KEY and config.RESEARCH_ENABLED):
        return {}
    found, sources, _ = _grounded_json(INTERVIEW_LINKS.format(
        role=role or "the role", topics="\n".join(f"- {t}" for t in topics)), usage)
    links = {}
    for item in found.get("links", []) or []:
        topic, url = str(item.get("topic", "")).strip(), str(item.get("url", ""))
        if topic not in topics or topic in links:
            continue
        verified = _verified_url(url, sources, youtube="youtu" in url)
        if verified:
            links[topic] = {"title": str(item.get("title", "")).strip() or topic, "url": verified,
                            "kind": "video" if "youtu" in verified else "article"}
    obs.log("research_done", "interview study links researched", topics=len(topics), links=len(links))
    return links


def email_section(res: dict) -> str:
    """Plain-text block for the summary email."""
    lines = ["RESOURCES PICKED FOR YOU",
             "These links are only to guide you. They are not promotions, sponsored or affiliate links,",
             "and Ava has no connection with any provider or person listed.", ""]
    if res.get("videos"):
        lines.append("Watch")
        for v in res["videos"]:
            lines += [f"- {v.get('title', '')}", f"  {v['url']}", f"  Why: {v.get('why', '')}"]
        lines.append("")
    if res.get("learning"):
        lines.append("Learn (only where it fills a real gap)")
        for c in res["learning"]:
            provider = f" ({c['provider']})" if c.get("provider") else ""
            lines += [f"- {c.get('title', '')}{provider}", f"  {c['url']}", f"  Why: {c.get('why', '')}"]
        lines.append("")
    if res.get("reading"):
        lines.append("Read")
        for a in res["reading"]:
            lines += [f"- {a.get('title', '')}", f"  {a['url']}", f"  Why: {a.get('why', '')}"]
        lines.append("")
    lines += ["People to connect with on LinkedIn",
              "They are already where you want to be. Send a short, specific note and ask one",
              "thoughtful question; never ask for a job in the first message."]
    for p in res.get("people", []):
        lines += [f"- {p.get('name', '')}: {p.get('headline', '')}", f"  {p['url']}",
                  f"  Why: {p.get('why', '')}"]
        if p.get("connect_note"):
            lines.append(f"  Suggested note: \"{p['connect_note']}\"")
    lines += [f"- Find more people in this role: {res['people_search']}", ""]
    return "\n".join(lines)
