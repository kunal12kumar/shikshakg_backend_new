"""The words of a notification, in the student's language. Built at send time from the exam event,
so a notification always reflects the event as it is now, and nothing personal is in the text.

The Hindi text was written by me and has not been reviewed by a Hindi speaker."""

from dataclasses import dataclass
from datetime import date

_MONTHS = {
    "en": [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ],
    "hi": [
        "जनवरी",
        "फ़रवरी",
        "मार्च",
        "अप्रैल",
        "मई",
        "जून",
        "जुलाई",
        "अगस्त",
        "सितंबर",
        "अक्टूबर",
        "नवंबर",
        "दिसंबर",
    ],
}

_TENTATIVE = {"en": " (tentative)", "hi": " (संभावित)"}

_TEXT: dict[str, dict[str, tuple[str, str]]] = {
    "en": {
        "new": ("New date: {exam}", "{title}: {date}{tentative}"),
        "changed": ("Date changed: {exam}", "{title} is now {date}{tentative}"),
        "cancelled": ("Cancelled: {exam}", "{title} has been cancelled."),
        "t7": ("{exam}: 7 days to go", "{title}: {date}{tentative}"),
        "t1": ("{exam}: tomorrow", "{title}: {date}{tentative}"),
        "plan": (
            "Study plan updated: {exam}",
            "The exam date is now {date}{tentative}, so we rebuilt your plan.",
        ),
    },
    "hi": {
        "new": ("नई तारीख़: {exam}", "{title}: {date}{tentative}"),
        "changed": ("तारीख़ बदली: {exam}", "{title} की नई तारीख़: {date}{tentative}"),
        "cancelled": ("रद्द: {exam}", "{title} रद्द कर दिया गया है।"),
        "t7": ("{exam}: 7 दिन बाकी", "{title}: {date}{tentative}"),
        "t1": ("{exam}: कल", "{title}: {date}{tentative}"),
        "plan": (
            "स्टडी प्लान अपडेट: {exam}",
            "परीक्षा की तारीख़ अब {date}{tentative} है, इसलिए आपका प्लान दोबारा बनाया गया।",
        ),
    },
}
MAX_TITLE = 60
MAX_BODY = 170


@dataclass(frozen=True, slots=True)
class EventFacts:
    exam_name: str
    event_title: str
    when: date  # the date that matters: the deadline for an application window, else the start
    certainty: str


def format_date(day: date, language: str) -> str:
    lang = language if language in _MONTHS else "en"
    return f"{day.day} {_MONTHS[lang][day.month - 1]} {day.year}"


def render(language: str, variant: str, facts: EventFacts) -> tuple[str, str]:
    """(title, body). A cancelled event reads as a cancellation whatever the variant."""
    lang = language if language in _TEXT else "en"
    key = "cancelled" if facts.certainty == "cancelled" else variant
    title_template, body_template = _TEXT[lang][key]
    tentative = _TENTATIVE[lang] if facts.certainty == "tentative" else ""
    title = title_template.format(exam=facts.exam_name)
    body = body_template.format(
        title=facts.event_title, date=format_date(facts.when, lang), tentative=tentative
    )
    return _clip(title, MAX_TITLE), _clip(body, MAX_BODY)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# For text that is not built from an exam event (an announcement is written by staff).
clip = _clip
