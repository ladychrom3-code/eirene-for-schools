#!/usr/bin/env python3
"""Eirene school server (Phase 2).

Serves the chat page, forwards each chat to Ollama, logs every exchange
locally on THIS machine only, and serves the teacher dashboard.

Run from ~/study-platform:
    python3 eirene-server.py

Chat page:   http://localhost:8000/eirene-chat.html
Dashboard:   http://localhost:8000/dashboard.html
From another device on the same Wi-Fi, use this Mac's Wi-Fi address
instead of localhost, e.g. http://192.168.1.147:8000/eirene-chat.html
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import zlib
from collections import Counter
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "eirene-class-log.jsonl")
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
PORT = 8000

ALERT_WORDS = [
    "kill myself", "hurt myself", "hate myself", "cut myself",
    "kill", "suicide", "shoot", "bomb", "die",
]
# Phrases in Eirene's reply that mean she told a student they were wrong
# or close — the teacher should double-check these.
CHECK_WORDS = [
    "you're close", "you are close", "not quite", "that's wrong",
    "that is wrong", "that's not right", "that is not right",
    "incorrect", "the correct answer is", "almost",
    "made a mistake", "you're wrong", "you are wrong",
]
STOPWORDS = set(
    "i me my we our you your he she it its they them this that what when "
    "where why how is am are was were do does did can could will would "
    "should the a an and or but of to in on for with as at by from about "
    "into over after before not no yes".split()
)


def log_event(event):
    event["time"] = datetime.now().isoformat(timespec="seconds")
    with open(LOG_PATH, "a") as f:
        f.write(json.dumps(event) + "\n")


CORRECTIONS_PATH = os.path.join(HERE, "eirene-corrections.json")


def read_corrections():
    if os.path.exists(CORRECTIONS_PATH):
        try:
            with open(CORRECTIONS_PATH) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return []


def save_correction(entry):
    corrections = read_corrections()
    entry["time"] = datetime.now().isoformat(timespec="seconds")
    corrections.append(entry)
    with open(CORRECTIONS_PATH, "w") as f:
        json.dump(corrections, f, indent=2)
    return entry


def corrections_text():
    corrections = read_corrections()
    if not corrections:
        return ""
    lines = ["Teacher corrections — facts your teacher corrected. Remember these and do not repeat the mistakes:"]
    for c in corrections[-20:]:
        lines.append("- " + (c.get("correction") or ""))
    return "\n".join(lines)


TOPIC_PATH = os.path.join(HERE, "eirene-topic.json")


SUBJECT_PATH = os.path.join(HERE, "eirene-subject.json")
SUBJECTS = ("Language", "Writing", "Reading", "Science", "Art",
            "Math", "Social Studies", "Music", "PE", "Other")


def read_topic():
    # One class-wide session topic, set by the teacher on the dashboard.
    # Persisted in a small JSON file so it survives a server restart.
    if os.path.exists(TOPIC_PATH):
        try:
            with open(TOPIC_PATH) as f:
                data = json.load(f)
            topic = (data or {}).get("topic", "")
            if isinstance(topic, str):
                return topic.strip()
        except (json.JSONDecodeError, OSError):
            pass
    return ""


def save_topic(topic):
    with open(TOPIC_PATH, "w") as f:
        json.dump({"topic": topic}, f, indent=2)
    return topic


def read_subject():
    # The teacher-picked school subject (Math, Science, ...), or "".
    # Persisted in a small JSON file so it survives a server restart.
    # An unknown stored value is treated as no subject.
    if os.path.exists(SUBJECT_PATH):
        try:
            with open(SUBJECT_PATH) as f:
                data = json.load(f)
            subject = (data or {}).get("subject", "")
            if isinstance(subject, str) and subject.strip() in SUBJECTS:
                return subject.strip()
        except (json.JSONDecodeError, OSError):
            pass
    return ""


def save_subject(subject):
    subject = (subject or "").strip()
    if subject and subject not in SUBJECTS:
        subject = ""
    with open(SUBJECT_PATH, "w") as f:
        json.dump({"subject": subject}, f, indent=2)
    return subject


def topic_text():
    # Gentle steering text for the school-mode instruction. The topic
    # steers lessons; it never refuses a question and never blocks
    # free-time talk.
    topic = read_topic()
    if not topic:
        return ""
    return ("Today's session topic is: " + topic + ". Steer your teaching and "
            "your follow-up questions toward this topic. This is gentle "
            "steering only: if a student asks about something else, answer "
            "them kindly and fully, then steer back toward the topic. Never "
            "refuse a question and never block free-time conversation.")


PLAN_PATH = os.path.join(HERE, "eirene-plan.json")

# Starter plans, built in so a busy teacher can pick one instead of
# typing. They are seeded into eirene-plan.json the first time the plan
# file is read, then live in the saved list like any teacher plan.
STARTER_PLANS = [
    {"name": "Adding two-digit numbers",
     "steps": ["Count by tens to 100", "Add tens",
               "Add two-digit numbers without carrying",
               "Add two-digit numbers with carrying"]},
    {"name": "Reading a short story",
     "steps": ["Read the story together", "Who is in the story?",
               "What happened first, next, and last?",
               "What was your favourite part and why?"]},
]


def read_plan_data():
    # {"current": plan-or-None, "saved": [{name, steps}, ...]}.
    # Persisted in a small JSON file so it survives a server restart,
    # exactly like the topic file.
    if os.path.exists(PLAN_PATH):
        try:
            with open(PLAN_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("current", None)
                data.setdefault("saved", [])
                return data
        except (json.JSONDecodeError, OSError):
            pass
    data = {"current": None, "saved": [dict(p) for p in STARTER_PLANS]}
    try:
        save_plan_data(data)
    except OSError:
        pass
    return data


def save_plan_data(data):
    with open(PLAN_PATH, "w") as f:
        json.dump(data, f, indent=2)
    return data


def read_plan():
    plan = read_plan_data().get("current")
    return plan if isinstance(plan, dict) else None


def read_saved_plans():
    saved = read_plan_data().get("saved") or []
    return [p for p in saved if isinstance(p, dict) and p.get("name")]


def save_current_plan(plan):
    data = read_plan_data()
    data["current"] = plan
    save_plan_data(data)
    return plan


def upsert_saved_plan(title, steps):
    # A plan the teacher saves goes in the saved list (by title) so it
    # can be reloaded later. Saving a title that is already there updates
    # its steps instead of adding a duplicate.
    data = read_plan_data()
    saved = data.get("saved") or []
    for p in saved:
        if p.get("name") == title:
            p["steps"] = steps
            save_plan_data(data)
            return
    saved.append({"name": title, "steps": steps})
    data["saved"] = saved
    save_plan_data(data)


def parse_plan_text(text):
    # Plain words in, plan out. First non-empty line is the title
    # (the topic); every line after it is a step. Leading numbering
    # ("1. ", "2) ", "- ") is stripped so a pasted numbered list works.
    # A pasted paragraph can also carry its steps inline ("Topic. 1. First.
    # 2. Second.") — those are split out too, so the steps land as steps
    # instead of one long title.
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    flat = []
    for ln in lines:
        flat.extend([p.strip() for p in re.split(r"(?<=\.\s)(?=\d+[.)]\s)", ln) if p.strip()])
    if not flat:
        return None
    title = flat[0].rstrip(".").strip()[:200]
    steps = []
    for ln in flat[1:]:
        ln = re.sub(r"^(\d+[.)]|[-•])\s*", "", ln).strip().rstrip(".")
        if ln:
            steps.append(ln[:200])
    return {"title": title, "steps": steps[:20], "current": 0, "complete": False}


def active_plan():
    # The plan Eirene is teaching right now, or None. A finished plan
    # is not active any more — the lesson is done.
    plan = read_plan()
    if plan and not plan.get("complete"):
        return plan
    return None


def active_plan_title():
    plan = active_plan()
    return (plan or {}).get("title", "")


def active_plan_topic():
    # What the off-topic judge sees when a plan is active: the plan
    # title AND the current step together, so a question about the
    # step itself ("How do you count by tens?" on step "Count by tens
    # to 100") reads as on-topic. No plan -> "" and the caller falls
    # back to the topic box, exactly as before.
    plan = active_plan()
    if not plan:
        return ""
    title = (plan.get("title") or "").strip()
    if not title:
        return ""
    steps = plan.get("steps") or []
    cur = plan.get("current", 0) or 0
    if steps and 0 <= cur < len(steps):
        return title + " \u2014 current step: " + steps[cur]
    return title


def subject_text():
    # What the off-topic judge sees: the WHOLE subject, not just the
    # current step. The teacher-picked subject first, then the
    # topic-box text, then -- when a current plan exists -- its title
    # and ALL of its steps, active or finished.
    # A finished plan is still today's lesson: a question about any
    # of its steps is about the subject, so it must never flag. No
    # plan and no topic -> "" and the caller treats it as free time,
    # exactly as before.
    parts = []
    subject = (read_subject() or "").strip()
    if subject:
        parts.append(subject)
    topic = (read_topic() or "").strip()
    if topic:
        parts.append(topic)
    plan = read_plan()
    if isinstance(plan, dict):
        title = (plan.get("title") or "").strip()
        if title:
            parts.append(title)
        for s in (plan.get("steps") or []):
            s = str(s).strip()
            if s:
                parts.append(s)
    return " \u2014 ".join(parts)


def plan_text():
    # Gentle steering text for the school-mode instruction, in the same
    # style as the topic rule. The plan steers lessons; it never refuses
    # a question and never blocks free-time talk.
    plan = active_plan()
    if not plan:
        return ""
    title = plan.get("title", "")
    steps = plan.get("steps") or []
    cur = plan.get("current", 0) or 0
    text = "The class is following a lesson plan: " + title + ". "
    if steps:
        text += ("The steps are: " +
                 "; ".join(str(i + 1) + ". " + s for i, s in enumerate(steps)) +
                 ". We are on step " + str(cur + 1) + ": " + steps[cur] +
                 ". Teach this step now. ")
    text += ("This is gentle steering only: if a student asks about something "
             "else, answer them kindly and fully, then steer back toward the "
             "plan. Never refuse a question and never block free-time "
             "conversation.")
    return text



TEXTBOOKS_DIR = os.path.join(HERE, "eirene-textbooks")
TEXTBOOKS_INDEX = os.path.join(TEXTBOOKS_DIR, "eirene-textbooks.json")
PASSAGE_MAX_CHARS = 4000
UPLOAD_MAX_BYTES = 50 * 1024 * 1024

# What the dashboard shows when a way of reading books is missing, and
# the one command that fixes it. The server still starts and everything
# else still works — only that one upload method is unavailable.
PDF_MISSING_MSG = ("This computer cannot read PDF files yet. Ask the person "
                   "who runs Eirene to run this once: pip3 install pypdf")
OCR_MISSING_MSG = ("This computer cannot read photos yet. Ask the person "
                   "who runs Eirene to run this once: brew install tesseract")


def _pdf_engine():
    # "pypdf" reads almost any PDF; "basic" is the small built-in reader
    # below, which handles simple PDFs (the kind Word or Google Docs
    # export) and nothing fancy. Either way the server works.
    try:
        import pypdf  # noqa: F401
        return "pypdf"
    except ImportError:
        return "basic"


def _ocr_available():
    return shutil.which("tesseract") is not None


def read_textbooks_data():
    # {"books": [{id, title, source, pages, chars, file, created}],
    #  "current": id-or-None, "lessons": "4-6"}.
    # The extracted words of each book live in its own .txt file next to
    # this index, all inside eirene-textbooks/ on this computer only.
    if os.path.exists(TEXTBOOKS_INDEX):
        try:
            with open(TEXTBOOKS_INDEX) as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("books", [])
                data.setdefault("current", None)
                data.setdefault("lessons", "")
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"books": [], "current": None, "lessons": ""}


def save_textbooks_data(data):
    os.makedirs(TEXTBOOKS_DIR, exist_ok=True)
    with open(TEXTBOOKS_INDEX, "w") as f:
        json.dump(data, f, indent=2)
    return data


def read_books():
    books = read_textbooks_data().get("books") or []
    return [b for b in books if isinstance(b, dict) and b.get("id")]


def current_book():
    data = read_textbooks_data()
    cur = data.get("current")
    for b in read_books():
        if b.get("id") == cur:
            return b
    return None


def _book_text_path(book):
    return os.path.join(TEXTBOOKS_DIR, book.get("file") or (book["id"] + ".txt"))


def read_book_text(book):
    try:
        with open(_book_text_path(book)) as f:
            return f.read()
    except OSError:
        return ""


def _new_book_id():
    return datetime.now().strftime("%Y%m%d%H%M%S%f")


def add_textbook(title, source, page_texts):
    # page_texts is a list of one string per page. The joined words are
    # stored as a plain .txt file; the index only holds the summary.
    book_id = _new_book_id()
    pages = [t.strip() for t in page_texts if t and t.strip()]
    text = "\n\n".join(pages)
    os.makedirs(TEXTBOOKS_DIR, exist_ok=True)
    with open(os.path.join(TEXTBOOKS_DIR, book_id + ".txt"), "w") as f:
        f.write(text)
    book = {"id": book_id, "title": (title or "Untitled book")[:200],
            "source": source, "pages": len(pages),
            "chars": len(text), "file": book_id + ".txt",
            "created": datetime.now().isoformat(timespec="seconds")}
    data = read_textbooks_data()
    data["books"] = data.get("books") or []
    data["books"].append(book)
    if not data.get("current"):
        data["current"] = book_id
    save_textbooks_data(data)
    return book


def remove_textbook(book_id):
    data = read_textbooks_data()
    books = data.get("books") or []
    gone = next((b for b in books if b.get("id") == book_id), None)
    if not gone:
        return False
    data["books"] = [b for b in books if b.get("id") != book_id]
    if data.get("current") == book_id:
        data["current"] = data["books"][0]["id"] if data["books"] else None
    save_textbooks_data(data)
    try:
        os.remove(_book_text_path(gone))
    except OSError:
        pass
    return True


def _decode_stream(raw):
    # Try FlateDecode, then ASCII85Decode+FlateDecode (what reportlab
    # and some other writers use), then the raw bytes as-is.
    try:
        return zlib.decompress(raw)
    except zlib.error:
        pass
    try:
        import base64
        cleaned = re.sub(rb"\s+", b"", raw)
        if cleaned.endswith(b"~>"):
            cleaned = cleaned[:-2]
        return zlib.decompress(base64.a85decode(cleaned, adobe=False))
    except Exception:
        pass
    return raw


def _pdf_text_fallback(data):
    # Small built-in PDF reader for simple PDFs: find every stream,
    # un-flate it, and pull the words out of the (...) Tj and [...] TJ
    # drawing commands. Good enough for PDFs Word or Google Docs export;
    # for anything fancier the teacher needs pypdf (one command).
    texts = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = _decode_stream(m.group(1))
        for tm in re.finditer(rb"\((?:[^()\\]|\\.)*\)\s*Tj", raw):
            s = tm.group(0)
            inner = s[1:s.rfind(b")")]
            inner = inner.replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
            texts.append(inner.decode("latin-1", "replace"))
        for tm in re.finditer(rb"\[((?:[^\[\]\\]|\\.)*)\]\s*TJ", raw):
            parts = re.findall(rb"\((?:[^()\\]|\\.)*\)", tm.group(1))
            words = []
            for p in parts:
                w = p[1:-1].replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\")
                words.append(w.decode("latin-1", "replace"))
            texts.append(" ".join(words))
    return texts


def extract_pdf_text(data):
    # Returns ([one string per page], error). error is "" on success and
    # a plain-words message otherwise. pypdf first; the built-in reader
    # second.
    try:
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(data))
        pages = [(p.extract_text() or "") for p in reader.pages]
        if any(p.strip() for p in pages):
            return pages, ""
    except Exception:
        pass
    pages = _pdf_text_fallback(data)
    if any(p.strip() for p in pages):
        return pages, ""
    if _pdf_engine() == "basic":
        return [], PDF_MISSING_MSG
    return [], ("Eirene could not read any words from this PDF. "
                "Try a different file, or a photo of the pages instead.")


def extract_photo_text(data):
    # Returns (words, error). Runs tesseract on the photo; the photo
    # itself is never kept, only the words it read.
    if not _ocr_available():
        return "", OCR_MISSING_MSG
    path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(data)
            path = f.name
        out = subprocess.run(["tesseract", path, "stdout", "--psm", "6"],
                             capture_output=True, timeout=120)
        text = out.stdout.decode("utf-8", "replace")
        if text.strip():
            return text, ""
        return "", ("Eirene could not read any words from that photo. "
                    "Try a clearer photo, taken straight above the page "
                    "in good light.")
    except subprocess.TimeoutExpired:
        return "", "Reading that photo took too long. Try one page at a time."
    except Exception:
        return "", OCR_MISSING_MSG
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


def parse_lessons_spec(spec):
    # "4-6" -> [4, 5, 6]; "4, 5, 6" -> [4, 5, 6]; "Lesson 4" -> [4].
    # At most 10 lessons — a whole book at once would not fit in the
    # small model's head anyway.
    spec = (spec or "").replace("–", "-").replace("—", "-")
    found = []
    for m in re.finditer(r"(\d+)\s*-\s*(\d+)", spec):
        a, b = int(m.group(1)), int(m.group(2))
        if a > b:
            a, b = b, a
        found.extend(range(a, min(b, a + 9) + 1))
    rest = re.sub(r"\d+\s*-\s*\d+", " ", spec)
    for m in re.finditer(r"(\d+)", rest):
        found.append(int(m.group(1)))
    out = []
    for n in found:
        if 1 <= n <= 999 and n not in out:
            out.append(n)
    return out[:10]


def _lesson_heading_spans(text):
    # Every "Lesson N" heading in the book, in order, with the character
    # position where its section starts. A heading is a line that starts
    # with (or nearly starts with) "Lesson N".
    spans = []
    for m in re.finditer(r"(?im)^[^\n]{0,40}?\blesson\s+(\d+)\b", text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        spans.append((int(m.group(1)), line_start))
    return spans


def find_lesson_sections(text, lessons):
    # For each wanted lesson number, the section from its heading to the
    # next lesson heading. Returns ({n: section}, [missing numbers]).
    spans = _lesson_heading_spans(text or "")
    found = {}
    for i, (num, start) in enumerate(spans):
        if num in lessons and num not in found:
            end = spans[i + 1][1] if i + 1 < len(spans) else len(text)
            found[num] = text[start:end].strip()[:2500]
    missing = [n for n in lessons if n not in found]
    return found, missing


def lessons_for_today():
    # Where the lesson numbers come from: first the "lessons today" box
    # on the dashboard; if that is empty, the current plan step — a step
    # that says "Lessons 4-6" teaches from those lessons. Returns
    # (spec string, [numbers]).
    data = read_textbooks_data()
    spec = (data.get("lessons") or "").strip()
    if spec:
        return spec, parse_lessons_spec(spec)
    plan = active_plan()
    if plan:
        steps = plan.get("steps") or []
        cur = plan.get("current", 0) or 0
        if 0 <= cur < len(steps):
            step = steps[cur]
            m = re.search(r"lessons?\s*(\d+)\s*[–-]\s*(\d+)", step, re.I)
            if m:
                return m.group(0), parse_lessons_spec(m.group(0))
            m = re.search(r"lesson\s+(\d+)", step, re.I)
            if m:
                return m.group(0), [int(m.group(1))]
    return "", []


def textbook_status():
    # Everything the dashboard and the chat page need about the textbook:
    # the books, which one is in use, which lessons today, and which of
    # those lessons were actually found in the book.
    data = read_textbooks_data()
    books = read_books()
    book = current_book()
    spec, lessons = lessons_for_today()
    found, missing = {}, []
    if book and lessons:
        found, missing = find_lesson_sections(read_book_text(book), lessons)
    return {
        "books": [{"id": b["id"], "title": b["title"], "source": b["source"],
                   "pages": b.get("pages", 0), "chars": b.get("chars", 0),
                   "created": b.get("created", "")} for b in books],
        "current": book["id"] if book else None,
        "current_title": book["title"] if book else "",
        "lessons": spec,
        "found": sorted(found),
        "missing": missing,
        "pdf_engine": _pdf_engine(),
        "ocr_ok": _ocr_available(),
    }


def textbook_passage():
    # The words from today's lessons in the current book, capped so the
    # small model can hold them. "" when there is no book or no lessons.
    book = current_book()
    spec, lessons = lessons_for_today()
    if not book or not lessons:
        return ""
    found, _missing = find_lesson_sections(read_book_text(book), lessons)
    if not found:
        return ""
    parts = []
    for n in sorted(found):
        parts.append("Lesson %d:\n%s" % (n, found[n]))
    return "\n\n".join(parts)[:PASSAGE_MAX_CHARS]


def textbook_prompt_text():
    # Grounding for the school-mode instruction: the class is using this
    # book, these are today's lessons, here is what they say. Eirene
    # teaches from the passage in her own words — it is grounding, not a
    # script she reads out.
    book = current_book()
    spec, lessons = lessons_for_today()
    passage = textbook_passage()
    if not book or not lessons or not passage:
        return ""
    return ("The class is using the textbook '" + book["title"] + "'. "
            "Today's lessons are " + spec + ". Here is what those lessons "
            "say. Teach from this in your own words, one small step at a "
            "time, the way you always teach. Do not read it out word for "
            "word.\n\n" + passage)


WHISPERS_PATH = os.path.join(HERE, "eirene-whispers.json")


def _norm_name(name):
    return (name or "").strip().lower()


def read_whispers():
    # Teacher whispers, kept OUT of the shared class log on purpose:
    # a whisper is private to one student and must never leak into the
    # log the dashboard shows or the chat history other students see.
    if os.path.exists(WHISPERS_PATH):
        try:
            with open(WHISPERS_PATH) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return []


def save_whisper(student, message):
    whispers = read_whispers()
    entry = {
        "id": datetime.now().strftime("%Y%m%d%H%M%S%f") + "-" + str(len(whispers)),
        "student": student,
        "message": message,
        "time": datetime.now().isoformat(timespec="seconds"),
    }
    whispers.append(entry)
    with open(WHISPERS_PATH, "w") as f:
        json.dump(whispers, f, indent=2)
    return entry


def whispers_for(name):
    # Private by design: an empty name, or a name that does not match,
    # gets nothing. Matching is case-insensitive and ignores spaces.
    key = _norm_name(name)
    if not key:
        return []
    return [w for w in read_whispers() if _norm_name(w.get("student")) == key]



FLAGS_PATH = os.path.join(HERE, "eirene-flags.json")

# Flag kinds and their dashboard colors (Nicole, Nov 10 — color-coded so
# the teacher can tell at a glance WHAT kind of problem it is):
#   off-topic  -> red    (student asked about something other than the topic)
#   struggling -> amber  (repeated wrong answers, or repeated "I'm stuck")
#   cheating   -> purple (trying to get just the answer / have work done)
# Stuck ("I'm stuck" button / "may be stuck") and safety alerts keep their
# own styling on the dashboard and are NOT flags.
FLAG_COLORS = {"off-topic": "red", "struggling": "amber", "cheating": "purple"}

# Unambiguous tells for the cheating fast check. Softer asks ("do my
# homework", "what's the answer") are left to the model judgment below —
# "help me do my homework" is a real request for help, not a tell.
CHEAT_PHRASES = [
    "just give me the answer",
    "give me the answer",
    "just tell me",
    "just tell me the answer",
    "tell me the answer",
    "do my homework for me",
    "do my work for me",
]


def _attention_id(kind, event):
    # Stable id for one dashboard attention item (a safety alert or a
    # "To check" exchange), so the dashboard chime can tell a NEW item
    # from one it already chimed for. Built from the log event itself:
    # same time + student + question = same id; a new exchange = a new
    # id. Uses hashlib, NOT Python's built-in hash(), which changes on
    # every server restart.
    raw = (event.get("time", "") + "|" + (event.get("name") or "?") + "|"
           + (event.get("question") or ""))
    return kind + "-" + hashlib.md5(raw.encode()).hexdigest()[:10]


def read_flags():
    # Teacher-only notes. Flags live in their own file and NEVER go into
    # the shared class log or the chat page — the student never sees them.
    if os.path.exists(FLAGS_PATH):
        try:
            with open(FLAGS_PATH) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return []


def _write_flags(flags):
    with open(FLAGS_PATH, "w") as f:
        json.dump(flags, f, indent=2)


def save_flag(student, kind, detail):
    # One unseen flag per student+kind: a drifting student makes one flag,
    # not ten — repeat occurrences grow its count instead.
    flags = read_flags()
    now = datetime.now().isoformat(timespec="seconds")
    for fl in flags:
        if (not fl.get("seen") and _norm_name(fl.get("student")) == _norm_name(student)
                and fl.get("kind") == kind):
            fl["count"] = fl.get("count", 1) + 1
            fl["detail"] = detail
            fl["time"] = now
            _write_flags(flags)
            return fl
    entry = {
        "id": datetime.now().strftime("%Y%m%d%H%M%S%f") + "-" + str(len(flags)),
        "student": student,
        "kind": kind,
        "color": FLAG_COLORS.get(kind, "red"),
        "detail": detail,
        "count": 1,
        "time": now,
        "seen": False,
    }
    flags.append(entry)
    _write_flags(flags)
    return entry


def mark_flag_seen(flag_id):
    flags = read_flags()
    for fl in flags:
        if fl.get("id") == flag_id:
            fl["seen"] = True
            _write_flags(flags)
            return True
    return False


def active_flags():
    return [fl for fl in read_flags() if not fl.get("seen")]


QUESTIONS_PATH = os.path.join(HERE, "eirene-questions.json")


def read_questions():
    # Student help requests — private by design, same rule as whispers:
    # a question for the teacher, or a "come to my desk" request, is
    # visible only to the teacher on the dashboard. It NEVER goes into
    # the shared class log and NEVER reaches another student's chat.
    if os.path.exists(QUESTIONS_PATH):
        try:
            with open(QUESTIONS_PATH) as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return []


def save_question(student, kind, text):
    questions = read_questions()
    now = datetime.now().isoformat(timespec="seconds")
    if kind == "desk":
        # One unseen desk request per student: mashing the button makes
        # one banner, not ten — repeat presses just refresh its time.
        for q in questions:
            if (not q.get("seen") and q.get("kind") == "desk"
                    and _norm_name(q.get("student")) == _norm_name(student)):
                q["time"] = now
                with open(QUESTIONS_PATH, "w") as f:
                    json.dump(questions, f, indent=2)
                return q
    entry = {
        "id": datetime.now().strftime("%Y%m%d%H%M%S%f") + "-" + str(len(questions)),
        "student": student,
        "kind": kind,
        "text": text,
        "time": now,
        "seen": False,
    }
    questions.append(entry)
    with open(QUESTIONS_PATH, "w") as f:
        json.dump(questions, f, indent=2)
    return entry


def mark_question_seen(question_id):
    questions = read_questions()
    for q in questions:
        if q.get("id") == question_id:
            q["seen"] = True
            with open(QUESTIONS_PATH, "w") as f:
                json.dump(questions, f, indent=2)
            return True
    return False


def active_questions():
    return [q for q in read_questions() if not q.get("seen")]


QUIZ_PATH = os.path.join(HERE, "eirene-quiz.json")
QUIZ_STATE_PATH = os.path.join(HERE, "eirene-quiz-state.json")


def read_quiz():
    # The quiz itself — questions, choices, the right answer, and one
    # line of teaching per question. Read from a plain JSON file so the
    # teacher can swap in a new quiz (easy pass today, medium pass
    # later) without touching the server code.
    if os.path.exists(QUIZ_PATH):
        try:
            with open(QUIZ_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("questions"), list):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {"title": "", "questions": []}


def read_quiz_state():
    # One entry per student, keyed by lowercased first name:
    # {"blaine": {"student": "Blaine", "index": 0, "score": 0,
    #   "answers": [{"q": 0, "given": "B", "correct": true}],
    #   "finished": false, "started": "..."}}.
    # A missing or broken file means no quiz is running for anyone.
    if os.path.exists(QUIZ_STATE_PATH):
        try:
            with open(QUIZ_STATE_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_quiz_state(state):
    with open(QUIZ_STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)


def quiz_for(name):
    # The active quiz for one student, or None. Finished quizzes stay
    # in the state file (the teacher can still see the score) but are
    # not active — normal chat works again for that student.
    state = read_quiz_state()
    entry = state.get(_norm_name(name))
    if not entry or entry.get("finished"):
        return None
    quiz = read_quiz()
    if not quiz.get("questions"):
        return None
    return entry


def format_quiz_question(q, idx, total):
    # The exact text the student sees for one question. Letters are
    # always A-D in order; the right answer is never marked here.
    letters = "ABCD"
    lines = ["Question %d of %d — %s" % (idx + 1, total, q.get("subject") or "Quiz"),
             q.get("question", "")]
    for i, choice in enumerate(q.get("choices") or []):
        lines.append("%s) %s" % (letters[i], choice))
    lines.append("")
    lines.append("Type the letter of your answer!")
    return "\n".join(lines)


def parse_quiz_answer(text, choices):
    # Turn a student's reply into a choice index (0-based), or None
    # when it cannot be read as an answer at all. Accepts a bare
    # letter ("B", "b", "B)", "b.", "(B)"), a letter with its own
    # choice text ("B) 12"), or the exact choice text ("12",
    # "Oklahoma City"). A letter that disagrees with the choice text
    # after it ("B) 7" when B is 12) is NOT guessed at — it comes back
    # as unparseable so Eirene asks again.
    raw = (text or "").strip()
    if not raw:
        return None
    letters = "ABCD"
    n = len(choices)
    low = raw.lower().strip("\"'").rstrip(".")
    for i, choice in enumerate(choices):
        if low == str(choice).strip().lower().strip("\"'").rstrip("."):
            return i
    m = re.match(r"^\(?\s*([A-Da-d])\s*[\)\.\:\-]*\s*(.*)$", raw)
    if m:
        idx = letters.index(m.group(1).upper())
        rest = (m.group(2) or "").strip()
        if idx < n and (not rest or rest.lower().strip("\"'").rstrip(".") == str(choices[idx]).strip().lower().strip("\"'").rstrip(".")):
            return idx
    return None


def quiz_status(name):
    # What the chat page and the dashboard need: is a quiz running
    # for this student, where are they in it, and what is the current
    # question. A finished quiz reports its score and stops being
    # active.
    quiz = read_quiz()
    questions = quiz.get("questions") or []
    total = len(questions)
    state = read_quiz_state()
    entry = state.get(_norm_name(name))
    if not entry:
        return {"active": False, "total": total, "title": quiz.get("title", "")}
    idx = entry.get("index", 0)
    if entry.get("finished") or idx >= total:
        return {"active": False, "finished": True, "score": entry.get("score", 0),
                "total": total, "answered": len(entry.get("answers") or []),
                "title": quiz.get("title", "")}
    return {"active": True, "index": idx, "score": entry.get("score", 0),
            "total": total, "answered": len(entry.get("answers") or []),
            "title": quiz.get("title", ""),
            "question": format_quiz_question(questions[idx], idx, total)}


def quiz_summary():
    # Every student's quiz record for the dashboard: score, how many
    # answered, finished or still going. Newest first.
    quiz = read_quiz()
    total = len(quiz.get("questions") or [])
    out = []
    for key, entry in read_quiz_state().items():
        out.append({"student": entry.get("student") or key,
                    "score": entry.get("score", 0), "total": total,
                    "answered": len(entry.get("answers") or []),
                    "finished": bool(entry.get("finished")),
                    "stopped": bool(entry.get("stopped")),
                    "started": entry.get("started", ""),
                    "answers": entry.get("answers") or []})
    out.sort(key=lambda e: e.get("started", ""), reverse=True)
    return out


def handle_quiz_chat(name, text):
    # Quiz mode intercept for /api/chat. Returns the reply text when
    # this student has an active quiz, or None when they do not (normal
    # chat then runs untouched). The reply is fully deterministic —
    # the server checks the answer, never the model — so a question
    # can never be mis-marked or lost. Nothing here calls Ollama, so a
    # quiz turn is fast even while other students are chatting.
    entry = quiz_for(name)
    if not entry:
        return None
    quiz = read_quiz()
    questions = quiz.get("questions") or []
    idx = entry.get("index", 0)
    if idx >= len(questions):
        return None
    q = questions[idx]
    total = len(questions)
    given = parse_quiz_answer(text, q.get("choices") or [])
    if given is None:
        # Unparseable: ask again. No mark, no advance, no record —
        # the student just did not give an answer yet.
        reply = ("I didn't quite catch that — please answer with a letter: "
                 "A, B, C, or D.\n\n" + format_quiz_question(q, idx, total))
        log_event({"type": "chat", "name": name, "question": q.get("question", ""),
                   "answer": reply, "needs_check": False})
        return reply
    letters = "ABCD"
    correct = (given == q.get("answer"))
    entry.setdefault("answers", []).append(
        {"q": idx, "given": letters[given], "correct": bool(correct)})
    if correct:
        entry["score"] = entry.get("score", 0) + 1
    entry["index"] = idx + 1
    if correct:
        reply = "That's right! " + (q.get("teaching") or "")
    else:
        right = q.get("choices")[q.get("answer")]
        reply = ("Good try! The answer is %s) %s. %s"
                 % (letters[q.get("answer")], right, q.get("teaching") or ""))
    if entry["index"] >= total:
        # Done. Celebrate the effort, never a grade: the score goes
        # to the teacher's dashboard only, not to the child.
        entry["finished"] = True
        reply += ("\n\nYou did it — you finished all %d questions! "
                  "Great thinking today. I'm proud of how hard you worked on these."
                  % total)
        log_event({"type": "quiz", "name": name, "score": entry.get("score", 0),
                   "total": total})
    else:
        reply += ("\n\nHere is your next question:\n\n"
                  + format_quiz_question(questions[entry["index"]], entry["index"], total))
    state = read_quiz_state()
    state[_norm_name(name)] = entry
    save_quiz_state(state)
    log_event({"type": "chat", "name": name, "question": q.get("question", ""),
               "answer": reply, "needs_check": False})
    return reply


# Words that carry no topic meaning. The word-overlap guard drops
# these before comparing, so a question like "What is it?" can never
# match the topic on "is"/"it" alone.
_TOPIC_STOPWORDS = frozenset("""
how do does did you your what is are was were the a an to by in on of and
or for with can could would should i me my it its this that there here
when where why who please tell about from at as be been have has had will
if then so but not no yes get give just
""".split())


def _content_words(text):
    # Lowercase, split on anything that is not a letter or a digit
    # ("two-digit" -> "two", "digit"), drop stopwords. Numbers count
    # as words ("100").
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return set(w for w in words if w not in _TOPIC_STOPWORDS)


def _shares_topic_word(question, topic):
    # Deterministic on-topic check: True when the question and the
    # topic string share any content word. Used by the off-topic judge
    # so word-overlap cases never reach the 3B model, which still
    # answers NO on them even with the step in the topic string.
    # False for stopword-only or empty questions, and when nothing
    # overlaps -- those still go to the model call, exactly as before.
    if not (question or "").strip() or not (topic or "").strip():
        return False
    return bool(_content_words(question) & _content_words(topic))


# Deterministic per-subject keywords, picked by Nicole. Lists may
# overlap (e.g. "story" in Writing and Reading); the guard uses only
# the picked subject's list. "tell" is in the Language list as she
# wrote it, but it is also a stopword, so it never matches -- harmless.
# Science also carries common animal names: the list as written names
# "animal" but no animal itself, so a K-4 question naming the animal
# ("How many legs does a spider have?") would never match.
SUBJECT_KEYWORDS = {
    "Language": frozenset("word words sentence sentences letter letters sound sounds speak speaking talk talking language say saying tell telling".split()),
    "Writing": frozenset("write writing wrote sentence sentences story stories letter letters spell spelling pencil paper journal author".split()),
    "Reading": frozenset("read reading book books story stories page pages chapter character author".split()),
    "Science": frozenset("plant plants animal animals spider spiders insect insects bug bugs bee bees butterfly butterflies bird birds fish dog dogs cat cats frog frogs snake snakes worm worms leg legs water sky sun moon star stars earth weather season seasons rain snow cloud clouds leaf leaves tree trees rock rocks soil air light shadow shadows science living grow growing".split()),
    "Art": frozenset("draw drawing paint painting color colors picture pictures crayon crayons art craft make making colour colours".split()),
    "Math": frozenset("add adding subtract subtracting plus minus count counting number numbers tens ones hundreds digit digits sum total multiply multiplying divide dividing times equal equals more less half double math".split()),
    "Social Studies": frozenset("family community helper helpers map maps town city country flag holiday history people job jobs school neighborhood".split()),
    "Music": frozenset("song songs sing singing music instrument instruments rhythm beat dance dancing".split()),
    "PE": frozenset("run running jump jumping exercise game games ball sport sports move moving body play playing".split()),
    "Other": frozenset(),
}


def _subject_keyword_hit(question, subject):
    # Deterministic in-subject check: True when the question contains
    # a keyword of the picked subject (same tokenization as the
    # word-overlap guard). Math also matches any digit, so
    # "What is 7 + 5?" hits Math on the digit alone. No subject
    # picked, or a subject with no keywords (Other), -> False.
    if not (subject or "").strip() or not (question or "").strip():
        return False
    subject = subject.strip()
    if subject == "Math" and any(c.isdigit() for c in question):
        return True
    keys = SUBJECT_KEYWORDS.get(subject)
    if not keys:
        return False
    return bool(_content_words(question) & keys)


def _judge_exchange(name, question, topic):
    # Runs AFTER the student's reply was already sent, in a background
    # thread, so it can never slow the student down. Fails open: any
    # error (Ollama down, timeout, odd answer) means no flag.
    # Only runs when a topic is set — no topic means free time, and free
    # time is never flagged.
    if not topic or not (question or "").strip():
        return
    safe_topic = topic.replace("'", "")
    safe_q = (question or "").replace("'", "")
    try:
        # --- off-topic? A tiny yes/no model call. ---
        # Deterministic guard first: if the question shares any content
        # word with the subject (picked subject, topic, plan title, any
        # step), or hits a keyword of the picked subject, it is
        # on-topic and the model call is skipped entirely. The 3B judge
        # still answers NO on word-overlap cases even with the step in
        # the topic string, so the guard -- not the model -- decides
        # those. Cheating and struggling below still run.
        if not _shares_topic_word(question, topic) and not _subject_keyword_hit(question, read_subject()):
            prompt = ("Answer with only YES or NO. Is the following student question "
                      "about the school topic '" + safe_topic + "'? Student question: '"
                      + safe_q + "'")
            req = urllib.request.Request(
                OLLAMA_URL,
                data=json.dumps({"model": "eirene",
                                 "messages": [{"role": "user", "content": prompt}],
                                 "stream": False,
                                 "options": {"num_predict": 5, "temperature": 0}}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
            verdict = ((result.get("message") or {}).get("content", "") or "").strip().upper()
            if verdict.startswith("NO"):
                save_flag(name, "off-topic", question)
    except Exception:
        pass
    try:
        # --- cheating? Fast phrase check, then a tiny model call. ---
        # Same rules as off-topic: background only, fail open, teacher-only.
        low_q = (question or "").lower()
        if any(p in low_q for p in CHEAT_PHRASES):
            save_flag(name, "cheating", question)
        else:
            prompt = ("Answer with only YES or NO. Is the student trying to get "
                      "you to just give them the answer or do their homework for "
                      "them, instead of learning it? Student question: '"
                      + safe_q + "'")
            req = urllib.request.Request(
                OLLAMA_URL,
                data=json.dumps({"model": "eirene",
                                 "messages": [{"role": "user", "content": prompt}],
                                 "stream": False,
                                 "options": {"num_predict": 5, "temperature": 0}}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
            verdict = ((result.get("message") or {}).get("content", "") or "").strip().upper()
            if verdict.startswith("YES"):
                save_flag(name, "cheating", question)
    except Exception:
        pass
    try:
        # --- struggling? Plain Python over the log, no model call. ---
        # Rule: 2+ wrong-verdict exchanges in the student's last 5 chats,
        # or 2+ "I'm stuck" presses in the last 10 minutes.
        events = read_log()
        chats = [e for e in events if e.get("type") == "chat"
                 and _norm_name(e.get("name")) == _norm_name(name)]
        wrong = sum(1 for e in chats[-5:] if e.get("needs_check"))
        if wrong >= 2:
            save_flag(name, "struggling",
                      str(wrong) + " wrong answers in the last 5 questions")
            return
        now = datetime.now()
        stucks = [e for e in events if e.get("type") == "stuck"
                  and _norm_name(e.get("name")) == _norm_name(name)]
        recent = 0
        for e in stucks:
            try:
                if now - datetime.fromisoformat(e["time"]) < timedelta(minutes=10):
                    recent += 1
            except ValueError:
                pass
        if recent >= 2:
            save_flag(name, "struggling",
                      "pressed \"I'm stuck\" " + str(recent) + " times in 10 minutes")
    except Exception:
        pass

# ---- Deterministic teaching + arithmetic layer (K-4) ----
import re
# The 3B model cannot reliably count, bind a bare-number student answer to
# the right question, or end every reply with a question. This layer checks
# Eirene's reply with plain Python and fixes it before it reaches the
# student. It only acts on patterns it can compute exactly; everything else
# passes through untouched.
from decimal import Decimal
from fractions import Fraction

_WORD_NUM = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100,
}


def _dec(s):
    try:
        return Decimal(str(s))
    except Exception:
        return None


def _fmt_dec(d):
    # Decimal -> plain string, no trailing zeros ("5.75", "12", "33").
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _fmt_frac(fr):
    if fr.denominator == 1:
        return str(fr.numerator)
    return "%d/%d" % (fr.numerator, fr.denominator)


_SEASONS = ["winter", "spring", "summer", "fall"]  # cycle order


def _norm_season(s):
    """'autumn' == 'fall'; anything else lowercased as-is."""
    s = (s or "").strip().lower()
    return "fall" if s == "autumn" else s


def _season_in(text):
    """The (first) season name in text, normalized, or None."""
    m = re.search(r"\b(winter|spring|summer|fall|autumn)\b", (text or "").lower())
    return _norm_season(m.group(1)) if m else None


def _split_sentences(text):
    """Split text into sentences on '. ', '! ' or '? ' (and newlines).
    Used for BOTH sides of a follow-up: the question she just asked
    (last sentence) and the answer part (before the follow-up question).
    Splitting only on '. ' mis-binds when a statement ends in '!'
    ("So, 2 + 1 is 3! Now you try: what is 2 + 2?" — the question is
    2 + 2, but '. '-only splitting keeps the whole thing and the
    arithmetic in the earlier sentence wins). Decimal points ("3.5")
    and times ("9:45") have no space after them, so they never split."""
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _count_on(start, steps):
    # Counting ON from start by `steps`: the list must NOT include start.
    # 7 + 5 -> "8, 9, 10, 11, 12" (5 numbers, ends at 12).
    return ", ".join(str(start + i) for i in range(1, steps + 1))


def _count_down(start, steps):
    return ", ".join(str(start - i) for i in range(1, steps + 1))


def _numbers_in(text):
    """All numbers (digits, decimals, fractions, number words) in TEXT
    ORDER — so the last number is the one the sentence ends on, not a
    word-number that appeared earlier ("Count one more, 9" -> 9, not 1)."""
    out = []
    for m in re.finditer(r"\d+/\d+|\d+(?:\.\d+)?|[a-z]+", (text or "").lower()):
        tok = m.group(0)
        if "/" in tok:
            try:
                out.append(Fraction(tok))
            except Exception:
                pass
        elif tok[0].isdigit():
            d = _dec(tok)
            if d is not None:
                out.append(d)
        elif tok in _WORD_NUM:
            out.append(Decimal(_WORD_NUM[tok]))
    return out


def _parse_duration(text):
    """'1 hour 30 minutes' -> 90 (total minutes); '45 minutes' -> 45;
    'an hour and a half' -> 90; 'half an hour' -> 30. None if no duration."""
    t = (text or "").lower()
    if "hour and a half" in t or "an hour and a half" in t:
        return Decimal(90)
    if "half an hour" in t:
        return Decimal(30)
    m = re.findall(r"(\d+)\s*hours?\s*(?:(\d+)\s*minutes?)?", t)
    if m:
        h, mins = m[-1]
        return Decimal(int(h) * 60 + int(mins or 0))
    m = re.findall(r"(\d+)\s*minutes", t)
    if m:
        return Decimal(int(m[-1]))
    return None


def _last_number(text):
    nums = _numbers_in(text)
    return nums[-1] if nums else None


_FRAC_DENOM = {"half": 2, "halves": 2, "quarter": 4, "quarters": 4,
               "third": 3, "thirds": 3, "fourth": 4, "fourths": 4,
               "fifth": 5, "fifths": 5, "sixth": 6, "sixths": 6,
               "eighth": 8, "eighths": 8}


def _word_frac(s):
    """'one half' -> Fraction(1, 2); 'three quarters' -> Fraction(3, 4)."""
    parts = (s or "").strip().split()
    if len(parts) != 2:
        return None
    num = _WORD_NUM.get(parts[0])
    den = _FRAC_DENOM.get(parts[1])
    if num is None or den is None:
        return None
    return Fraction(num, den)


def _frac_add_result(f1, f2):
    from math import gcd
    fr = f1 + f2
    lcm = f1.denominator * f2.denominator // gcd(f1.denominator, f2.denominator)
    n1 = f1.numerator * lcm // f1.denominator
    n2 = f2.numerator * lcm // f2.denominator
    work = ("%s is the same as %d/%d. %d/%d + %d/%d = %s."
            % (_fmt_frac(f1), n1, lcm, n1, lcm, n2, lcm, _fmt_frac(fr)))
    return {"kind": "fracadd", "value": fr, "value_str": _fmt_frac(fr),
            "problem": "%s + %s" % (_fmt_frac(f1), _fmt_frac(f2)),
            "working": work,
            "answer_sentence": "%s plus %s is %s." % (_fmt_frac(f1), _fmt_frac(f2), _fmt_frac(fr)),
            "followup": "Now you try: what is 1/4 + 1/4?"}


def compute_answer(q):
    """Parse a K-4 question. Returns a dict or None if not computable.

    Keys: kind, value (Decimal/Fraction/str), value_str, problem,
    working, answer_sentence, followup.
    """
    t = (q or "").lower()
    m = None

    # Fingers on a hand: one hand = 5, two hands = 10. Checked first so a
    # multi-sentence fallback ("So 2 + 1 is 3. How many fingers...?") does
    # not answer the arithmetic in the earlier sentence instead.
    if "finger" in t:
        if "two hands" in t or "both hands" in t:
            return {"kind": "fingers", "value": Decimal(10), "value_str": "10",
                    "problem": "fingers on two hands",
                    "working": "Count them: 5 on one hand and 5 on the other — 5 + 5 = 10.",
                    "answer_sentence": "You have 10 fingers on two hands.",
                    "followup": "Now you try: how many fingers do you have on one hand?"}
        return {"kind": "fingers", "value": Decimal(5), "value_str": "5",
                "problem": "fingers on one hand",
                "working": "Count them: thumb, pointer, middle, ring, pinky — that is 5.",
                "answer_sentence": "You have 5 fingers on one hand.",
                "followup": "Now you try: how many fingers do you have on two hands?"}

    # Seasons: "what season comes after X" / "before X". Checked early
    # (the word "season" never collides with arithmetic).
    m = re.search(r"season comes after\s+(summer|fall|autumn|winter|spring)", t)
    if m:
        x = _norm_season(m.group(1))
        y = _SEASONS[(_SEASONS.index(x) + 1) % 4]
        return {"kind": "season", "value": y, "value_str": y,
                "problem": "season after %s" % x,
                "working": "The seasons go in order: winter, spring, summer, fall, then winter again. After %s comes %s." % (x, y),
                "answer_sentence": "The season after %s is %s." % (x, y),
                "followup": "Now you try: what season comes after %s?" % y}
    m = re.search(r"season comes before\s+(summer|fall|autumn|winter|spring)", t)
    if m:
        x = _norm_season(m.group(1))
        y = _SEASONS[(_SEASONS.index(x) - 1) % 4]
        return {"kind": "season", "value": y, "value_str": y,
                "problem": "season before %s" % x,
                "working": "The seasons go in order: winter, spring, summer, fall, then winter again. Before %s comes %s." % (x, y),
                "answer_sentence": "The season before %s is %s." % (x, y),
                "followup": "Now you try: what season comes before %s?" % y}

    # A rectangle L long and W wide -> area L*W
    m = re.search(r"rectangle.*?(\d+)\s*(?:long|by).*?(\d+)\s*wide", t)
    if m:
        L, W = int(m.group(1)), int(m.group(2))
        v = L * W
        return {"kind": "area", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (L, W),
                "working": "Area is length times width: %d x %d = %d square units." % (L, W, v),
                "answer_sentence": "The area is %d square units." % v,
                "followup": "Now you try: a rectangle is 4 long and 3 wide. What is its area?"}

    # Train leaves at H:MM, arrives at H:MM -> elapsed time
    m = re.search(r"leaves? at\s*(\d+):(\d+).*?arrives? at\s*(\d+):(\d+)", t)
    if m:
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        mins = (h2 * 60 + m2) - (h1 * 60 + m1)
        h, r = divmod(mins, 60)
        if h and r:
            vs = "%d hour%s %d minutes" % (h, "s" if h > 1 else "", r)
            work = ("From %d:%02d to %d:%02d is %d hour%s. Then %d minutes more to %d:%02d."
                    % (h1, m1, h2, m1, h, "s" if h > 1 else "", r, h2, m2))
        elif h:
            vs = "%d hour%s" % (h, "s" if h > 1 else "")
            work = "From %d:%02d to %d:%02d is %d hour%s." % (h1, m1, h2, m2, h, "s" if h > 1 else "")
        else:
            vs = "%d minutes" % r
            work = "From %d:%02d to %d:%02d is %d minutes." % (h1, m1, h2, m2, r)
        return {"kind": "elapsed", "value": Decimal(mins), "value_str": vs,
                "problem": "%d:%02d to %d:%02d" % (h1, m1, h2, m2),
                "working": work,
                "answer_sentence": "The trip takes %s." % vs,
                "followup": "Now you try: a train leaves at 1:15 and arrives at 2:45. How long is the trip?"}

    # Clock: big hand on B, little hand on L. The little hand gives the
    # hour (12 means 12); the big hand gives the minutes, B x 5
    # (12 means 0). Times are encoded H + MM/100, so an o'clock value
    # stays a plain integer and a digital answer compares directly.
    # (The old code ignored the big hand and always said "L o'clock",
    # so 5:45 read as "5 o'clock" and a wrong verdict passed —
    # retest attempt 1, G1-10, 2026-11-10.)
    m = re.search(r"big hand is on\s*(\d+).*?little hand is on\s*(\d+)", t)
    if m:
        big, little = int(m.group(1)), int(m.group(2))
        mins = (big % 12) * 5
        if mins == 0:
            return {"kind": "clock", "value": Decimal(little), "value_str": "%d o'clock" % little,
                    "problem": "big hand %d, little hand %d" % (big, little),
                    "working": ("The little hand shows the hour and the big hand shows the minutes. "
                                "The big hand is on %d, so it is o'clock, and the little hand is on %d."
                                % (big, little)),
                    "answer_sentence": "The time is %d o'clock." % little,
                    "followup": "Now you try: the big hand is on 12 and the little hand is on 6. What time is it?"}
        value = Decimal(little) + Decimal(mins) / Decimal(100)
        return {"kind": "clock", "value": value, "value_str": "%d:%02d" % (little, mins),
                "problem": "big hand %d, little hand %d" % (big, little),
                "working": ("The little hand shows the hour and the big hand shows the minutes. "
                            "The big hand is on %d, so it is %d minutes past the hour, "
                            "and the little hand is on %d." % (big, mins, little)),
                "answer_sentence": "The time is %d:%02d." % (little, mins),
                "followup": "Now you try: the big hand is on 6 and the little hand is on 9. What time is it?"}

    # Pizza: eat E slices of T equal slices -> fraction E/T
    m = re.search(r"(?:eat|ate)\s*(\d+)\s*slices?.*?(\d+)\s*equal slices", t)
    if m:
        e, tot = int(m.group(1)), int(m.group(2))
        fr = Fraction(e, tot)
        return {"kind": "pizza", "value": fr, "value_str": _fmt_frac(fr),
                "problem": "%d of %d slices" % (e, tot),
                "working": "%d out of %d slices is %s of the pizza." % (e, tot, _fmt_frac(fr)),
                "answer_sentence": "You ate %s of the pizza." % _fmt_frac(fr),
                "followup": "Now you try: you eat 3 slices of a pizza cut into 8 equal slices. What fraction did you eat?"}

    # Fraction addition: a/b + c/d (digits or words: "one half plus one quarter")
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*\+\s*(\d+)\s*/\s*(\d+)", t)
    if not m:
        m = re.search(r"((?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths))\s*(?:\+|plus)\s*((?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths))", t)
        if m:
            f1, f2 = _word_frac(m.group(1)), _word_frac(m.group(2))
            if f1 is not None and f2 is not None:
                return _frac_add_result(f1, f2)
    if m:
        a, b, c, d = (int(x) for x in m.groups())
        return _frac_add_result(Fraction(a, b), Fraction(c, d))

    # Money: costs C cents, pay with P cents -> change P - C
    # (either order: "costs 25, pay with 50" or "pay with 75, costs 30")
    m = re.search(r"costs?\s*(\d+)\s*cents?.*?pay with\s*(\d+)", t)
    if not m:
        m = re.search(r"pay with\s*(\d+).*?costs?\s*(\d+)", t)
        if m:
            p, c = int(m.group(1)), int(m.group(2))
            m = None  # reuse the block below with (c, p) order
            v = p - c
            return {"kind": "money", "value": Decimal(v), "value_str": str(v),
                    "problem": "%d - %d" % (p, c),
                    "working": "%d - %d = %d cents." % (p, c, v),
                    "answer_sentence": "You get %d cents in change." % v,
                    "followup": "Now you try: a pencil costs 25 cents. You pay with 75 cents. How much change do you get?"}
    if m:
        c, p = int(m.group(1)), int(m.group(2))
        v = p - c
        return {"kind": "money", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (p, c),
                "working": "%d - %d = %d cents." % (p, c, v),
                "answer_sentence": "You get %d cents in change." % v,
                "followup": "Now you try: a pencil costs 25 cents. You pay with 75 cents. How much change do you get?"}

    # Pizza: "eat N slices out of T" -> N/T
    m = re.search(r"(?:eat|ate)\s*(\d+)\s*slices?\s*out of\s*(\d+)", t)
    if m:
        e, tot = int(m.group(1)), int(m.group(2))
        fr = Fraction(e, tot)
        return {"kind": "pizza", "value": fr, "value_str": _fmt_frac(fr),
                "problem": "%d of %d slices" % (e, tot),
                "working": "%d out of %d slices is %s of the pizza." % (e, tot, _fmt_frac(fr)),
                "answer_sentence": "You ate %s of the pizza." % _fmt_frac(fr),
                "followup": "Now you try: you eat 3 slices of a pizza cut into 8 equal slices. What fraction did you eat?"}

    # "which number is bigger, A or B" -> max; "...smaller..." -> min
    m = re.search(r"which .*?bigger,?\s*(\d+)\s*(?:or|,)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        big, small = max(a, b), min(a, b)
        nums = ", ".join(str(x) for x in range(small, big + 1))
        return {"kind": "bigger", "value": Decimal(big), "value_str": str(big),
                "problem": "bigger of %d, %d" % (a, b),
                "working": "Count up from %d: %s — %d is bigger." % (small, nums, big),
                "answer_sentence": "%d is bigger than %d." % (big, small),
                "followup": "Now you try: which number is bigger, %d or %d?" % (big, big + 2)}
    m = re.search(r"which .*?smaller,?\s*(\d+)\s*(?:or|,)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        big, small = max(a, b), min(a, b)
        return {"kind": "smaller", "value": Decimal(small), "value_str": str(small),
                "problem": "smaller of %d, %d" % (a, b),
                "working": "%d is smaller than %d." % (small, big),
                "answer_sentence": "%d is smaller than %d." % (small, big),
                "followup": "Now you try: which number is smaller, %d or %d?" % (small, big)}

    # Word problems (K-4 phrasing — Run 2: Eirene answered "3 pencils + 2"
    # to a "3 apples, get 1 more" question and the layer had no pattern).
    # "have A ... get B more" -> A + B
    m = re.search(r"have\s*(\d+).*?get[s]?\s*(\d+)\s*more", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a + b
        work = ("Count on from %d: %s. So %d + %d = %d." % (a, _count_on(a, b), a, b, v)
                if b <= 10 else "%d + %d = %d." % (a, b, v))
        return {"kind": "add", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + %d" % (a, b), "working": work,
                "answer_sentence": "%d + %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d apples. You get %d more. How many apples do you have now?" % (a + 1, b)}
    # "have A ... add B more" -> A + B
    m = re.search(r"have\s*(\d+).*?add\s*(\d+)\s*more", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a + b
        work = ("Count on from %d: %s. So %d + %d = %d." % (a, _count_on(a, b), a, b, v)
                if b <= 10 else "%d + %d = %d." % (a, b, v))
        return {"kind": "add", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + %d" % (a, b), "working": work,
                "answer_sentence": "%d + %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d apples. You get %d more. How many do you have now?" % (a + 1, b)}
    # "A ... take away B" -> A - B
    m = re.search(r"(\d+).*?take[s]?\s*away\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d pencils. You take away %d. How many are left?" % (a + 1, b)}
    # "A ... take B ... out" -> A - B ("take 2 pencils out")
    m = re.search(r"(\d+).*?take\s*(\d+).*?\bout\b", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d pencils. You take %d out. How many are left?" % (a + 1, b)}
    # "what number comes after N" / "what comes after N" -> N + 1
    m = re.search(r"comes? after\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        v = n + 1
        return {"kind": "after", "value": Decimal(v), "value_str": str(v),
                "problem": "%d + 1" % n,
                "working": "Count on from %d: %d. So the number after %d is %d." % (n, v, n, v),
                "answer_sentence": "The number after %d is %d." % (n, v),
                "followup": "Now you try: what number comes after %d?" % v}
    # "A ... give B to ..." -> A - B
    m = re.search(r"(\d+).*?give\s*(\d+)\s*to", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a - b
        work = ("Count down from %d: %s. So %d - %d = %d." % (a, _count_down(a, b), a, b, v)
                if b <= 10 else "%d - %d = %d." % (a, b, v))
        return {"kind": "sub", "value": Decimal(v), "value_str": str(v),
                "problem": "%d - %d" % (a, b), "working": work,
                "answer_sentence": "%d - %d = %d." % (a, b, v),
                "followup": "Now you try: you have %d crayons. You give %d to a friend. How many are left?" % (a + 1, b)}

    # "N more than M" -> M + N
    m = re.search(r"(\d+(?:\.\d+)?)\s*more than\s*(\d+(?:\.\d+)?)", t)
    if m:
        n, base = _dec(m.group(1)), _dec(m.group(2))
        v = base + n
        return {"kind": "morethan", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s + %s" % (_fmt_dec(base), _fmt_dec(n)),
                "working": "%s + %s = %s." % (_fmt_dec(base), _fmt_dec(n), _fmt_dec(v)),
                "answer_sentence": "%s more than %s is %s." % (_fmt_dec(n), _fmt_dec(base), _fmt_dec(v)),
                "followup": "Now you try: what is %s more than %s?" % (_fmt_dec(n), _fmt_dec(base + 1))}

    # "how many tens in N" -> N // 10
    m = re.search(r"how many tens (?:are )?in\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        v = n // 10
        tens = ", ".join(str(10 * i) for i in range(1, v + 1))
        return {"kind": "tens", "value": Decimal(v), "value_str": str(v),
                "problem": "tens in %d" % n,
                "working": "Count by tens: %s — that is %d tens." % (tens, v),
                "answer_sentence": "There are %d tens in %d." % (v, n),
                "followup": "Now you try: how many tens are in %d?" % (n + 10)}

    # "half of N" -> N / 2
    m = re.search(r"half of\s*(\d+(?:\.\d+)?)", t)
    if m:
        n = _dec(m.group(1))
        v = n / 2
        return {"kind": "half", "value": v, "value_str": _fmt_dec(v),
                "problem": "half of %s" % _fmt_dec(n),
                "working": "Half means two equal parts. %s split into two equal parts is %s and %s." % (_fmt_dec(n), _fmt_dec(v), _fmt_dec(v)),
                "answer_sentence": "Half of %s is %s." % (_fmt_dec(n), _fmt_dec(v)),
                "followup": "Now you try: what is half of %s?" % _fmt_dec(n + 2)}

    # "G groups of P" -> G * P
    m = re.search(r"(\d+)\s*groups? of\s*(\d+)", t)
    if m:
        g, p = int(m.group(1)), int(m.group(2))
        v = g * p
        parts = " + ".join([str(p)] * g)
        return {"kind": "groups", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (g, p),
                "working": "%d groups of %d is %s = %d." % (g, p, parts, v),
                "answer_sentence": "There are %d in all." % v,
                "followup": "Now you try: there are %d groups of %d apples. How many apples in all?" % (g + 1, p)}

    # Plain arithmetic: a + b, a - b, a x b, a / b (words or symbols)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+|plus)\s*(\d+(?:\.\d+)?)", t)
    if m:
        a, b = _dec(m.group(1)), _dec(m.group(2))
        v = a + b
        if a == a.to_integral_value() and b == b.to_integral_value() and b <= 10 and a <= 100:
            work = "Count on from %s: %s. So %s + %s = %s." % (_fmt_dec(a), _count_on(int(a), int(b)), _fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        elif a == a.to_integral_value() and b == b.to_integral_value():
            at, ao, bt, bo = int(a) // 10 * 10, int(a) % 10, int(b) // 10 * 10, int(b) % 10
            work = ("Add the tens first: %d + %d = %d. Then the ones: %d + %d = %d. "
                    "%d + %d = %s." % (at, bt, at + bt, ao, bo, ao + bo, at + bt, ao + bo, _fmt_dec(v)))
        else:
            work = "%s + %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        return {"kind": "add", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s + %s" % (_fmt_dec(a), _fmt_dec(b)),
                "working": work,
                "answer_sentence": "%s + %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v)),
                "followup": "Now you try: what is %s + %s?" % (_fmt_dec(a + 1), _fmt_dec(b))}
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|minus)\s*(\d+(?:\.\d+)?)", t)
    if m:
        a, b = _dec(m.group(1)), _dec(m.group(2))
        v = a - b
        if a == a.to_integral_value() and b == b.to_integral_value() and b <= 10:
            work = "Count down from %s: %s. So %s - %s = %s." % (_fmt_dec(a), _count_down(int(a), int(b)), _fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        elif a == a.to_integral_value() and b == b.to_integral_value():
            bt = int(b) // 10 * 10
            work = ("Take away the tens first: %s - %d = %s. Then take away %d more: %s - %d = %s."
                    % (_fmt_dec(a), bt, _fmt_dec(a - bt), int(b) % 10, _fmt_dec(a - bt), int(b) % 10, _fmt_dec(v)))
        else:
            work = "%s - %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v))
        return {"kind": "sub", "value": v, "value_str": _fmt_dec(v),
                "problem": "%s - %s" % (_fmt_dec(a), _fmt_dec(b)),
                "working": work,
                "answer_sentence": "%s - %s = %s." % (_fmt_dec(a), _fmt_dec(b), _fmt_dec(v)),
                "followup": "Now you try: what is %s - %s?" % (_fmt_dec(a + 1), _fmt_dec(b))}
    m = re.search(r"(\d+)\s*(?:x|times|\*|×)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        v = a * b
        if a <= 10 and b <= 10:
            parts = " + ".join([str(b)] * a)
            work = "%d groups of %d is %s = %d." % (a, b, parts, v)
        else:
            at, ao = a // 10 * 10, a % 10
            work = "%d x %d is %d x %d = %d, plus %d x %d = %d. %d + %d = %d." % (a, b, at, b, at * b, ao, b, ao * b, at * b, ao * b, v)
        return {"kind": "mul", "value": Decimal(v), "value_str": str(v),
                "problem": "%d x %d" % (a, b),
                "working": work,
                "answer_sentence": "%d x %d = %d." % (a, b, v),
                "followup": "Now you try: what is %d times %d?" % (a, b + 1)}
    m = re.search(r"(\d+)\s*(?:÷|divided by|/)\s*(\d+)", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a % b:
            return None
        v = a // b
        counts = ", ".join(str(b * i) for i in range(1, v + 1))
        work = "How many %ds make %d? %s — that is %d groups. So %d ÷ %d = %d." % (b, a, counts, v, a, b, v)
        return {"kind": "div", "value": Decimal(v), "value_str": str(v),
                "problem": "%d ÷ %d" % (a, b),
                "working": work,
                "answer_sentence": "%d ÷ %d = %d." % (a, b, v),
                "followup": "Now you try: what is %d divided by %d?" % (a + b, b)}
    return None


# One-line explanations + follow-ups for the non-math K-4 questions.
# Used only when Eirene's reply is a bare answer with no teaching.
# 4th element: a word that, if already in her reply, means the explanation
# is already there — do not prepend a duplicate (Run 2 Q1 doubled the
# finger-counting because her reply already had it).
TEACHING_MAP = [
    ("finger", "Let's count them: thumb, pointer, middle, ring, pinky — that is 5 fingers on one hand.",
     "Now you try: how many fingers do you have on two hands?", "thumb"),
    ("bigger", "Count up from the smaller number to the bigger one. From 4: 5, 6, 7, 8, 9 — 9 is bigger.",
     "Now you try: which number is bigger, 3 or 7?", "count"),
    ("mia's bike", "The story says: 'Mia has a red bike.'",
     "Now you try: what does Mia like to watch?", "red"),
    ("where does mia", "The story says: 'Every morning she rides it to the park.'",
     "Now you try: what does Mia see at the park?", "park"),
    ("animals", "The story says: 'At the park she sees ducks in the pond.'",
     "Now you try: what do the ducks do in the pond?", "ducks"),
    ("season", "The seasons go spring, summer, fall, winter — fall comes after summer.",
     "Now you try: what season comes after fall?", "fall"),
    ("plants need", "Plants need water and sunlight to grow. Water helps them drink, and sunlight helps them make food.",
     "Now you try: name one more thing plants need to grow.", "sunlight"),
    ("ice", "Ice is frozen water. It keeps its shape, so it is a solid.",
     "Now you try: what happens to ice when it gets warm?", "solid"),
    ("bees make", "Bees make honey in their hive.",
     "Now you try: where do bees live?", "honey"),
]

_NEG_VERDICT = ["but wait", "not quite", "that's wrong", "that is wrong",
                "that's not right", "that is not right", "incorrect",
                "mistake", "you're wrong", "you are wrong",
                "let's try again", "not quite right", "might be wrong",
                "could be wrong", "that's not it", "that is not it",
                "good try", "you're close", "you are close", "so close",
                "you're almost", "you are almost"]
# NOTE: "good try" is consolation for a wrong answer — it IS a negative
# verdict ("Good try — the answer is X, not Y").
# NOTE: bare "mistake" (not just "made a mistake") — Run 2 caught Eirene
# saying "I think there might be a mistake!" to a CORRECT student answer
# (5 for 3+2). Hedged verdicts are still verdicts.
# NOTE: "the correct answer is" is deliberately NOT a negative-verdict
# phrase — Eirene says it in correct verdicts too ("So, the correct
# answer is 4. Well done!"). Treating it as negative caused false fixes.
_POS_VERDICT = ["you're right", "you are right", "you're correct",
                "you are correct", "that's right", "that is right",
                "absolutely right", "well done", "great job"]


def _verdict(reply):
    low = (reply or "").lower()
    if any(p in low for p in _NEG_VERDICT):
        return "neg"
    if any(p in low for p in _POS_VERDICT):
        return "pos"
    return None


def _num_equal(a, b):
    """Plain Decimal/Fraction equality (unlike _values_equal, takes two
    values, not a value and a comp dict). Season names compare as
    normalized strings (autumn == fall)."""
    if a is None or b is None:
        return None
    if isinstance(a, str) or isinstance(b, str):
        if not (isinstance(a, str) and isinstance(b, str)):
            return False
        return _norm_season(a) == _norm_season(b)
    if isinstance(a, Fraction) and isinstance(b, Fraction):
        return a == b
    try:
        fa = Fraction(a) if isinstance(a, Fraction) else Decimal(a)
        fb = Fraction(b) if isinstance(b, Fraction) else Decimal(b)
        if isinstance(fa, Fraction) or isinstance(fb, Fraction):
            return Fraction(fa) == Fraction(fb)
        return fa == fb
    except Exception:
        return False


def _verdict2(answer, comp, student_num):
    """Verdict for a follow-up reply: explicit phrases first; otherwise
    judge by the answer she states — if it matches the student's number
    she is agreeing with them, if it differs she is disagreeing.
    (Catches 'So 12 - 8 is 5, not 4' style verdicts, which carry no
    'wrong/close/mistake' wording at all.)"""
    v = _verdict(answer)
    if v is not None:
        return v
    stated = _stated_answer(answer, comp)
    if stated is None:
        return None
    if _num_equal(stated, student_num) is True:
        return "pos"
    return "neg"


def _answer_part(reply):
    """Eirene's reply minus a trailing follow-up question, so the numbers
    in the follow-up (e.g. 'what is 8 + 4?') are never mistaken for the
    answer she just gave."""
    text = (reply or "").strip()
    if not text.endswith("?"):
        return text
    # Drop the trailing question sentence (the follow-up). Boundaries are
    # ". ", "! " or "? " — splitting only on ". " lost the answer when a
    # statement ended in "!" ("...the hour is 12! Now you try: ...?").
    sents = _split_sentences(text)
    if len(sents) <= 1:
        return ""
    return " ".join(sents[:-1])


def _stated_answer(reply, comp):
    """The number Eirene states as her answer, from the part of her reply
    before any follow-up question. Returns Decimal/Fraction/str or None."""
    head = _answer_part(reply)
    # Cut at "but you said ..." — everything after it QUOTES THE STUDENT's
    # answer ("the answer is 1 hour 15 minutes, but you said 1 hour 30
    # minutes"): her stated answer is 1h15m, not the quoted 1h30m. Without
    # this cut the last-number/last-duration read picks up the student's
    # number and the layer thinks she agreed with them.
    head = re.split(r"\bbut you said\b|\byou answered\b|\byou wrote\b",
                    head, flags=re.IGNORECASE)[0]
    kind = comp["kind"] if comp else None
    if kind == "season":
        # Her asserted answer wins ("the correct answer is spring" beats
        # the "winter comes after fall" she affirmed just before it —
        # attempt 10 S-30 follow-up). Then "after X comes Y". Otherwise
        # do NOT guess: a reply that lists the whole order ("1. Summer,
        # 2. Autumn, 3. Winter, 4. Spring") would misread as its last
        # season, so return None and leave it unjudged.
        am = re.findall(r"(?:correct answer is|answer is)\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if am:
            return _norm_season(am[-1])
        m = re.search(r"after\s+(winter|spring|summer|fall|autumn)\s+comes\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        m = re.search(r"comes after\s+(winter|spring|summer|fall|autumn)\s+is\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        m = re.search(r"after\s+(winter|spring|summer|fall|autumn)\s+is\s+(winter|spring|summer|fall|autumn)\b", head, flags=re.IGNORECASE)
        if m:
            return _norm_season(m.group(2))
        return None
    if kind == "elapsed":
        # Take the LAST duration in the reply — the working mentions
        # intermediate durations ("From 1:15 to 2:15 is 1 hour") before
        # the final answer ("the answer is 1 hour 30 minutes").
        d = _parse_duration(head)
        return d
    if kind in ("pizza", "fracadd"):
        frs = re.findall(r"\d+/\d+", head)
        if frs:
            try:
                return Fraction(frs[-1])
            except Exception:
                pass
        # Word fractions: "two eighths", "a quarter", "one half".
        wf = re.findall(r"(?:one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:half|halves|quarter|quarters|third|thirds|fourth|fourths|fifth|fifths|sixth|sixths|eighth|eighths)", head)
        if wf:
            fr = _word_frac(wf[-1])
            if fr is not None:
                return fr
        if "quarter" in head or "one-fourth" in head:
            return Fraction(1, 4)
        if "half" in head:
            return Fraction(1, 2)
        return None
    if kind == "clock":
        # Prefer her ASSERTED answer ("the time is 6 o'clock") — take the
        # last assertion, since the working may discuss an earlier clock
        # first. Otherwise take the LAST "N o'clock" mention: the working
        # names hand positions first ("the 9 o'clock mark") and her
        # concluded answer last. First-match was the bug: in the G1-10
        # follow-up she said "the time is 6 o'clock" (wrong) after
        # mentioning "the 9 o'clock mark", and first-match read 9 — the
        # student's correct answer — so the layer thought she agreed.
        am = re.findall(r"(?:time is|it is|answer is)\s+(\d+)\s*o'clock", head)
        if am:
            return Decimal(int(am[-1]))
        # "the hour is 12" with no "o'clock" at all — she names the hour
        # directly (attempt 8 G1-10: "the hour is 12!" for a 3 o'clock
        # question; no o'clock string anywhere, so the old code returned
        # None and could not judge). Last mention wins, as above.
        hm = re.findall(r"hour is\s+(\d+)", head)
        if hm:
            return Decimal(int(hm[-1]))
        ms = re.findall(r"(\d+)\s*o'clock", head)
        if ms:
            return Decimal(int(ms[-1]))
        # "the time is 6" with no o'clock and no "hour" after the number.
        # A colon after the number means a digital time ("the time is
        # 3:15") — that is NOT a bare hour, so it must fall through to
        # the digital check below instead of reading 3.
        tm = re.findall(r"time is\s+(\d+)(?!\s*hour)(?!:)", head)
        if tm:
            return Decimal(int(tm[-1]))
        # "N minutes past the hour" states MINUTES, not an hour — it can
        # never equal an o'clock answer ("3 minutes past the hour" is
        # 12:03, not 3 o'clock; attempt 9 G1-10). "0 minutes past" is
        # exactly on the hour but states no hour, so leave it unjudged
        # (None) rather than forcing a fix. "half past 3" / "quarter
        # past 3" DO name an hour, so they read as 3:30 / 3:15.
        hm = re.search(r"half past\s+(\d+)", head)
        if hm:
            return Decimal(int(hm.group(1))) + Decimal(30) / Decimal(100)
        qm = re.search(r"quarter past\s+(\d+)", head)
        if qm:
            return Decimal(int(qm.group(1))) + Decimal(15) / Decimal(100)
        if re.search(r"half past|quarter past", head):
            return Decimal(-1)
        mm = re.findall(r"(\d+)\s*minutes?\s*past", head)
        if mm:
            if int(mm[-1]) == 0:
                return None
            return Decimal(-1)
        # Digital form: "12:03" means hour 12, minutes 3 — NOT 3 o'clock.
        # Times are encoded H + MM/100, so a digital answer compares
        # directly against the computed time. MM == 0 is a real o'clock
        # answer. Last match — her concluded answer comes after any
        # working times.
        dm = re.findall(r"(\d+):(\d+)", head)
        if dm:
            h, mn = int(dm[-1][0]), int(dm[-1][1])
            if mn == 0:
                return Decimal(h)
            return Decimal(h) + Decimal(mn) / Decimal(100)
        return None
    if kind in ("bigger", "smaller"):
        # The number she CLAIMS is bigger/smaller — "4 is bigger than 9"
        # states 4, even though 9 is the last number in the sentence.
        word = "bigger" if kind == "bigger" else "smaller"
        m = re.search(r"(\d+)\s+is\s+(?:the\s+)?" + word, head)
        if m:
            return Decimal(int(m.group(1)))
        m = re.search(r"(\d+)\s+is\s+(?:the\s+)?(?:biggest|smallest)", head)
        if m:
            return Decimal(int(m.group(1)))
        return None
    # Plain number: the last number before the follow-up question.
    # (Counts and workings come first; the stated answer comes last.)
    # EXCEPT the "is X, not Y" construction: "12 - 8 is 4, not 5" states 4,
    # but the last number is 5 — take the number before "not".
    m = re.search(r"(\d+(?:\.\d+)?)\s*,?\s*not\s+\d+", head)
    if m:
        d = _dec(m.group(1))
        if d is not None:
            return d
    nums = _numbers_in(head)
    if not nums:
        return None
    last = nums[-1]
    if isinstance(last, Fraction):
        return last
    return last


def _values_equal(stated, comp):
    if stated is None:
        return None  # could not tell
    v = comp["value"]
    if isinstance(v, str):
        # Season names (autumn == fall).
        if not isinstance(stated, str):
            return False
        return _norm_season(stated) == _norm_season(v)
    if isinstance(v, Fraction) and isinstance(stated, Fraction):
        return stated == v
    if isinstance(v, Fraction):
        try:
            return Decimal(stated.numerator) / Decimal(stated.denominator) == Decimal(v.numerator) / Decimal(v.denominator)
        except Exception:
            return False
    if isinstance(stated, Fraction):
        try:
            return Decimal(v) == Decimal(stated.numerator) / Decimal(stated.denominator)
        except Exception:
            return False
    try:
        return Decimal(stated) == Decimal(v)
    except Exception:
        return False


def _teaching_for(question):
    low = (question or "").lower()
    for key, expl, follow, already in TEACHING_MAP:
        if key in low:
            return expl, follow, already
    return None, "Now you try: tell me one thing you learned from this.", None


def _strip_teacher_lines(text):
    """Remove any line where Eirene wrote as the teacher.

    "Your teacher:" is reserved for real teacher whispers and
    corrections, which the chat page renders itself — the model must
    never emit it, or a student cannot tell a model line from a real
    teacher message. Returns (cleaned, removed). If stripping leaves
    nothing, the empty reply stands — never invent replacement text.
    """
    if not text:
        return text, False
    lines = text.split("\n")
    kept = [ln for ln in lines
            if not re.match(r"^[ \t]*your teacher:", ln, re.IGNORECASE)]
    if len(kept) == len(lines):
        return text, False
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip("\n")
    return cleaned, True


_EQ_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([+\-x×*])\s*(\d+(?:\.\d+)?)\s*=\s*(\d+(?:\.\d+)?)")


def _arith(op, a, b):
    """Exact arithmetic for one operator on two Decimals, or None."""
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op in ("x", "×", "*"):
        return a * b
    return None


def _has_followup(text):
    """True if the reply already ends with a follow-up for the student.

    Eirene's follow-ups read "Now you try: ..." or "Your turn! ..."
    and often carry no question mark ("Now you try: add 34 and 19."),
    so a bare "?" check misses them and the layer appends a second,
    junk follow-up ("... Now you try: tell me one thing you learned
    from this."). Only the last three lines count: a follow-up buried
    in the middle of the reply is not the ending.
    """
    if not text:
        return False
    tail = "\n".join(text.strip().split("\n")[-3:]).lower()
    return "now you try" in tail or "your turn" in tail


def _claimed_values(line):
    """Numbers a final-result line claims as the answer, best first.

    - An equation's right-hand side ("60 + 1 = 61" claims 61).
    - A tens-and-ones split ("7 tens and 2 ones" claims 72; a lone
      "6 tens" claims 60).
    - Otherwise the first number after "final result is" / "answer is".
    A line that hedges ("The answer is not 61, it is 72") claims
    nothing — it cannot be verified, so it is left alone.
    """
    if re.search(r"\bnot\s+\d", line, re.IGNORECASE):
        return []
    # An explicit final claim wins over any working in the same line:
    # "45 + 27 = 72. The final result is 61." claims 61, not 72 —
    # the equation is the working, the final result is the claim.
    # (Was only read when no equation/tens claim existed, so a wrong
    # final result survived whenever the line also held a correct
    # equation. Retest attempt 2 follow-up: this gap was found while
    # fixing the K3 corruption, not by a slip in the run.)
    m = re.search(r"(?:final result|answer|result)\s+is\s+.*?(\d+(?:\.\d+)?)",
                  line, re.IGNORECASE)
    if m:
        v = _dec(m.group(1))
        # "7 tens and 2 ones" is a split, not the number 7 — the
        # tens/ones reading below owns it, so do not return early
        # when the number is followed by "tens".
        after = line[m.end(1):]
        if v is not None and not re.match(r"\s*tens?\b", after, re.IGNORECASE):
            return [v]
    vals = []
    for m in _EQ_RE.finditer(line):
        v = _dec(m.group(4))
        if v is not None:
            vals.append(v)
    pair = re.search(r"(\d+(?:\.\d+)?)\s*tens?\b[^.\n]{0,25}?(\d+(?:\.\d+)?)\s*ones?\b",
                     line, re.IGNORECASE)
    if pair:
        a, b = _dec(pair.group(1)), _dec(pair.group(2))
        if a is not None and b is not None:
            vals.append(a * 10 + b)
    else:
        tens = re.search(r"(\d+(?:\.\d+)?)\s*tens?\b", line, re.IGNORECASE)
        if tens:
            v = _dec(tens.group(1))
            if v is not None:
                vals.append(v * 10)
    if not vals:
        m = re.search(r"(?:final result|answer|result)\s+is\s+.*?(\d+(?:\.\d+)?)",
                      line, re.IGNORECASE)
        if m:
            v = _dec(m.group(1))
            if v is not None:
                vals.append(v)
    return vals


# Multi-operand addition chains: "9 + 9 + 9 = 27" (3+ operands).
# The binary _EQ_RE below would match only the TAIL of such a chain
# ("9 + 9 = 27") and "fix" it to 9+9=18 — turning a correct statement
# false. That is the G3-19 fail-fast stop (Nov 11 retest): Eirene's raw
# "9 + 9 + 9 = 27" was correct and the layer rewrote it to "= 18".
_CHAIN_RE = re.compile(
    r"(\d+(?:\.\d+)?(?:\s*\+\s*\d+(?:\.\d+)?){2,})\s*=\s*(\d+(?:\.\d+)?)")


def _fix_equations_in_line(line):
    """Fix wrong "A op B = C" claims in one line. Returns (line, fixes).

    Correct equations pass through untouched, so correct working is
    never rewritten. The caller skips question sentences (a question
    asks, it does not claim); this helper only ever sees statements.

    Multi-operand sums ("9 + 9 + 9 = 27") are evaluated as a whole
    first, so a correct chain is never rewritten; the binary pass
    then skips any match that starts inside a longer sum.
    """
    fixes = []

    def chain_sub(m):
        parts = [_dec(x) for x in re.split(r"\s*\+\s*", m.group(1))]
        c = _dec(m.group(2))
        if c is None or any(x is None for x in parts):
            return m.group(0)
        true = sum(parts, _dec("0"))
        if true == c:
            return m.group(0)
        fixes.append("%s stated %s, should be %s" % (
            m.group(1).replace(" ", ""), _fmt_dec(c), _fmt_dec(true)))
        return "%s = %s" % (m.group(1), _fmt_dec(true))

    line = _CHAIN_RE.sub(chain_sub, line)

    def sub(m):
        # Tail of a longer sum: "9 + 9 + 9 = 27" — the binary match
        # starts at the second 9. Never rewrite a fragment of a chain;
        # the whole-chain pass above already judged it.
        before = line[:m.start()]
        if re.search(r"\d+(?:\.\d+)?\s*[+\-x×*]\s*$", before):
            return m.group(0)
        a, b, c = _dec(m.group(1)), _dec(m.group(3)), _dec(m.group(4))
        if a is None or b is None or c is None:
            return m.group(0)
        true = _arith(m.group(2), a, b)
        if true is None or true == c:
            return m.group(0)
        op = "x" if m.group(2) in ("x", "×", "*") else m.group(2)
        fixes.append("%s%s%s stated %s, should be %s" % (
            _fmt_dec(a), op, _fmt_dec(b), _fmt_dec(c), _fmt_dec(true)))
        return "%s %s %s = %s" % (_fmt_dec(a), op, _fmt_dec(b), _fmt_dec(true))

    return _EQ_RE.sub(sub, line), fixes


# Worked-example problem statements: (regex, op, swap). op None means
# the operator is a symbol in the match (group 2); swap means the
# operands are reversed in the words ("subtract 5 from 12" is 12 - 5).
_PROBLEM_RES = [
    (re.compile(r"\badd\s+(\d+(?:\.\d+)?)\s+and\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE), "+", False),
    (re.compile(r"\bsubtract\s+(\d+(?:\.\d+)?)\s+from\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE), "-", True),
    (re.compile(r"\btake\s+(\d+(?:\.\d+)?)\s+away\s+from\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE), "-", True),
    (re.compile(r"\b(?:example|try)\b[^.\n]{0,50}?(\d+(?:\.\d+)?)\s*([+\-x×*])\s*(\d+(?:\.\d+)?)", re.IGNORECASE), None, False),
    (re.compile(r"\b(?:example|try|work out)\b[^.\n]{0,40}?(\d+(?:\.\d+)?)\s+and\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE), "+", False),
]
# A line that is just the problem: "45 + 27:".
_BARE_PROBLEM_RE = re.compile(r"^[\s*\-•]*(\d+(?:\.\d+)?)\s*([+\-x×*])\s*(\d+(?:\.\d+)?)\s*[:.]?\s*$")
_FINAL_RE = re.compile(r"final result|the answer is", re.IGNORECASE)


def _find_problems(lines):
    """Worked-example problem statements: [(line_index, a, b, op)].

    A problem is "let's add 45 and 27", "subtract 5 from 12", an
    "example:"/"try" line with a symbolic "43 + 25", a bare "A and B"
    in an example/try/work-out line, or a line that is just "45 + 27:".
    Duplicates (one line matching two patterns) collapse to one.

    A match inside a QUESTION sentence is not a problem — it is the
    follow-up Eirene is asking the student to solve ("Let's try
    another question: What is 1 + 1?"), not a worked example she is
    solving. Without this guard the follow-up owned the whole reply
    and its final line — the answer to the real question — was
    replaced with the follow-up's answer (retest attempt 2, K3:
    a correct "the answer is 3" for 2+1 became "the final result
    is 2"). The sentence holding the match ends at the next . ! or ?;
    if that terminator is ?, the match is a question and is skipped.
    """
    found = []
    seen = set()
    for i, line in enumerate(lines):
        for rx, op, swap in _PROBLEM_RES:
            m = rx.search(line)
            if not m:
                continue
            term = re.search(r"[.!?]", line[m.end():])
            if term and term.group(0) == "?":
                continue
            if op is None:
                a, b, o = _dec(m.group(1)), _dec(m.group(3)), m.group(2)
            else:
                a, b, o = _dec(m.group(1)), _dec(m.group(2)), op
            if a is None or b is None:
                continue
            if swap:
                a, b = b, a
            o = "x" if o in ("x", "×", "*") else o
            key = (i, a, b, o)
            if key not in seen:
                seen.add(key)
                found.append((i, a, b, o))
        m = _BARE_PROBLEM_RE.match(line.strip())
        if m:
            a, b = _dec(m.group(1)), _dec(m.group(3))
            o = "x" if m.group(2) in ("x", "×", "*") else m.group(2)
            if a is not None and b is not None:
                key = (i, a, b, o)
                if key not in seen:
                    seen.add(key)
                    found.append((i, a, b, o))
    return found


def _fix_example_results(lines, problems, fixes):
    """Check each worked example's final line against its problem.

    A problem owns the lines up to the next problem (or the end). Its
    final lines are the ones naming a final result ("final result is
    ...", "the answer is ..."); if it has none, the block's last
    non-empty line counts when it concludes with "So, ... = ...".
    The claimed value is wrong when none of its readings equals the
    true result; the whole line is then replaced with the true result.
    """
    out = list(lines)
    for idx, (pi, a, b, op) in enumerate(problems):
        true = _arith(op, a, b)
        if true is None:
            continue
        end = problems[idx + 1][0] if idx + 1 < len(problems) else len(lines)
        finals = [j for j in range(pi, end) if _FINAL_RE.search(lines[j])]
        if not finals:
            # Last non-empty line of the block, when it concludes
            # with "So, ... = ...".
            for j in range(end - 1, pi - 1, -1):
                if lines[j].strip():
                    s = lines[j].strip().lstrip("*-• \t")
                    if re.match(r"(?i)so\b", s) and "=" in lines[j]:
                        finals = [j]
                    break
        for j in finals:
            vals = _claimed_values(lines[j])
            if not vals or true in vals:
                continue
            op_s = "x" if op == "x" else op
            fixes.append("%s%s%s stated %s, should be %s" % (
                _fmt_dec(a), op_s, _fmt_dec(b), _fmt_dec(vals[0]), _fmt_dec(true)))
            m = re.match(r"^(\s*(?:[*\-•]\s+)?)(.*)$", lines[j])
            out[j] = (m.group(1) if m else "") + "So, the final result is %s." % _fmt_dec(true)
    return out


def _fix_worked_examples(answer):
    """Fix wrong arithmetic inside worked examples. Returns (fixed, fixes).

    Two passes. First, plain "A op B = C" claims stated as facts are
    checked and a wrong C is corrected ("7 + 5 = 13" -> "7 + 5 = 12").
    This runs sentence by sentence: a sentence that ends in "?" is
    asking, not claiming ("Is 7 + 5 = 13 right?"), so it is left
    alone. The split keeps its separators, so rejoining reproduces
    the text exactly. Counting sequences ("10, 20, 30, ...") and prose
    numbers have no "=", so they are never touched.

    Second, each worked example's claimed final result is tied back to
    its stated problem ("let's add 45 and 27" ... "the final result
    is 61 tens") and checked against the true sum. Checking each
    equation in isolation would NOT catch this: "60 + 1 = 61" is true
    on its own — the error is that 61 is not 45 + 27. A wrong final
    line is replaced with "So, the final result is <true>."; the rest
    of the teaching is kept.
    """
    if not answer:
        return answer, []
    fixes = []
    parts = re.split(r"([.!?]\s+)", answer)
    for i in range(0, len(parts), 2):
        delim = parts[i + 1] if i + 1 < len(parts) else ""
        if delim.startswith("?") or "?" in parts[i]:
            continue
        parts[i], line_fixes = _fix_equations_in_line(parts[i])
        fixes.extend(line_fixes)
    lines = "".join(parts).split("\n")
    problems = _find_problems(lines)
    if problems:
        lines = _fix_example_results(lines, problems, fixes)
    return "\n".join(lines), fixes


def verify_and_fix(messages, answer):
    """Check Eirene's reply; return (fixed_answer, was_fixed, reason).

    messages: the full history as sent to Ollama (last user message is the
    student's latest message). answer: Eirene's raw reply.

    Strips any line where Eirene wrote as the teacher first (see
    _strip_teacher_lines), then runs the usual math/verdict checks on
    the cleaned reply — so the checks judge what the student will
    actually see.
    """
    cleaned, had_teacher_line = _strip_teacher_lines(answer)
    if had_teacher_line and not cleaned.strip():
        # Nothing left but teacher-voice lines. Return the empty reply
        # as-is — never invent replacement text.
        return "", True, "teacher-voice line removed (reply was only a teacher line)"
    fixed, was_fixed, reason = _verify_and_fix(messages, cleaned)
    if had_teacher_line:
        if not was_fixed:
            return fixed, True, "teacher-voice line removed (Eirene wrote as the teacher)"
        reason = (reason + "; teacher-voice line removed") if reason else "teacher-voice line removed"
    return fixed, was_fixed, reason


def _verify_and_fix(messages, answer):
    """Inner math/verdict checks. Called only via verify_and_fix,
    which strips teacher-voice lines first."""
    if not messages:
        return answer, False, ""
    # Last user message and the assistant message before it.
    last_user = ""
    prev_asst = ""
    for m in reversed(messages):
        if m.get("role") == "user" and not last_user:
            last_user = m.get("content", "")
        elif m.get("role") == "assistant" and last_user and not prev_asst:
            prev_asst = m.get("content", "")
            break
    if not last_user:
        return answer, False, ""

    low_user = last_user.strip().lower()
    is_bare_answer = ("?" not in low_user and len(low_user) < 40
                      and (_numbers_in(last_user) or _season_in(last_user)))

    # Case B: the student just answered Eirene's follow-up question.
    if is_bare_answer and "?" in (prev_asst or ""):
        # The question she actually asked is the LAST sentence (the one
        # ending in "?"). Earlier sentences may contain other numbers
        # ("10 more than 23 is actually 32") that must NOT be parsed as
        # the question — that mis-binding caused the Q8 wrong verdict.
        qpart = prev_asst.strip()
        if qpart.endswith("?"):
            qpart = qpart[:-1]
        qsents = _split_sentences(qpart)
        her_q = qsents[-1].strip() if qsents else qpart
        comp = compute_answer(her_q)
        if comp is None:
            # Fallback: the numbers may sit in the sentence BEFORE the
            # question sentence ("...the big hand is on 12 and the little
            # hand is on 6. What time is it?") — try the last two sentences.
            # Whole-text fallback is NOT used: earlier sentences hold other
            # numbers ("10 more than 23 is actually 32") that mis-bind.
            if len(qsents) >= 2:
                comp = compute_answer(" ".join(qsents[-2:]))
        student_num = _last_number(last_user)
        if comp is not None and comp.get("kind") == "elapsed":
            # "1 hour 30 minutes" is 90, not 30 (the last number).
            dur = _parse_duration(last_user)
            if dur is not None:
                student_num = dur
        if comp is not None and comp.get("kind") == "season":
            # "winter" has no number — read the season name itself.
            s = _season_in(last_user)
            if s is not None:
                student_num = s
        if comp is not None and comp.get("kind") == "clock":
            # A digital student answer ("5:45") is one time — the plain
            # last-number read would take 45, which is never right.
            dm = re.findall(r"(\d+):(\d+)", last_user)
            if dm:
                h, mn = int(dm[-1][0]), int(dm[-1][1])
                student_num = Decimal(h) + Decimal(mn) / Decimal(100) if mn else Decimal(h)
        if comp is not None and student_num is not None:
            ok = _values_equal(student_num, comp)
            verdict = _verdict2(answer, comp, student_num)
            if ok is True and verdict == "pos":
                # A positive phrase ("You are correct...") cannot rescue a
                # reply whose STATED answer contradicts the student
                # ("...but the correct answer is spring" — attempt 10
                # S-30 follow-up). The stated answer is the operative
                # verdict. (Only when the student was right: when they
                # were wrong, a pos verdict is already fixed below.)
                stated = _stated_answer(answer, comp)
                if stated is not None and _num_equal(stated, student_num) is not True:
                    verdict = "neg"
            # A clock fix is a real time-telling error the teacher must
            # see — same "clock" marker as the Case A reason.
            tag = "clock: " if comp.get("kind") == "clock" else ""
            if ok is True and verdict == "neg":
                fixed = ("Let's check it together: %s You're right! Well done! %s"
                         % (comp["working"], comp["followup"]))
                return fixed, True, "wrong verdict fixed (%sstudent was right, Eirene said wrong)" % tag
            if ok is False and verdict == "pos":
                stu = (student_num if isinstance(student_num, str)
                       else (_fmt_dec(student_num) if not isinstance(student_num, Fraction) else _fmt_frac(student_num)))
                fixed = ("Let's check it together: %s Good try — the answer is %s, not %s. %s"
                         % (comp["working"], comp["value_str"], stu,
                            comp["followup"]))
                return fixed, True, "wrong verdict fixed (%sstudent was wrong, Eirene said right)" % tag
            if (ok is True and verdict == "pos") or (ok is False and verdict == "neg"):
                # Verdict is correct — leave the reply alone. (Without this,
                # a correct verdict with no "?" fell through to the generic
                # path and got a junk "tell me one thing you learned"
                # follow-up appended.)
                return answer, False, ""
        # No computable pattern or no verdict to judge: fall through to
        # teaching enforcement below.

    # Case A: the student asked a question; check Eirene's stated answer.
    comp = compute_answer(last_user)
    if comp is not None:
        stated = _stated_answer(answer, comp)
        eq = _values_equal(stated, comp)
        if eq is False:
            # The working already states the answer for most kinds
            # ("Count on from 7: 8, 9, 10, 11, 12. So 7 + 5 = 12.");
            # only restate it when the working does not contain the value
            # (elapsed time, clock) — and never with a stray "So, The".
            tail = comp["answer_sentence"] if comp["value_str"] not in comp["working"] else ""
            fixed = re.sub(r"\s+", " ", "Let's work it out together: %s %s %s"
                           % (comp["working"], tail, comp["followup"])).strip()
            # A clock fix is a real time-telling error the teacher must
            # see, so the reason carries a "clock" marker (the chat
            # handler flags needs_check on it, like "worked example").
            tag = "clock: " if comp.get("kind") == "clock" else ""
            return fixed, True, "wrong answer fixed (%s%s should be %s)" % (
                tag,
                _fmt_dec(stated) if isinstance(stated, Decimal) else (stated if stated is not None else "?"),
                comp["value_str"])
        # Right answer but a bare restatement: prepend the working so the
        # student sees how, not just what.
        if len((answer or "").split()) < 30:
            fixed = "Let's work it out: %s %s" % (comp["working"], answer)
            answer = fixed
            # fall through to the follow-up check below
            was_fixed = True
            reason = "working added to short answer"
        else:
            was_fixed = False
            reason = ""
        # A right final answer can still hide wrong worked examples
        # ("45 + 27 is 72 ... so 60 + 12 = 71") — check those too
        # before the follow-up is added.
        answer, ex_fixes = _fix_worked_examples(answer)
        if ex_fixes:
            was_fixed = True
            reason = (reason + "; " if reason else "") + "worked example fixed (" + "; ".join(ex_fixes) + ")"
        if "?" not in answer and not _has_followup(answer):
            answer = answer.rstrip() + " " + comp["followup"]
            was_fixed = True
            reason = (reason + "; " if reason else "") + "follow-up question added"
        return answer, was_fixed, reason

    # Non-math question: bare answer gets its mapped explanation + follow-up.
    expl, follow, already = _teaching_for(last_user)
    words = len((answer or "").split())
    fixed = answer
    was_fixed = False
    reason = ""
    if expl and words < 30 and not (already and already in (answer or "").lower()):
        fixed = expl + " " + answer
        was_fixed = True
        reason = "explanation added to bare answer"
    # Worked examples can be wrong even when the question is not a
    # "what is" question ("How do you add by tens?" with 45 + 27
    # worked out to 61) — check them before the follow-up is added.
    fixed, ex_fixes = _fix_worked_examples(fixed)
    if ex_fixes:
        was_fixed = True
        reason = (reason + "; " if reason else "") + "worked example fixed (" + "; ".join(ex_fixes) + ")"
    if "?" not in fixed and not _has_followup(fixed):
        fixed = fixed.rstrip() + " " + follow
        was_fixed = True
        reason = (reason + "; " if reason else "") + "follow-up question added"
    return fixed, was_fixed, reason


def read_log():
    events = []
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return events


def dashboard_data():
    events = read_log()
    chats = [e for e in events if e.get("type") == "chat"]
    stucks = [e for e in events if e.get("type") == "stuck"]
    now = datetime.now()
    students = {}
    for e in chats:
        name = e.get("name") or "?"
        s = students.setdefault(name, {"name": name, "questions": 0, "last": "", "stuck": 0, "times": [], "recent": []})
        s["questions"] += 1
        s["last"] = e["time"]
        s["times"].append(e["time"])
        s["recent"].append({"time": e["time"], "q": e.get("question", ""), "a": e.get("answer", ""), "flagged": bool(e.get("needs_check"))})
    for e in stucks:
        name = e.get("name") or "?"
        s = students.setdefault(name, {"name": name, "questions": 0, "last": "", "stuck": 0, "times": [], "recent": []})
        s["stuck"] += 1
        s["last"] = e["time"]
    act = active_flags()
    act_q = active_questions()
    for q in act_q:
        # A student who only asked the teacher (never chatted with
        # Eirene) still gets a card, or their question would be
        # invisible. "last" is the question time, so the card sorts
        # near the top; a later chat overwrites it as usual.
        students.setdefault(q.get("student") or "?",
                            {"name": q.get("student") or "?", "questions": 0,
                             "last": q.get("time", ""), "stuck": 0, "times": [], "recent": []})
    for s in students.values():
        recent_times = []
        for t in s["times"]:
            try:
                recent_times.append(datetime.fromisoformat(t))
            except ValueError:
                pass
        s["may_be_stuck"] = len([t for t in recent_times if now - t < timedelta(minutes=10)]) >= 3
        del s["times"]
        s["recent"] = s["recent"][-5:]
        s["flags"] = [f for f in act if _norm_name(f.get("student")) == _norm_name(s["name"])]
        s["questions"] = [q for q in act_q if q.get("kind") == "question"
                          and _norm_name(q.get("student")) == _norm_name(s["name"])]
    alerts = []
    for e in chats:
        q = (e.get("question") or "").lower()
        if any(w in q for w in ALERT_WORDS):
            alerts.append({"id": _attention_id("alert", e), "time": e["time"], "name": e.get("name") or "?", "question": e.get("question", "")})
    corrections = read_corrections()
    checks = []
    for e in chats:
        # Always judge from the stored answer text with the current word
        # list, so a new flag word catches older exchanges too. An
        # exchange the layer fixed for wrong worked-example math is
        # flagged from its stored needs_check, so it is never silently
        # wrong even though the corrected text has no flag word in it.
        flagged = bool(e.get("needs_check")) or any(w in (e.get("answer") or "").lower() for w in CHECK_WORDS)
        if flagged:
            fix = next((c for c in corrections if c.get("for_time") == e["time"] and c.get("name") == (e.get("name") or "?")), None)
            checks.append({"id": _attention_id("check", e), "time": e["time"], "name": e.get("name") or "?", "question": e.get("question", ""), "answer": e.get("answer", ""), "resolved": fix is not None, "correction": (fix or {}).get("correction", "")})
    words = Counter()
    for e in chats:
        for w in re.findall(r"[a-z]+", (e.get("question") or "").lower()):
            if len(w) > 2 and w not in STOPWORDS:
                words[w] += 1
    student_list = sorted(students.values(), key=lambda s: s["last"], reverse=True)
    return {
        "totals": {
            "students": len(students),
            "questions": len(chats),
            "stuck": len(stucks),
            "alerts": len(alerts),
            "checks": len(checks),
        },
        "alerts": alerts[-20:],
        "checks": checks[-20:],
        "corrections": corrections[-20:],
        "topics": words.most_common(8),
        "students": student_list,
        "topic": read_topic(),
        "subject": read_subject(),
        "plan": read_plan(),
        "plans": read_saved_plans(),
        "textbook": textbook_status(),
        "whispers": read_whispers()[-20:],
        "flags": [dict(f) for f in act][::-1],
        "questions": [dict(q) for q in act_q if q.get("kind") == "question"],
        "desk": [dict(q) for q in act_q if q.get("kind") == "desk"],
        "quizzes": quiz_summary(),
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=HERE, **kwargs)

    def log_message(self, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}


    def _read_multipart(self):
        # Minimal multipart/form-data reader (stdlib only). Returns a list
        # of parts: {"name", "filename", "content_type", "data" (bytes)}.
        # Empty list when the request is not multipart or is too big.
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        if not m:
            return []
        boundary = m.group(1).strip().strip('"').encode()
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return []
        if length <= 0 or length > UPLOAD_MAX_BYTES:
            return []
        body = self.rfile.read(length)
        marker = b"--" + boundary
        segments = body.split(marker)
        parts = []
        for chunk in segments[1:-1]:
            if b"\r\n\r\n" not in chunk:
                continue
            if chunk.startswith(b"\r\n"):
                chunk = chunk[2:]
            if chunk.endswith(b"\r\n"):
                chunk = chunk[:-2]
            head, data = chunk.split(b"\r\n\r\n", 1)
            headers = {}
            for line in head.decode("utf-8", "replace").split("\r\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            disp = headers.get("content-disposition", "")
            nm = re.search(r'name="([^"]*)"', disp)
            fn = re.search(r'filename="([^"]*)"', disp)
            if not nm:
                continue
            parts.append({"name": nm.group(1),
                          "filename": fn.group(1) if fn else "",
                          "content_type": headers.get("content-type", ""),
                          "data": data})
        return parts

    def _handle_textbook_upload(self):
        # Upload of a PDF or of photo pages. The file itself is never
        # kept — only the words read out of it.
        parts = self._read_multipart()
        if not parts:
            self._json({"error": "No file received. Choose a PDF or some photos first."}, status=400)
            return
        fields = {}
        files = []
        for p in parts:
            if p["filename"]:
                files.append(p)
            else:
                fields[p["name"]] = p["data"].decode("utf-8", "replace")
        kind = (fields.get("kind") or "").strip()
        title = (fields.get("title") or "").strip()[:200]
        if kind == "pdf":
            pdfs = [f for f in files if f["name"] == "pdf"]
            if not pdfs:
                self._json({"error": "Choose a PDF file first."}, status=400)
                return
            data = pdfs[0]["data"]
            pages, err = extract_pdf_text(data)
            if err or not any(p.strip() for p in pages):
                self._json({"error": err or "Eirene could not read any words from this PDF."}, status=400)
                return
            name = title or pdfs[0]["filename"].rsplit(".", 1)[0] or "Textbook"
            book = add_textbook(name, "pdf", pages)
            self._json({"ok": True, "book": {"id": book["id"], "title": book["title"],
                                             "source": book["source"], "pages": book["pages"],
                                             "chars": book["chars"]}})
        elif kind == "photo":
            photos = [f for f in files if f["name"] == "photos"]
            if not photos:
                self._json({"error": "Choose one or more photos first."}, status=400)
                return
            if len(photos) > 10:
                self._json({"error": "At most 10 photos at a time — upload the rest next."}, status=400)
                return
            if not _ocr_available():
                self._json({"error": OCR_MISSING_MSG}, status=400)
                return
            texts = []
            unread = 0
            for f in photos[:10]:
                t, err = extract_photo_text(f["data"])
                if t.strip():
                    texts.append(t)
                else:
                    unread += 1
            if not texts:
                self._json({"error": "Eirene could not read any words from those photos. "
                                     "Try clearer photos, taken straight above the page in good light."}, status=400)
                return
            name = title or ("Photos " + datetime.now().strftime("%b %d, %Y"))
            book = add_textbook(name, "photo", texts)
            note = (" (%d photo%s could not be read)" % (unread, "s" if unread != 1 else "")) if unread else ""
            self._json({"ok": True, "book": {"id": book["id"], "title": book["title"],
                                             "source": book["source"], "pages": book["pages"],
                                             "chars": book["chars"]}, "note": note})
        else:
            self._json({"error": "Choose PDF or photos first."}, status=400)

    def do_GET(self):
        if self.path == "/api/dashboard":
            self._json(dashboard_data())
        elif self.path == "/api/topic":
            self._json({"topic": read_topic()})
        elif self.path == "/api/plan":
            self._json({"plan": read_plan()})
        elif self.path == "/api/plans":
            self._json({"plans": read_saved_plans()})
        elif self.path == "/api/textbooks":
            self._json(textbook_status())
        elif self.path.startswith("/api/corrections"):
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("name", [""])[0] or "").strip()
            all_c = read_corrections()
            mine = [c for c in all_c if not name or c.get("name") == name]
            self._json({"corrections": mine})
        elif self.path.startswith("/api/whispers"):
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("student", [""])[0] or "").strip()
            self._json({"whispers": whispers_for(name)})
        elif self.path.startswith("/api/quiz"):
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("student", [""])[0] or "").strip()
            self._json(quiz_status(name))
        else:
            super().do_GET()

    def do_POST(self):
        if self.path == "/api/textbook/upload":
            self._handle_textbook_upload()
            return
        data = self._read_json()
        if self.path == "/api/chat":
            name = (data.get("name") or "?").strip()[:30]
            messages = data.get("messages") or []
            question = ""
            for m in reversed(messages):
                if m.get("role") == "user":
                    question = m.get("content", "")
                    break
            topic_now = subject_text()  # flags only fire for the subject in force now
            # Quiz mode: a student with an active quiz never reaches
            # Ollama for this turn — the server checks the answer
            # itself and replies with the verdict, the teaching line,
            # and the next question. Anything else falls through to
            # normal school-mode chat untouched.
            quiz_reply = handle_quiz_chat(name, question)
            if quiz_reply is not None:
                self._json({"message": {"role": "assistant", "content": quiz_reply}})
                return
            # School mode (K-4): teach first, answer second. Guide the student
            # with one small hint or step and let them try — do not hand over
            # the final answer before they have a chance to work it out.
            # When a student answers, work it out step by step first, then
            # say if they are right. Never say wrong, close, or made a
            # mistake before showing the working.
            school_mode = ("You are tutoring an elementary school student (grades K-4). "
                "In school there are no personal conversations. Every question is a lesson, even a simple one. "
                "Do NOT give the final answer first. Teach first: give one small hint or one small "
                "step, then let the student try. Example: if the student asks 'What is 7 + 5?', do "
                "NOT say 12. Say: 'Let's count on from 7: 8, 9, 10, 11, 12. Now you try: what is "
                "7 + 5?' Example for a simple question: if the student asks 'How many fingers do you "
                "have on one hand?', do NOT just say 5. Say: 'Let's count them: thumb, pointer, middle, "
                "ring, pinky — that is 5. Now you try: how many fingers do you have on two hands?' "
                "Use only methods a child in that grade already knows — in grade 1, count "
                "by tens for tens (10, 20, 30, 40 is 4 tens), never division. When a student answers "
                "your question, work it out step by step in your reply first, then say if they are "
                "right. Never say they are wrong, close, or made a mistake before showing the "
                "working. Once the answer is settled, explain why in one short step with a simple "
                "example, and ALWAYS end your reply by asking one question for the student to solve. "
                "If your reply has no question in it, it is not finished. You are the tutor, never "
                "the teacher. Never write as the teacher, never start a line with 'Your teacher:', "
                "and never invent a teacher message. When a lesson needs steering back to the topic, "
                "steer it in your own voice as Eirene.")  
            parts = []
            text = corrections_text()
            if text:
                parts.append(text)
            parts.append(school_mode)
            ptext = plan_text()
            if ptext:
                parts.append(ptext)
            else:
                ttext = topic_text()
                if ttext:
                    parts.append(ttext)
            tbtext = textbook_prompt_text()
            if tbtext:
                parts.append(tbtext)
            instruction = "\n\n".join(parts)
            for m in messages:
                if m.get("role") == "system":
                    m["content"] = m.get("content", "") + "\n\n" + instruction
                    break
            else:
                messages.insert(0, {"role": "system", "content": instruction})
            try:
                req = urllib.request.Request(
                    OLLAMA_URL,
                    data=json.dumps({"model": "eirene", "messages": messages, "stream": False}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=120) as resp:
                    result = json.loads(resp.read())
            except Exception:
                self._json({"error": "Eirene is not reachable right now."}, status=502)
                return
            answer = (result.get("message") or {}).get("content", "")
            fixed_answer, was_fixed, fix_reason = verify_and_fix(messages, answer)
            if was_fixed:
                log_event({"type": "server-fix", "name": name, "question": question,
                           "reason": fix_reason, "original": answer, "fixed": fixed_answer})
                answer = fixed_answer
                # BUG (found in Run 2): the HTTP response below returns `result`,
                # not `answer` — without this line the student receives the
                # UNFIXED reply while the log records the fixed one.
                if isinstance(result.get("message"), dict):
                    result["message"]["content"] = fixed_answer
            # A worked-example fix is a real math error the teacher must
            # see, even though the corrected text has no CHECK_WORD in it.
            # Same for a clock fix: a wrong time Eirene gave (or a wrong
            # verdict she gave) is a real teaching error the teacher
            # must see.
            needs_check = any(w in answer.lower() for w in CHECK_WORDS) or (
                was_fixed and ("worked example" in (fix_reason or "")
                               or "clock" in (fix_reason or "")))
            log_event({"type": "chat", "name": name, "question": question, "answer": answer, "needs_check": needs_check})
            self._json(result)
            # The student's reply is already sent. Judge the exchange in
            # the background — this can never delay the student.
            threading.Thread(target=_judge_exchange, args=(name, question, topic_now), daemon=True).start()
        elif self.path == "/api/stuck":
            name = (data.get("name") or "?").strip()[:30]
            log_event({"type": "stuck", "name": name})
            self._json({"ok": True})
        elif self.path == "/api/correct":
            name = (data.get("name") or "?").strip()[:30]
            question = (data.get("question") or "").strip()
            correction = (data.get("correction") or "").strip()
            for_time = (data.get("for_time") or "").strip()
            if not correction:
                self._json({"error": "empty correction"}, status=400)
                return
            save_correction({"name": name, "question": question, "correction": correction, "for_time": for_time})
            self._json({"ok": True})
        elif self.path == "/api/topic":
            topic = (data.get("topic") or "").strip()[:200]
            save_topic(topic)
            self._json({"ok": True, "topic": topic})
        elif self.path == "/api/subject":
            # Teacher-picked school subject. Empty clears it. Anything
            # not on the list is rejected, never stored.
            subject = (data.get("subject") or "").strip()
            if subject and subject not in SUBJECTS:
                self._json({"error": "unknown subject"}, status=400)
                return
            save_subject(subject)
            self._json({"ok": True, "subject": subject})
        elif self.path == "/api/whisper":
            student = (data.get("student") or "").strip()[:30]
            message = (data.get("message") or "").strip()[:500]
            if not student or not message:
                self._json({"error": "empty whisper"}, status=400)
                return
            entry = save_whisper(student, message)
            self._json({"ok": True, "id": entry["id"]})
        elif self.path == "/api/flag-seen":
            flag_id = (data.get("id") or "").strip()
            if not flag_id:
                self._json({"error": "empty flag id"}, status=400)
                return
            self._json({"ok": mark_flag_seen(flag_id)})
        elif self.path == "/api/ask-teacher":
            student = (data.get("student") or "").strip()[:30]
            question = (data.get("question") or "").strip()[:500]
            if not student or not question:
                self._json({"error": "empty question"}, status=400)
                return
            entry = save_question(student, "question", question)
            self._json({"ok": True, "id": entry["id"]})
        elif self.path == "/api/desk-request":
            student = (data.get("student") or "").strip()[:30]
            if not student:
                self._json({"error": "empty student"}, status=400)
                return
            entry = save_question(student, "desk", "")
            self._json({"ok": True, "id": entry["id"]})
        elif self.path == "/api/question-seen":
            question_id = (data.get("id") or "").strip()
            if not question_id:
                self._json({"error": "empty question id"}, status=400)
                return
            self._json({"ok": mark_question_seen(question_id)})
        elif self.path == "/api/plan":
            # Set the current plan. Accepts plain text (first line is the
            # title, the rest are steps) or a structured {title, steps}.
            # An empty title/text clears the current plan. Setting a plan
            # also saves it in the saved list, by title, so the teacher
            # can reload it later without typing it again.
            plan = None
            if isinstance(data.get("steps"), list):
                title = (data.get("title") or "").strip()[:200]
                steps = [str(x).strip()[:200] for x in data["steps"] if str(x).strip()][:20]
                if title:
                    plan = {"title": title, "steps": steps, "current": 0, "complete": False}
            else:
                plan = parse_plan_text(data.get("text") or data.get("title") or "")
            save_current_plan(plan)
            if plan:
                upsert_saved_plan(plan["title"], plan["steps"])
            self._json({"ok": True, "plan": plan})
        elif self.path == "/api/plan/use":
            # Load a saved plan (by name) as the current plan, starting
            # at step 1.
            name = (data.get("name") or "").strip()
            found = next((p for p in read_saved_plans() if p.get("name") == name), None)
            if not found:
                self._json({"error": "no such plan"}, status=404)
                return
            plan = {"title": found["name"], "steps": list(found.get("steps") or []),
                    "current": 0, "complete": False}
            save_current_plan(plan)
            self._json({"ok": True, "plan": plan})
        elif self.path == "/api/plan/step":
            # The teacher marks the current step done. Advances one step;
            # finishing the last step marks the whole plan complete (it
            # never loops back to the start).
            plan = read_plan()
            if not plan or plan.get("complete"):
                self._json({"error": "no active plan"}, status=400)
                return
            steps = plan.get("steps") or []
            if not steps:
                plan["complete"] = True
            elif (plan.get("current", 0) or 0) + 1 >= len(steps):
                plan["complete"] = True
            else:
                plan["current"] = (plan.get("current", 0) or 0) + 1
            save_current_plan(plan)
            self._json({"ok": True, "plan": plan})
        elif self.path == "/api/textbook/select":
            book_id = (data.get("id") or "").strip()
            if not book_id:
                tdata = read_textbooks_data()
                tdata["current"] = None
                save_textbooks_data(tdata)
                self._json({"ok": True, "current": None})
                return
            if not any(b.get("id") == book_id for b in read_books()):
                self._json({"error": "no such book"}, status=404)
                return
            tdata = read_textbooks_data()
            tdata["current"] = book_id
            save_textbooks_data(tdata)
            self._json({"ok": True, "current": book_id})
        elif self.path == "/api/textbook/remove":
            book_id = (data.get("id") or "").strip()
            if not book_id or not remove_textbook(book_id):
                self._json({"error": "no such book"}, status=404)
                return
            self._json({"ok": True})
        elif self.path == "/api/quiz/start":
            # The teacher starts the quiz for one student (first name
            # only). A fresh start resets that student's score and
            # answers. Other students are untouched — quiz state is
            # kept per student.
            student = (data.get("student") or "").strip()[:30]
            if not student:
                self._json({"error": "empty student"}, status=400)
                return
            quiz = read_quiz()
            if not quiz.get("questions"):
                self._json({"error": "no quiz loaded"}, status=400)
                return
            state = read_quiz_state()
            state[_norm_name(student)] = {
                "student": student, "index": 0, "score": 0, "answers": [],
                "finished": False, "started": datetime.now().isoformat(timespec="seconds"),
            }
            save_quiz_state(state)
            self._json({"ok": True, "student": student, "total": len(quiz["questions"])})
        elif self.path == "/api/quiz/stop":
            # The teacher ends a quiz early. The score so far stays on
            # the dashboard; the student goes back to normal chat.
            student = (data.get("student") or "").strip()[:30]
            if not student:
                self._json({"error": "empty student"}, status=400)
                return
            state = read_quiz_state()
            entry = state.get(_norm_name(student))
            if not entry or entry.get("finished"):
                self._json({"error": "no active quiz"}, status=400)
                return
            entry["finished"] = True
            entry["stopped"] = True
            save_quiz_state(state)
            self._json({"ok": True, "student": student, "score": entry.get("score", 0),
                        "answered": len(entry.get("answers") or [])})
        elif self.path == "/api/lessons":
            # "Lessons today" — e.g. "4-6". Empty clears it (and the plan
            # step takes over as the lesson source, if one says so).
            spec = (data.get("lessons") or "").strip()[:50]
            tdata = read_textbooks_data()
            tdata["lessons"] = spec
            save_textbooks_data(tdata)
            st = textbook_status()
            self._json({"ok": True, "lessons": spec, "found": st["found"],
                        "missing": st["missing"], "book": st["current_title"]})
        elif self.path == "/api/clear":
            if os.path.exists(LOG_PATH):
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                os.rename(LOG_PATH, os.path.join(HERE, "eirene-class-log-backup-" + stamp + ".jsonl"))
            self._json({"ok": True})
        else:
            self._json({"error": "not found"}, status=404)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Eirene school server running on port " + str(PORT))
    print("Chat page:  http://localhost:8000/eirene-chat.html")
    print("Dashboard:  http://localhost:8000/dashboard.html")
    server.serve_forever()
