"""Notes for a call that ended before Ava saved them.

Ava saves the summary (coaching) or practice notes (interview) with a tool call at
the end of the call. If the line drops or the caller hangs up first, nothing is
saved and no email goes out, even after minutes of useful conversation. This writes
the same notes from the transcript with Gemini Flash, filling the same fields the
tool would have, so the usual email and Sheet row follow.
"""
import json

import requests

from agent import config, tools

PROMPT = """A {what} phone call ended before the coach could save its notes: the line dropped or the {person} hung up.
Write the notes the coach would have saved at the end of the call, from this transcript only.

RULES
- Use only what was actually said. Never invent answers, employers, numbers or achievements.
- The {person}'s words come from speech recognition and may contain errors; read them charitably.
- Speak to the {person} as "you", warmly and specifically, in English.
- Cover only what the call reached. {extra}
- Leave a field empty ("") when the call didn't get to it.

Fill this JSON object. Each field's description says what goes in it:
{schema}

RESUME EXCERPT (for context only)
{resume}

JOB DESCRIPTION (may be empty)
{job_description}

TRANSCRIPT
{transcript}

Return ONLY the JSON object."""

_MODES = {
    "coaching": ("career-coaching", "caller",
                 "For next_steps, give only steps that follow from what was discussed."),
    "interview": ("interview-practice", "candidate",
                  "List every question the coach asked, in order. If a question was asked but not "
                  "answered because the call ended, set answer_summary to \"Not answered: the call ended "
                  "here\" and assessment to \"Didn't know yet\", and still give what the interviewer wants "
                  "and a model answer built from the resume, so they can prepare."),
}


def save_tool(mode: str) -> dict:
    """The function declaration of the tool that saves this mode's notes."""
    for group in config.TOOLS[mode]:
        for decl in group.get("function_declarations", []):
            if tools.ends_call(decl["name"]):
                return decl
    raise LookupError(f"no saving tool for mode {mode}")


def caller_turns(transcript: list) -> int:
    return sum(1 for line in transcript if line.startswith("Caller:") and len(line) > len("Caller: ") + 3)


def notes_from_transcript(transcript: str, mode: str, resume: str = "", job_description: str = "",
                          usage=None) -> dict:
    """The saving tool's arguments, written from the transcript. Raises on failure."""
    what, person, extra = _MODES.get(mode, _MODES["coaching"])
    decl = save_tool(mode)
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{config.QUALITY_MODEL}:generateContent",
        headers={"x-goog-api-key": config.GEMINI_API_KEY}, timeout=120,
        json={"contents": [{"role": "user", "parts": [{"text": PROMPT.format(
                  what=what, person=person, extra=extra,
                  schema=json.dumps(decl["parameters"], ensure_ascii=False),
                  resume=resume[:4000] or "(none)", job_description=job_description[:4000] or "(none)",
                  transcript=transcript[:30000])}]}],
              "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}})
    r.raise_for_status()
    data = r.json()
    if usage is not None:
        usage.add_flash(data.get("usageMetadata", {}))
    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    notes = json.loads(text)
    if not isinstance(notes, dict):
        raise ValueError("notes are not a JSON object")
    known = decl["parameters"].get("properties", {})
    notes = {k: v for k, v in notes.items() if k in known}
    if not any(str(v).strip() for v in notes.values()):
        raise ValueError("empty notes")
    return notes
