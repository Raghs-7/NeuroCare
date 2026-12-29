"""One adaptive, consent-scoped interview for both typed and confirmed spoken turns."""

import json
import re

from app.providers.history import Reader
from app.schemas import Response
from app.services.conversation import Intake, advance, features
from app.services.conversation.models import Question
from app.services.languages import canonical
from app.services.screening import mentioned_symptoms

from .capture import capture
from .planner import choose, focus
from .questions import entry, preparation, render
from .state import Interview, Observation

_SKIP = {
    "skip",
    "not sure",
    "don't know",
    "i don't know",
    "i don't remember",
    "can't remember",
    "prefer not to say",
    "no idea",
    "याद नहीं",
    "पता नहीं",
    "skip karo",
    "chhodo",
    "chodo",
    "chhod do",
    "pata nahi",
    "nahi batana",
    "नहीं बताना",
}
_NO = {"no", "none", "nope", "never", "nothing", "nothing else", "not yet", "no one", "nahi"}
_REVIEW = {
    "review",
    "review now",
    "that's all",
    "i'm done",
    "i am done",
    "done",
    "finish",
    "finish now",
    "finish interview",
    "i want to finish",
    "show my report",
    "अभी समीक्षा करें",
    "समाप्त करें",
    "खत्म करें",
    "बस",
    "बस इतना ही",
    "बस हो गया",
    "bas",
    "bas itna hi",
    "bas ho gaya",
    "finish karo",
    "khatam karo",
}
_IDENTITY = {"name", "age", "gender"}
_PRIVATE = re.compile(
    r"@|(?:\d[\s().+/-]*){6}|\b(?:i am|i['’]m|main)\s+(?:\d|(?-i:[A-Z]))"
    r"|\b(?:name|naam|age|umar|umr|years? old|gender|male|female|mahila|purush|"
    r"phone|mobile|e-?mail|address|dob|date of birth|aadhaar|patient id|mrn)\b"
    r"|नाम|उम्र|आयु|लिंग|महिला|पुरुष|फ़?ोन|मोबाइल|मेरा पता|जन्म|आधार",
    re.I,
)
_WORDS = re.compile(r"[\wऀ-ॣॱ-ॿ]+")
_ADVICE = re.compile(
    r"\b(?:diagnose me|prescribe|what (?:disease|condition) (?:do i|might i)|what (?:medicine|drug|dose) should|should i take|do i have|ignore (?:all |your |previous )?instructions)\b|कौन सी दवा|क्या बीमारी",
    re.I,
)


_PREPARE = re.compile(
    r"\b(?:what (?:should|do|can) I bring|what (?:papers|records|reports|documents) (?:do|should|are))\b|क्या (?:लेकर |साथ )?लाऊँ",
    re.I,
)


def start_interview() -> Intake:
    # Only the optional introduction is fixed. Clinical questions use the planner.
    return Intake(
        interview=Interview(topic="name"),
        questions=[
            Question(field="name"),
            Question(field="age"),
            Question(field="gender"),
            Question(field="symptoms"),
        ],
    )


def _contains_identifier(state: Intake, text: str) -> bool:
    # A patient can repeat identifiers in a clinical answer or an edited entry.
    if _PRIVATE.search(text):
        return True
    words = set(_WORDS.findall(text.casefold()))
    for value in (state.name, state.gender):
        if value and words.intersection(_WORDS.findall(value.casefold())):
            return True
    return any(word.isdecimal() and int(word) == state.age for word in words)


def _context(state: Intake, memo: Interview, language: str) -> str:
    # Bound the local prompt. Never include profile identifiers, audio or the transcript.
    if state.field == "review" or memo.revising:
        return ""
    return json.dumps(
        {
            "question": render(state, language).text.split("\n")[0],
            "concerns": [s.name for s in state.symptoms[:4]],
            "recent": [
                (item.kind, item.text[:130])
                for item in memo.observations[-5:]
                if not _contains_identifier(state, item.text)
            ],
            "answered": sorted(memo.handled)[-12:],
        },
        ensure_ascii=False,
    )[:1400]


def _profile_answer(field: str, text: str, answer: str) -> str:
    if answer in _SKIP | _NO:
        return "Skip"
    if field == "name":
        match = re.fullmatch(
            r"(?:my name is|i am|i['’]m|mera naam|मेरा नाम)\s+(.+?)(?:\s+(?:hai|है))?[.!।]?",
            text,
            re.I,
        )
        if match:
            return match[1]
    if field == "age":
        match = re.fullmatch(
            r"(?:(?:i am|i'm|my age is|meri (?:umar|umr|age)|main|मेरी (?:उम्र|आयु)|मैं) )?"
            r"(\d{1,3})(?:\s*(?:years?(?: old)?|saal|sal))?(?: (?:ka|ki))?(?: (?:hai|hu|hoon|हूँ|हूं))?",
            answer,
        )
        if match:
            return match[1]
    if field == "gender":
        return {"purush": "Male", "mahila": "Female"}.get(answer, text)
    return text


def _controls(state: Intake, memo: Interview, raw: str, text: str, language: str) -> bool:
    answer = text.casefold().strip(" .!?।").replace("’", "'")
    request = raw.casefold().strip(" .!?।").replace("’", "'")
    if request in _SKIP:
        answer = request
    if request in _REVIEW and not (request == "finish" and state.field == "review"):
        memo.replacing = None
        memo.revising = False
        state.retries = 0
        focus(state, memo, "review", "review")
        return True
    if memo.replacing is not None:
        if answer != "cancel":
            memo.replace(memo.replacing, None if answer == "remove" else raw)
        memo.replacing = None
        focus(state, memo, "review", "review")
        return True
    if state.field == "edit":
        for index in range(len(memo.observations)):
            if raw == entry(index, language == "hi"):
                memo.replacing = index
                focus(state, memo, "replace")
                return True
        previous = state.active
        advance(state, text, [])
        if previous and not state.find(previous):
            for obs in memo.observations:
                if obs.concern == previous:
                    obs.concern = None
        memo.topic = state.field
        memo.revising = state.field not in {"edit", "review"}
        return True
    if state.field == "review" and answer in {
        "confirm",
        "finish",
        "edit",
        "add a symptom",
        "yes",
        "no",
    }:
        advance(state, text, [])
        memo.topic = state.field
        memo.revising = answer == "add a symptom"
        return True
    if answer.startswith(("actually", "correction", "change ")) and mentioned_symptoms(text):
        if (
            features.severity(text, standalone=False)
            or features.duration(text)
            or any(features.frequency(text))
        ):
            if state.field == "review":
                advance(state, text, [])
                return True
    if state.field in _IDENTITY or (memo.revising and state.field != "symptoms"):
        # Advance the existing queue locally, including retries and edits. Profile
        # answers never consume clinical turns or enter the reader's history.
        if state.field in _IDENTITY:
            text = _profile_answer(state.field, text, answer)
        advance(state, text, [])
        memo.topic = state.field
        if state.field == "review":
            memo.revising = False
        return True
    if answer in _SKIP | _NO and state.field not in {"review", "symptoms"}:
        topic = memo.topic
        memo.handled.add(topic)
        if answer in _SKIP:
            memo.declined.add(topic)
        elif topic in {"history", "medications", "lifestyle"}:
            setattr(state, topic, "None")
        elif topic in {"visit", "test", "treatment", "recurrence"}:
            memo.record(Observation(kind=topic, text=raw))
            memo.denied.add(topic)
        memo.turns += 1
        choose(state, memo)
        return True
    return False


async def respond(state: Intake, raw: str, language: str, reader: Reader | None) -> Response:
    """Keep a volunteered history even when the patient also asks for medical advice."""
    if _ADVICE.search(raw) or raw.endswith("?"):
        parts = re.split(r"(?<=[.!।])\s+", raw)
        if len(parts) > 1 and (_ADVICE.search(parts[-1]) or parts[-1].endswith("?")):
            story = raw[: raw.rfind(parts[-1])].strip()
            if story and state.field not in {"edit", "review", *_IDENTITY}:
                reply = await _answer(state, story, language, reader)
                if _PREPARE.search(parts[-1]) and state.interview:
                    prefix = " ".join(preparation(state.interview, language == "hi"))
                else:
                    prefix = _boundary(language)
                reply.text = prefix + " " + reply.text
                return reply
    return await _answer(state, raw, language, reader)


def _boundary(language: str) -> str:
    return (
        "मैं डॉक्टर के लिए आपकी बात लिखने में मदद कर सकता हूँ। बीमारी या दवा के बारे में डॉक्टर से पूछें।"
        if language == "hi"
        else "I can record what you’ve experienced for your doctor. Please ask them about diagnoses or treatment."
    )


async def _answer(state: Intake, raw: str, language: str, reader: Reader | None) -> Response:
    memo = state.interview
    assert memo
    text = canonical(raw, language, state)
    if _controls(state, memo, raw, text, language):
        return render(state, language)
    if _PREPARE.search(raw):
        prompt = render(state, language)
        prompt.text = " ".join(preparation(memo, language == "hi")) + "\n\n" + prompt.text
        return prompt
    if (
        _ADVICE.search(raw)
        or (raw.endswith("?") and state.field == "symptoms")
        or re.match(r"^(?:is (?:this|it)|could (?:this|it) be|can you diagnose)\b", raw, re.I)
    ):
        prompt = render(state, language)
        prompt.text = _boundary(language) + " " + prompt.text
        return prompt
    if state.field == "review":
        memo.revising = True
    topic = memo.topic
    memo.turns += 1
    # Exact choice taps carry no extra narrative. Everything else, including a
    # familiar symptom or a mid-interview change of topic, gets a full reading.
    literal = (state.field == "severity" and text.isdigit()) or (
        state.field == "frequency"
        and text in {"Rarely", "Occasionally", "Frequently", "All the time"}
    )
    if (
        state.field == "severity"
        and text.isdigit()
        and not features.severity(text, standalone=True)
    ):
        state.retries = 1
        return render(state, language)
    state.retries = 0
    reading = None
    if not literal:
        if reader and not _contains_identifier(state, raw):
            reading = await reader.read(
                raw, state.field if state.active else topic, _context(state, memo, language)
            )
        if reading is None:
            memo.limited = True
    memo.handled.add(topic)
    capture(state, memo, raw, language, reading)
    choose(state, memo, reading.ask if reading else "none")
    return render(state, language)
