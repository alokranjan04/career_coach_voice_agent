"""Extract plain text from an uploaded resume (PDF, DOCX or TXT)."""
import io
import re

from agent import config


class ResumeError(ValueError):
    pass


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        from pypdf import PdfReader
        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join(page.extract_text() or "" for page in reader.pages[:10])
        except Exception as e:
            raise ResumeError("Couldn't read that PDF. Try saving it again or upload a DOCX.") from e
    elif name.endswith(".docx"):
        from docx import Document
        try:
            doc = Document(io.BytesIO(data))
        except Exception as e:
            raise ResumeError("Couldn't read that Word file. Try a PDF instead.") from e
        parts = [p.text for p in doc.paragraphs]
        for table in doc.tables:
            for row in table.rows:
                parts.append(" | ".join(cell.text for cell in row.cells))
        text = "\n".join(parts)
    elif name.endswith(".txt"):
        text = data.decode("utf-8", errors="replace")
    else:
        raise ResumeError("Please upload a PDF, DOCX or TXT file.")

    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) < 100:
        raise ResumeError("Couldn't find enough text in that file. If it's a scanned image, "
                          "upload a text-based PDF or DOCX.")
    return text[:config.MAX_RESUME_CHARS]


# ---------- contact details found in the resume ----------

EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# A tidy Indian mobile first (+91 98765 43210, 098765-43210, 9876543210), then any
# run of digits and separators that might be one (98-765-43210, (+91) 987 654 3210).
MOBILE_STRICT = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
MOBILE_LOOSE = re.compile(r"\+?\(?\d[\d\s().-]{8,16}\d")
NAME_LINE = re.compile(r"^[A-Za-z][A-Za-z.'-]*(?: [A-Za-z][A-Za-z.'-]*){1,3}$")
NOT_A_NAME = {"resume", "curriculum", "vitae", "cv", "profile", "summary", "contact", "objective"}


def indian_mobile(raw: str) -> str:
    """Return 91XXXXXXXXXX for a valid Indian mobile number, else ""."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return "91" + digits if re.fullmatch(r"[6-9]\d{9}", digits) else ""


def _guess_name(text: str) -> str:
    """Resumes almost always open with the person's name, optionally as 'Name: ...'."""
    for line in text.splitlines()[:6]:
        line = re.sub(r"^\s*name\s*[:\-]\s*", "", line.strip(), flags=re.I)
        line = re.split(r"\s[|•·,]\s|\s{2,}", line)[0].strip()
        if NAME_LINE.match(line) and len(line) <= 40 and not set(line.lower().split()) & NOT_A_NAME:
            return line.title() if line.isupper() else line
    return ""


def extract_contacts(text: str) -> dict:
    """Best-effort name, email and Indian mobile (91XXXXXXXXXX) from resume text.
    Any of them may be "" when the resume doesn't show it clearly."""
    email = next((m.group(0).rstrip(".").lower() for m in EMAIL_IN_TEXT.finditer(text)), "")
    phone = ""
    for pattern in (MOBILE_STRICT, MOBILE_LOOSE):
        phone = next((p for m in pattern.finditer(text) if (p := indian_mobile(m.group(0)))), "")
        if phone:
            break
    return {"name": _guess_name(text), "email": email, "phone": phone}
