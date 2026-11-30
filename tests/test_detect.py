"""Language gate tests. The full labelled corpus also runs as a regression gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from translator_bot.detect import LanguageDetector, Verdict

CORPUS = json.loads((Path(__file__).parent.parent / "benchmarks" / "detection_corpus.json").read_text("utf-8"))


@pytest.mark.parametrize("case", CORPUS, ids=lambda c: f"{c['target']}:{c['text'][:30]}")
def test_corpus_case(detector: LanguageDetector, case: dict[str, str]) -> None:
    d = detector.detect(case["text"], case["target"])
    if case["expect"] == "skip":
        assert d.verdict is not Verdict.OTHER, f"false translation: {d}"
    elif case["expect"] == "translate":
        assert d.verdict is not Verdict.TARGET, f"missed translation: {d}"
        if case.get("lang") and d.verdict is Verdict.OTHER and d.lang:
            # ms/id are mutually intelligible and often indistinguishable on short text
            assert d.lang == case["lang"] or {d.lang, case["lang"]} == {"ms", "id"}


def test_unsure_rate_bounded(detector: LanguageDetector) -> None:
    unsure = sum(detector.detect(c["text"], c["target"]).verdict is Verdict.UNSURE for c in CORPUS)
    assert unsure / len(CORPUS) <= 0.12  # deferred-to-provider budget


@pytest.mark.parametrize(("text", "lang"), [
    ("kal milte hai bhai", "hi"), ("mujhe nahi pata yaar", "hi"), ("bhai tu kab aa raha hai?", "hi")])
def test_romanized_hindi(detector: LanguageDetector, text: str, lang: str) -> None:
    d = detector.detect(text, "en")
    assert d.verdict is Verdict.OTHER and d.lang == lang and d.romanized


def test_romanized_hindi_is_target_for_hindi_reader(detector: LanguageDetector) -> None:
    assert detector.detect("kal milte hai bhai", "hi").verdict is Verdict.TARGET


def test_mixed_language(detector: LanguageDetector) -> None:
    d = detector.detect("bro, esto está insane", "en")
    assert d.verdict is Verdict.OTHER and d.lang == "es"
    d = detector.detect("मैं ठीक हूँ, thanks for asking", "en")
    assert d.mixed and d.verdict is not Verdict.TARGET


def test_neutral_and_laughter(detector: LanguageDetector) -> None:
    for t in ("ok", "lol", "jajaja", "😂", "gg wp"):
        d = detector.detect(t, "es")
        assert d.verdict is Verdict.TARGET and d.neutral


def test_weak_evidence_is_not_confident(detector: LanguageDetector) -> None:
    for t in ("Naruto", "Mohammed", "si"):
        assert detector.detect(t, "en").verdict is Verdict.UNSURE


def test_same_script_neighbours(detector: LanguageDetector) -> None:
    assert detector.detect("Привет, как дела?", "en").lang == "ru"
    assert detector.detect("Привіт, як справи?", "en").lang == "uk"
    assert detector.detect("Привіт, як справи?", "ru").verdict is not Verdict.TARGET


def test_laughter_in_any_script_and_accentless_vietnamese_are_informal(detector: LanguageDetector) -> None:
    # informal -> LLM route; DeepL left "555" untranslated and misread accentless Vietnamese (live holdout)
    for text in ("555 ขำมากเลยอะ เดี๋ยวคืนนี้เจอกันนะ", "ㅋㅋㅋ 오늘 뭐해?", "хахаха ну ты даёшь", "ههههه شو هاد"):
        assert detector.detect(text, "en").informal, text
    assert detector.detect("toi nay di an lau khong may ba", "en").informal
    for text in ("Где встречаемся завтра?", "मीटिंग कल है", "hôm nay mệt xỉu luôn á"):
        assert not detector.detect(text, "en").informal, text


@pytest.mark.parametrize("text", [
    "bebakhshid dir kardam, tu trafik budam",
    "kheyli khaste boodam",
    "salam chetori khoobi?",
])
def test_romanized_persian_uses_chat_route(detector: LanguageDetector, text: str) -> None:
    result = detector.detect(text, "en")
    assert result.lang == "fa" and result.romanized and result.verdict is Verdict.OTHER
    assert detector.detect(text, "fa").verdict is Verdict.TARGET


def test_finglish_needs_distinct_evidence(detector: LanguageDetector) -> None:
    for text in ("Salam, are we meeting tomorrow?", "merci merci", "kardam kardam", "yalla habibi"):
        assert detector.detect(text, "en").lang != "fa"
    assert detector.detect("bebakhshid nemidunam please check the schedule", "fa").verdict is not Verdict.TARGET


def test_persian_idiom_uses_informal_route(detector: LanguageDetector) -> None:
    assert detector.detect("دمت گرم داداش، خیلی حال داد 😂", "en").informal


@pytest.mark.parametrize("text", [
    "من فردا online نیستم، please ping Sara instead.",
    "dastet dard nakone ke montazer mundi",
    "man nagofteam alan bia",
    "nemitunam biam, farda emtehan daram",
])
def test_source_for_persian_chat_replies(detector: LanguageDetector, text: str) -> None:
    d = detector.detect(text, "en")
    assert d.lang == "fa" and d.verdict is Verdict.OTHER
    assert d.romanized == text.isascii()
    assert d.mixed == (not text.isascii())


def test_finglish_readings_leave_names_handles_and_unknown_words_alone() -> None:
    from translator_bot import persian

    assert persian.reading("man nagofteam alan bia") == "من نگفتم الان بیا"
    assert persian.reading("dastet dard nakone 🙏🏽") == "دستت درد نکنه 🙏🏽"
    for text in ("man nagofteam Alan bia", "@alan man nagofteam bia", "man nagofteam unknown bia", "man alan bia"):
        assert persian.reading(text) is None
