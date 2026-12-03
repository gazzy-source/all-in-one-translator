from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from tests.conftest import FakeProvider
from translator_bot.detect import Detection, Verdict
from translator_bot.metrics import Metrics
from translator_bot.orchestrator import Orchestrator, validate
from translator_bot.providers.base import ContextLine, ErrorKind, TranslationJob, TranslationResult


def det(verdict: Verdict = Verdict.OTHER, lang: str = "es", **kw: bool) -> Detection:
    return Detection(lang, 0.9, verdict, **kw)


def orch(**providers: FakeProvider) -> Orchestrator:
    return Orchestrator(dict(providers), Metrics())


async def test_clean_text_routes_to_deepl() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"es", "en"})
    o = orch(gemini=g, deepl=d)
    res = await o.translate(TranslationJob("Vamos a la playa mañana por la tarde", "en", "es"), det())
    assert res is not None and res.provider == "deepl" and not g.jobs


async def test_slang_romanized_mixed_route_to_gemini() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"es", "en", "hi"})
    o = orch(gemini=g, deepl=d)
    await o.translate(TranslationJob("no manches wey", "en", "es"), det(informal=True))
    await o.translate(TranslationJob("kal milte hai bhai sab log", "en", "hi"), det(lang="hi", romanized=True))
    assert len(g.jobs) == 2 and not d.jobs


async def test_mixed_romanized_and_unsure_with_context_use_quality() -> None:
    g = FakeProvider("gemini")
    o = orch(gemini=g)
    await o.translate(TranslationJob("bhai this is so bakwas yaar", "en", "hi"),
                      det(lang="hi", romanized=True, mixed=True))
    await o.translate(TranslationJob("ni modo", "en", reply_to=ContextLine("B", "Are you coming?")),
                      det(Verdict.UNSURE))
    assert [q for _, q in g.jobs] == [True, True]


async def test_inline_never_uses_quality_model() -> None:
    g = FakeProvider("gemini")
    o = orch(gemini=g)
    await o.translate(TranslationJob("ni modo", "en", reply_to=ContextLine("B", "x")), det(Verdict.UNSURE),
                      purpose="inline")
    assert g.jobs[0][1] is False


async def test_fallback_one_hop_on_failure() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"es", "en"})
    d.fail = [ErrorKind.QUOTA]
    o = orch(gemini=g, deepl=d)
    res = await o.translate(TranslationJob("Vamos a la playa mañana por la tarde", "en", "es"), det())
    assert res is not None and res.provider == "gemini"
    assert o.metrics.counters["fallback"] == 1


async def test_transient_retried_once_then_fallback() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"es", "en"})
    g.fail = [ErrorKind.TRANSIENT, ErrorKind.TRANSIENT]
    o = orch(gemini=g, deepl=d)
    res = await o.translate(TranslationJob("no manches wey qué onda", "en", "es"), det(informal=True))
    assert res is not None and res.provider == "deepl" and len(g.jobs) == 2


async def test_all_providers_down_is_silent() -> None:
    g = FakeProvider("gemini")
    g.fail = [ErrorKind.AUTH]
    o = orch(gemini=g)
    assert await o.translate(TranslationJob("hola amigo", "en"), det()) is None
    assert o.breakers["gemini"].state == "open"  # auth errors open the breaker for a long time


async def test_romanized_never_sent_to_deepl_even_as_fallback() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"hi", "en"})
    g.fail = [ErrorKind.QUOTA]
    o = orch(gemini=g, deepl=d)
    assert await o.translate(TranslationJob("kal milte hai bhai", "en", "hi"), det(lang="hi", romanized=True)) is None
    assert not d.jobs


async def test_low_confidence_is_silent() -> None:
    g = FakeProvider("gemini")
    g.confidence = 0.2
    o = orch(gemini=g)
    assert await o.translate(TranslationJob("asdkj qwe", "en"), det(Verdict.UNSURE)) is None


async def test_validation_escalates_to_quality_once() -> None:
    g = FakeProvider("gemini")
    g.overrides["meet at 7:30 at https://x.io"] = "nos vemos"  # drops number + URL
    o = orch(gemini=g)
    res = await o.translate(TranslationJob("meet at 7:30 at https://x.io", "es", "en"), det(lang="en", informal=True))
    assert [q for _, q in g.jobs] == [False, True]
    assert res is not None  # best effort: missing-entity result still better than silence


async def test_identical_output_treated_as_no_translation() -> None:
    g = FakeProvider("gemini")
    g.overrides["Naruto"] = "Naruto"
    o = orch(gemini=g)
    assert await o.translate(TranslationJob("Naruto", "en"), det(Verdict.UNSURE)) is None


async def test_cache_and_context_scoping() -> None:
    g = FakeProvider("gemini")
    o = orch(gemini=g)
    j = TranslationJob("qué onda", "en")
    await o.translate(j, det(informal=True), scope="1")
    await o.translate(TranslationJob("qué onda", "en"), det(informal=True), scope="2")
    assert len(g.jobs) == 1  # context-free: content-addressed, shared
    ctx = (ContextLine("B", "hi"),)
    await o.translate(TranslationJob("qué onda", "en", context=ctx), det(informal=True), scope="1")
    await o.translate(TranslationJob("qué onda", "en", context=ctx), det(informal=True), scope="2")
    assert len(g.jobs) == 3  # context-dependent: never shared across chats


async def test_concurrent_identical_requests_coalesced() -> None:
    g = FakeProvider("gemini", latency=0.05)
    o = orch(gemini=g)
    rs = await asyncio.gather(*(o.translate(TranslationJob("qué onda", "en"), det(informal=True)) for _ in range(5)))
    assert len(g.jobs) == 1 and all(r is not None for r in rs)


def test_validate_flags() -> None:
    j = TranslationJob("Hola, nos vemos a las 5", "en")

    def r(t: str) -> TranslationResult:
        return TranslationResult(True, t, "es", 0.9, "x", "m")

    assert validate(j, r("Hi, see you at 5")) == []
    assert "missing:1" in validate(j, r("Hi, see you later"))
    assert "preamble" in validate(j, r("Translation: Hi, see you at 5"))
    assert "too_long" in validate(j, r("Hi, see you at 5. " * 20))
    assert "empty" in validate(j, r("  "))


async def test_wrong_script_escalates_and_is_not_delivered() -> None:
    g = FakeProvider("gemini")
    g.overrides["boom bro"] = "בום אחי"  # Hebrew letters for a Hindi reader
    o = orch(gemini=g)
    res = await o.translate(TranslationJob("boom bro", "hi", "en"), det(lang="en", informal=True))
    assert res is None  # never delivered in the wrong script
    assert [q for _, q in g.jobs] == [False, True]  # escalated once


async def test_garbled_output_escalates_then_falls_back_to_deepl() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"fr", "ru"})
    g.overrides["Grave, c'était ouf mdr, on remet ça samedi ?"] = "Жестче азец гага Чтев деет завтра?"
    o = orch(gemini=g, deepl=d)
    res = await o.translate(TranslationJob("Grave, c'était ouf mdr, on remet ça samedi ?", "ru", "fr"),
                            det(lang="fr", informal=True))
    assert [q for _, q in g.jobs] == [False, True]  # escalated once, still garbled
    assert res is not None and res.provider == "deepl"  # then the other provider family


async def test_romanized_output_escalates_then_falls_back_to_deepl() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"fr", "hi"})
    g.overrides["Grave, c'était ouf, on remet ça samedi ?"] = "sach mein bahut maza aaya, shanivaar ko phir se?"
    o = orch(gemini=g, deepl=d)
    res = await o.translate(TranslationJob("Grave, c'était ouf, on remet ça samedi ?", "hi", "fr"),
                            det(lang="fr", informal=True))
    assert [q for _, q in g.jobs] == [False, True]
    assert res is not None and res.provider == "deepl"


async def test_finglish_route_requires_explicit_persian_source() -> None:
    d, g = FakeProvider("deepl", supported={"fa", "en"}), FakeProvider("gemini")
    o = orch(deepl=d, gemini=g)
    job = TranslationJob("bebakhshid dir kardam", "en", source_hint="fa", romanized=True)
    assert [r.provider for r in o.route(job, det(lang="fa", romanized=True), "group")] == ["deepl", "gemini"]
    assert [r.provider for r in o.route(TranslationJob(job.text, "en"), det(lang="fa", romanized=True),
                                      "group")] == ["gemini"]


async def test_persian_chat_readings_preserve_roles_plurality_and_context() -> None:
    o = orch()
    for source, expected in [
        ("کلیدا پیششه، پیش من نیست.", "They have the keys. I don’t."),
        ("کتاب پیششه.", "They have the book."),
        ("فایل‌ها پیششه", "They have the files."),
        ("من بهش گفتم، اون به من نگفت.", "I told them, but they didn’t tell me."),
        ("گفت دیر می‌رسد.", "They said they’d be late."),
    ]:
        res = await o.translate(TranslationJob(source, "en", source_hint="fa"), det(lang="fa"))
        assert res and res.translation == expected
    for parent, expected in [("ممنون، چقدر باید بدم؟", "Oh, it’s nothing."), ("ممنون که فرستادی", None)]:
        job = TranslationJob("قابل نداره.", "en", "fa", reply_to=ContextLine("B", parent))
        res = await o.translate(job, det(lang="fa"))
        assert (res.translation if res else None) == expected
    for job in [
        TranslationJob("گفت دیر می‌رسه.", "en", "fa", reply_to=ContextLine("B", "مادرم زنگ زد.")),
        TranslationJob("گفت دیر می‌رسه؟", "en", "fa"),
        TranslationJob("گفت دیر می‌رسه.", "en", "fa", context=(ContextLine("C", "خواهرم فردا میاد"),)),
        TranslationJob("من نگفتم دیر می‌رسه.", "en", "fa"),
        TranslationJob("کلیدا پیششه.", "en", "fa", glossary=(("کلید", "keycard"),)),
        TranslationJob("قابل نداره.", "en", "fa", reply_to=ContextLine("B", "نگفتم چقدر باید بدم.")),
    ]:
        assert await o.translate(job, det(lang="fa")) is None


async def test_persian_chat_readings_defer_when_the_subject_may_not_be_a_person() -> None:
    o = orch()
    order = (ContextLine("C", "سفارشم هنوز نرسیده"),)
    for job in [
        # "said it will arrive late": an order, bus or parcel must not become "they'd be late"
        TranslationJob("گفت دیر می‌رسه.", "en", "fa", context=order),
        # a subject-less arrival question does not establish a person antecedent
        TranslationJob("گفت دیر می‌رسه.", "en", "fa", reply_to=ContextLine("B", "کی می‌رسه؟")),
        TranslationJob("کلیدا پیششه.", "en", "fa", reply_to=ContextLine("B", "چه وقت می‌رسه؟")),
        TranslationJob("من بهش گفتم، اون به من نگفت.", "en", "fa", reply_to=ContextLine("B", "کی میرسه؟")),
        # colloquial and English gender cues defer to contextual translation
        TranslationJob("کلیدا پیششه.", "en", "fa", context=(ContextLine("C", "مامانم کجاست؟"),)),
        TranslationJob("کلیدا پیششه.", "en", "fa", context=(ContextLine("C", "خاله‌ام امروز میاد"),)),
        TranslationJob("کلیدا پیششه.", "en", "fa", context=(ContextLine("C", "Ask my wife"),)),
        TranslationJob("کلیدا پیششه.", "en", "fa", context=(ContextLine("C", "آقاهه رفت"),)),
        TranslationJob("من بهش گفتم، اون به من نگفت.", "en", "fa", context=(ContextLine("C", "I called him"),)),
    ]:
        assert await o.translate(job, det(lang="fa")) is None, job
    colleague = ContextLine("B", "از همکارت خبر داری؟")
    for job, expected in [
        (TranslationJob("گفت دیر می‌رسه.", "en", "fa", reply_to=colleague), "They said they’d be late."),
        (TranslationJob("گفت دیر میرسه", "en", "fa"), "They said they’d be late."),
        (TranslationJob("گفت دیر می رسه", "en", "fa"), "They said they’d be late."),
        (TranslationJob("کلیدا پیششه.", "en", "fa", context=order), "They have the keys."),
        (TranslationJob("من بهش گفتم ولی اون به من نگفت.", "en", "fa"), "I told them, but they didn’t tell me."),
        (TranslationJob("قابل نداره", "en", "fa", reply_to=ContextLine("B", "چقدر شد؟")), "Oh, it’s nothing."),
    ]:
        res = await o.translate(job, det(lang="fa"))
        assert res and res.translation == expected, job


async def test_prefetch_translates_all_gemini_targets_in_one_request() -> None:
    g = FakeProvider("gemini")
    o = orch(gemini=g)
    base = TranslationJob("que onda wey", "en", "es")
    items = [(base, det()), (TranslationJob("que onda wey", "hi", "es"), det()),
             (TranslationJob("que onda wey", "fr", "es"), det())]
    assert await o.prefetch(items, scope="-1") == 3
    assert g.multi_calls == 1 and len(g.jobs) == 3
    for job, d in items:
        res = await o.translate(job, d, scope="-1")
        assert res is not None and res.translation == f"[{job.target}] que onda wey"
    assert len(g.jobs) == 3  # served from the cache: no further requests


async def test_prefetch_leaves_invalid_or_deepl_targets_to_the_normal_path() -> None:
    g, d = FakeProvider("gemini"), FakeProvider("deepl", supported={"es", "en", "hi"})
    g.overrides["que onda wey"] = "kya scene hai"  # Latin script: invalid for Hindi, fine for English
    o = orch(gemini=g, deepl=d)
    clean = "Vamos a la playa mañana por la tarde"
    items = [(TranslationJob("que onda wey", "en", "es"), det()), (TranslationJob("que onda wey", "hi", "es"), det()),
             (TranslationJob(clean, "en", "es"), det())]
    assert await o.prefetch(items, scope="-1") == 1  # only English passed validation
    assert g.multi_calls == 1 and [j.target for j, _ in g.jobs] == ["en", "hi"]  # clean prose stays on DeepL
    await o.translate(items[1][0], det(), scope="-1")
    assert len(g.jobs) > 2  # Hindi was translated again on its own
    single = orch(gemini=FakeProvider("gemini"))
    assert await single.prefetch(items[:1], scope="-1") == 0  # one target: no batch request


async def test_prefetch_failure_is_silent_and_keeps_targets_translatable() -> None:
    g = FakeProvider("gemini")
    g.fail = [ErrorKind.QUOTA]
    o = orch(gemini=g)
    items = [(TranslationJob("que onda wey", t, "es"), det()) for t in ("en", "hi")]
    assert await o.prefetch(items, scope="-1") == 0
    res = await o.translate(items[0][0], det(), scope="-1")
    assert res is not None and res.translation == "[en] que onda wey"


async def test_prefetch_does_not_cache_a_target_named_as_the_source() -> None:
    """One shared source label must not silence a reader of that language on code-switched text."""
    g = FakeProvider("gemini")
    o = orch(gemini=g)
    items = [(TranslationJob("que onda bro, see you", t, "es", mixed=True), det(mixed=True)) for t in ("en", "es")]
    g.overrides["que onda bro, see you"] = "what's up bro, see you"
    real = g.translate

    async def labelled(job: TranslationJob, *, quality: bool, timeout: float) -> TranslationResult:
        res = await real(job, quality=quality, timeout=timeout)
        return replace(res, source_lang="en")  # the batch names English for every target

    g.translate = labelled  # type: ignore[method-assign]
    assert await o.prefetch(items, scope="-1") == 1  # Spanish cached; English left to its own request


async def test_requests_are_labelled_with_their_cause() -> None:
    from translator_bot.orchestrator import Orchestrator
    from translator_bot.providers.base import REQUEST_PURPOSE

    seen: list[str] = []
    gem = FakeProvider("gemini")
    original = gem.translate

    async def spy(job: TranslationJob, *, quality: bool, timeout: float) -> Any:
        seen.append(REQUEST_PURPOSE.get())
        return await original(job, quality=quality, timeout=timeout)

    gem.translate = spy  # type: ignore[method-assign]
    orch = Orchestrator({"gemini": gem}, Metrics())
    await orch.translate(TranslationJob("hola amigos", "en"), None, purpose="inline")
    token = REQUEST_PURPOSE.set("reply_context")
    try:
        await orch.translate(TranslationJob("buenas noches", "en"), None)
    finally:
        REQUEST_PURPOSE.reset(token)
    await orch.translate(TranslationJob("hasta luego", "en"), None)
    assert seen == ["inline", "reply_context", "group"] and REQUEST_PURPOSE.get() == "other"
