"""Configuration: environment (.env only) plus the agent definition files."""
import json
import os
import re
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# Load ONLY .env. A second file (.env.local etc.) full of placeholders once
# silently replaced real keys in production — keep exactly one source.
load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


AGENT = json.loads((ROOT / "agent_config.json").read_text(encoding="utf-8"))
# Each call mode (career coaching, mock interview) has its own prompt and tools.
MODES = tuple(AGENT["modes"])
DEFAULT_MODE = MODES[0]
PROMPTS = {m: (ROOT / spec["prompt_file"]).read_text(encoding="utf-8") for m, spec in AGENT["modes"].items()}
TOOLS = {m: json.loads((ROOT / spec["tools_file"]).read_text(encoding="utf-8"))
         for m, spec in AGENT["modes"].items()}
PROMPT_TEMPLATE, TOOL_DECLARATIONS = PROMPTS[DEFAULT_MODE], TOOLS[DEFAULT_MODE]

GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage"
    ".v1beta.GenerativeService.BidiGenerateContent?key=" + GEMINI_API_KEY
)  # contains the key — never log it

TELEPHONY_PROVIDER = env("TELEPHONY_PROVIDER", "vobiz").lower()
PUBLIC_URL = env("PUBLIC_URL").rstrip("/")  # run.app address: Vobiz callbacks, media stream, scheduler audience
SITE_URL = (env("SITE_URL") or PUBLIC_URL).rstrip("/")  # address people see, e.g. https://coach.tellyourjourney.com
PORT = int(env("PORT", "8080"))

# Post-call research (agent/resources.py): text model with Google Search grounding.
RESEARCH_MODEL = env("RESEARCH_MODEL", "gemini-3.8-flash")
RESEARCH_ENABLED = env("RESEARCH_ENABLED", "1") == "1"

# Outbound calls (Vobiz REST API). FROM must be a Vobiz India number on this account.
VOBIZ_AUTH_ID = env("VOBIZ_AUTH_ID")
VOBIZ_AUTH_TOKEN = env("VOBIZ_AUTH_TOKEN")
VOBIZ_FROM_NUMBER = env("VOBIZ_FROM_NUMBER").lstrip("+")
RING_SECS = int(env("RING_SECS", "45"))

# Pending calls (profile + resume text) live in a private bucket between the web
# request and Vobiz's answer callback, which may reach a different instance.
SESSIONS_BUCKET = env("SESSIONS_BUCKET")
CALL_COOLDOWN_SECS = int(env("CALL_COOLDOWN_SECS", "300"))
MAX_CALLS_PER_DAY = int(env("MAX_CALLS_PER_DAY", "3"))

# Call length per mode: (start the close at, hard limit). Ava gets [TIME_CHECK] at the
# first, [FINAL_MINUTE] FINAL_MINUTE_SECS before the second, and the line ends at the
# second. Gemini sessions go past 15 minutes with context-window compression and
# reconnect with session resumption (agent/pipeline.py GeminiLink).
WRAP_UP_SECS = int(env("WRAP_UP_SECS", "660"))
MAX_CALL_SECS = int(env("MAX_CALL_SECS", "840"))
INTERVIEW_WRAP_UP_SECS = int(env("INTERVIEW_WRAP_UP_SECS", "1500"))   # 25 min
INTERVIEW_MAX_CALL_SECS = int(env("INTERVIEW_MAX_CALL_SECS", "1800"))  # 30 min
FINAL_MINUTE_SECS = 75
MAX_GEMINI_RECONNECTS = 6


def call_limits(mode: str) -> tuple:
    """(wrap-up seconds, hard limit seconds) for a call mode."""
    if mode == "interview":
        return INTERVIEW_WRAP_UP_SECS, INTERVIEW_MAX_CALL_SECS
    return WRAP_UP_SECS, MAX_CALL_SECS
MAX_RESUME_BYTES = 5 * 1024 * 1024
MAX_RESUME_CHARS = 15000

SPREADSHEET_ID = env("GOOGLE_SPREADSHEET_ID")
CALL_LOG_TAB = env("CALL_LOG_TAB", "Call_Logs")

GMAIL_USER = env("GMAIL_USER")
GMAIL_APP_PASSWORD = env("GMAIL_APP_PASSWORD")
ADMIN_EMAIL = env("ADMIN_EMAIL", "ranjanalok2032@gmail.com")  # alerts and weekly quality review
# Numbers (91XXXXXXXXXX, comma-separated) that may open /admin after the usual voice-code sign-in.
ADMIN_PHONES = {p.strip() for p in env("ADMIN_PHONES").split(",") if p.strip()}

# ---------- phone verification (Identity Platform / Firebase Auth) ----------
GCP_PROJECT = env("GCP_PROJECT", "project-b2f8fd7f-3661-4447-8b6")
FIREBASE_WEB_API_KEY = env("FIREBASE_WEB_API_KEY")  # browser key, restricted by referrer
SESSION_SECRET = env("SESSION_SECRET")  # signs the "verified phone" cookie
SESSION_DAYS = int(env("SESSION_DAYS", "180"))  # a verified number isn't asked again for this long

# ---------- plans and payments (Razorpay) ----------
# New users get FREE_CALLS; each friend they refer who has a real first call adds
# REFERRAL_BONUS_CALLS, up to FREE_CALLS_MAX. Users who joined when everyone got
# LEGACY_FREE_CALLS keep that allowance.
FREE_CALLS = int(env("FREE_CALLS", "1"))
FREE_CALLS_MAX = int(env("FREE_CALLS_MAX", "3"))
LEGACY_FREE_CALLS = 3
REFERRAL_BONUS_CALLS = int(env("REFERRAL_BONUS_CALLS", "1"))
REFERRAL_MIN_SECS = int(env("REFERRAL_MIN_SECS", "120"))  # the friend's call must be a real one
# A call that drops sooner than this, with nothing saved, gives the free call or pass call back.
MIN_COUNTED_CALL_SECS = int(env("MIN_COUNTED_CALL_SECS", "60"))
DAY_PASS_PAISE = int(env("DAY_PASS_PAISE", "49900"))  # ₹499
DAY_PASS_CALLS = int(env("DAY_PASS_CALLS", "3"))
DAY_PASS_HOURS = int(env("DAY_PASS_HOURS", "24"))
RAZORPAY_KEY_ID = env("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = env("RAZORPAY_KEY_SECRET")
RAZORPAY_WEBHOOK_SECRET = env("RAZORPAY_WEBHOOK_SECRET")

# ---------- WhatsApp (Twilio) ----------
TWILIO_ACCOUNT_SID = env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = env("TWILIO_AUTH_TOKEN")
TWILIO_WHATSAPP_FROM = env("TWILIO_WHATSAPP_FROM")  # e.g. whatsapp:+14155238886
TWILIO_CONTENT_SID = env("TWILIO_CONTENT_SID")  # approved summary template (HX...)

# ---------- data protection (DPDP Act) ----------
CONSENT_VERSION = "2026-11-29"  # adds the optional team-review consent and feedback
RETENTION_DAYS = int(env("RETENTION_DAYS", "365"))  # profiles and transcripts after last activity

# ---------- spend guardrails (INR) ----------
# Launch month: a full coaching call costs about ₹60 (Gemini Live ~₹4.5/min plus
# ~₹17 of research and quality scoring), so ₹5,000 covers ~80 calls on a busy day.
DAILY_SPEND_CAP_INR = float(env("DAILY_SPEND_CAP_INR", "5000"))
GEMINI_MONTHLY_BUDGET_INR = float(env("GEMINI_MONTHLY_BUDGET_INR", "40000"))
VOBIZ_LOW_BALANCE_INR = float(env("VOBIZ_LOW_BALANCE_INR", "200"))
USD_INR = float(env("USD_INR", "88"))
# Gemini list prices, USD per million tokens. Estimates from third-party listings:
# check them against Google's pricing page and override here.
PRICE_LIVE_TEXT_IN = float(env("PRICE_LIVE_TEXT_IN", "0.75"))
PRICE_LIVE_AUDIO_IN = float(env("PRICE_LIVE_AUDIO_IN", "3.0"))
PRICE_LIVE_TEXT_OUT = float(env("PRICE_LIVE_TEXT_OUT", "4.5"))
PRICE_LIVE_AUDIO_OUT = float(env("PRICE_LIVE_AUDIO_OUT", "12.0"))
PRICE_FLASH_IN = float(env("PRICE_FLASH_IN", "0.5"))
PRICE_FLASH_OUT = float(env("PRICE_FLASH_OUT", "3.0"))
PRICE_SEARCH_PER_QUERY = float(env("PRICE_SEARCH_PER_QUERY", "0.014"))
PRICE_WHATSAPP_INR = float(env("PRICE_WHATSAPP_INR", "0.15"))
VOBIZ_RATE_PER_MIN_INR = float(env("VOBIZ_RATE_PER_MIN_INR", "0.45"))

# ---------- scheduled jobs ----------
SCHEDULER_SA = env("SCHEDULER_SA", f"career-coach-scheduler@{GCP_PROJECT}.iam.gserviceaccount.com")
# Calls booked for later: a Cloud Tasks queue (agent/scheduling.py). Booking is off when unset.
TASKS_QUEUE = env("TASKS_QUEUE")
TASKS_LOCATION = env("TASKS_LOCATION", "asia-south1")
QUALITY_MODEL = env("QUALITY_MODEL", "gemini-3.8-flash")


def mask_email(email: str) -> str:
    user, _, domain = email.partition("@")
    return f"{user[:1]}…@{domain}" if domain else ""


# A pasted job description shorter than this is too thin to stand in for the role.
MIN_JOB_DESCRIPTION_CHARS = 150
MAX_JOB_DESCRIPTION_CHARS = 8000

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")

INTERVIEW_TYPES = {
    "mixed": "a mix of behavioural, role-specific and motivation questions",
    "behavioural": "behavioural questions (past situations, answered with examples)",
    "technical": "role-specific technical and problem-solving questions that can be answered by speaking",
    "hr": "HR and fit questions: motivation, strengths, weaknesses, career story, salary expectations",
}


def system_prompt(name: str, resume: str, history: str, email: str = "", whatsapp: bool = False,
                  mode: str = DEFAULT_MODE, interview: dict | None = None, job_description: str = "") -> str:
    """Fill the mode's prompt template. One pass over the template: text inside a
    value (a resume or job description may contain braces) is never re-read as a
    placeholder. Unknown placeholders are left as they are."""
    channels = f"your email, {mask_email(email)}" if email else "your email"
    if whatsapp:
        channels += ", and a short version on WhatsApp"
    iv = interview or {}
    values = {
        "name": name, "delivery": channels, "history": history, "resume": resume,
        "role": iv.get("role") or "(read it from the job description)",
        "company": iv.get("company") or ("(read it from the job description, if named)" if iv.get("job_description")
                                         else "a typical company hiring for this role"),
        "interview_type": INTERVIEW_TYPES.get(iv.get("type", ""), INTERVIEW_TYPES["mixed"]),
        "job_description": job_description or iv.get("job_description") or "(none given)",
    }
    template = PROMPTS.get(mode, PROMPTS[DEFAULT_MODE])
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)
