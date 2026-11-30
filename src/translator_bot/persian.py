"""Conservative hints for Persian chat. Original messages and protected entities stay intact."""

from __future__ import annotations

import regex as re

from translator_bot.providers.base import TranslationJob

# Distinctive Persian verb forms and chat expressions in Latin script. Shared greetings
# (salam, merci) and short prepositions cannot establish the source language.
DISTINCTIVE = frozenset({
    "bebakhshid", "bebakhshin", "bebakhshidam", "motasefam", "dirkardam", "kardam", "kardim", "kardi",
    "kardan", "budam", "boodam", "bodam", "boodim", "budim", "boodan", "mikonam", "mikoni", "mikonim",
    "nemikonam", "mikham", "mikhastam", "nemikham", "nemidunam", "nemidoonam", "midunam", "midoonam",
    "miram", "mirim", "miyay", "miyam", "miam", "mishi", "mishe", "misheh", "misham", "chetori",
    "chetory", "chetore", "chetoreh", "khubi", "khoobi", "khobam", "khoobam", "mamnoon", "mamnun",
    "kheili", "kheyli", "khoshhal", "khaste", "nabashi", "nabashid", "damet", "ghorboonet", "ghorbunet",
    "nakone", "montazer", "mundi", "moondi", "dastet", "nemitunam", "nemitoonam", "biayam", "biam",
    "nagofteam", "nagoftam", "nagoftim", "nagofte", "emtehan", "daram", "digeh", "dadash", "khodafez", "khodahafez",
})
CHAT_IDIOM = re.compile(r"(?<!\p{L})(?:دمت\s+گرم|حال\s+داد|دمتون\s+گرم|دستت\s+درد\s+نکنه|خیلی\s+چسبید)(?!\p{L})")


# Auxiliary readings only when every word is covered. Short ambiguous words are never language evidence alone.
_READINGS = {
    "man": "من", "ke": "که", "alan": "الان", "bia": "بیا", "tu": "تو", "tooye": "توی", "dir": "دیر",
    "dard": "درد", "farda": "فردا", "trafik": "ترافیک", "emtehan": "امتحان", "daram": "دارم",
    "bebakhshid": "ببخشید", "kardam": "کردم", "budam": "بودم", "boodam": "بودم",
    "nemitunam": "نمی‌تونم", "nemitoonam": "نمی‌تونم", "biam": "بیام", "biayam": "بیایم",
    "dastet": "دستت", "nakone": "نکنه", "montazer": "منتظر", "mundi": "موندی", "moondi": "موندی",
    "nagofteam": "نگفتم", "nagoftam": "نگفتم", "nagoftim": "نگفتیم", "khasti": "خواستی",
    "khaste": "خسته", "nabashi": "نباشی", "kheyli": "خیلی", "kheili": "خیلی", "residam": "رسیدم",
}
# These also occur in English or as names. Use only as corroboration for a distinctive verb.
_SUPPORT = frozenset({"man", "alan", "bia", "farda", "ke", "dir", "dard", "tu"})


def finglish_words(words: list[str]) -> frozenset[str]:
    strong = DISTINCTIVE.intersection(words)
    if not strong:
        return frozenset()
    weak = _SUPPORT.intersection(words)
    if len(strong) < 2 and len(weak) < 2:
        return frozenset()
    hits = strong | weak
    return hits if len(hits) / len(words) >= 0.25 else frozenset()


def reading(text: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z\p{Extended_Pictographic}\p{Emoji_Modifier}\p{Regional_Indicator}\u200d\ufe0f\s,.!?;…،؟'-]+", text):
        return None
    words = re.findall(r"[A-Za-z]+", text)
    if (not words or any(w.lower() not in _READINGS for w in words)
            or any(not w.islower() for w in words[1:]) or not finglish_words([w.lower() for w in words])):
        return None
    return str(re.sub(r"[A-Za-z]+", lambda m: _READINGS[m[0].lower()], text))

# Whole utterances only. An extra name, quotation, negation or second clause must go through
# contextual translation instead of inheriting a reading from a substring.
_NOUN = {"کلید": "key", "کتاب": "book", "فایل": "file", "بلیط": "ticket", "بلیت": "ticket"}
_POSSESSION = re.compile(r"(کلید|کتاب|فایل|بلیط|بلیت)(?:‌?(ا|ها))? پیششه(?:،? پیش من نیست)?")
_TOLD = re.compile(r"من بهش گفتم(?:،|،? ولی|،? اما)? (?:اون|او) به من نگفت")
_LATE = frozenset({"گفت دیر می‌رسه", "گفت دیر میرسه", "گفت دیر می رسه","گفت دیر می‌رسد"})
# Replies that name a person as the topic. A subject-less "when does it arrive?" could be about a parcel.
_PERSON_QUESTION = re.compile(r"از (?:همکارت|دوستت|هم‌تیمیت) خبر داری")
_PRICE_QUESTION = re.compile(
    r"(?:(?:مرسی|ممنون)[،,]? )?(?:(?:چقدر|چند) (?:باید (?:بدم|بدهم|پرداخت کنم)|میشه|می‌شه|شد|تومنه)|قیمتش چنده)")
# Any gendered word in the surrounding chat may be the antecedent; contextual translation decides then.
_GENDER_CUE = re.compile(
    r"(?i)(?<!\p{L})(?:he|she|him|his|her|hers|himself|herself|mother|father|mom|mum|dad|sister|brother|"
    r"son|daughter|wife|husband|girlfriend|boyfriend|girl|boy|woman|man|guy|lady|mr|mrs|ms|uncle|aunt|"
    r"(?:مادر|پدر|مامان|بابا|خواهر|برادر|داداش|آبجی|دختر|پسر|شوهر|همسر|زن|مرد|خانم|خانوم|آقا|آقای|"
    r"عمو|دایی|عمه|خاله)(?:‌?(?:م|ت|ش|مان|تان|شان|مون|تون|شون|ام|ات|اش|ه|هه|ها|های))?)(?!\p{L})")
_ARABIC_LETTERS = str.maketrans({"ي": "ی", "ك": "ک"})


def _clause(text: str) -> str:
    return " ".join(text.translate(_ARABIC_LETTERS).strip().rstrip(".؟?!").split())


def english_chat(job: TranslationJob) -> str | None:
    """High-confidence readings for short utterances where NMT guessed gender, number or a commitment."""
    if (job.target != "en" or job.source_hint != "fa" or job.glossary or job.html or job.style != "chat"
            or "\n" in job.text or len(job.text) > 100):
        return None
    # Keep questions, emphasis and emoji with the normal translator. A question cannot turn into a statement.
    source = " ".join(job.text.translate(_ARABIC_LETTERS).split()).removesuffix(".").rstrip()
    parent = _clause(job.reply_to.text) if job.reply_to else None
    if source in {"قابل نداره", "قابلی نداره", "قابل ندارد"}:
        if parent is not None and _PRICE_QUESTION.fullmatch(parent):
            return "Oh, it’s nothing."  # courtesy, without promising that a purchase is free
        return None
    person_reply = parent is not None and bool(_PERSON_QUESTION.fullmatch(parent))
    if (parent is not None and not person_reply) or any(_GENDER_CUE.search(line.text) for line in job.context):
        return None
    if source in _LATE:
        # The arriving subject may be a thing ("my order"): only a person question or an empty chat settles it.
        return "They said they’d be late." if person_reply or not job.context else None
    if _TOLD.fullmatch(source):
        return "I told them, but they didn’t tell me."
    if m := _POSSESSION.fullmatch(source):
        noun = _NOUN[m[1]] + ("s" if m[2] else "")
        return f"They have the {noun}." + (" I don’t." if source.endswith("پیش من نیست") else "")
    return None
