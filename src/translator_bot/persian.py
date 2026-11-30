"""Conservative hints for Persian chat. Original messages and protected entities stay intact."""

from __future__ import annotations

import regex as re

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
