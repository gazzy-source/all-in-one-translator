"""End-to-end (MOCKED Telegram/providers) for media in groups and for inline mode."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from aiogram import Dispatcher
from aiogram.types import Update

from tests.conftest import (
    BOT_ID,
    GROUP_ID,
    HINDI,
    OUTSIDER,
    OWNER,
    SPANISH_SPEAKER,
    FakeProvider,
    FakeSession,
    FakeTelegram,
    group_message,
)
from tests.fixtures import blank_image, text_image
from tests.test_e2e_group import Harness, make_settings
from tests.test_media import FakeVision
from translator_bot.app import App
from translator_bot.handlers import build_routers


@pytest.fixture
async def mh(tmp_path: Path, detector: Any) -> Any:
    tg = FakeTelegram(members={GROUP_ID: {OWNER, HINDI, OUTSIDER, SPANISH_SPEAKER, BOT_ID}}, admins={GROUP_ID})
    gemini = FakeProvider("gemini")
    vision = FakeVision()
    app = App(make_settings(tmp_path, MEDIA_ENABLED=True, MEDIA_WORKERS=1), session=FakeSession(tg),
              providers={"gemini": gemini}, detector=detector, vision=vision)
    await app.start()
    await app.storage.upsert_chat(GROUP_ID, title="Test Group", enabled=True, bot_is_admin=True)
    await app.storage.upsert_user(OWNER, lang="es", onboarded=True)
    dp = Dispatcher()
    for r in build_routers(app):
        dp.include_router(r)
    h = Harness(app, dp, tg, gemini, gemini)
    h.vision = vision  # type: ignore[attr-defined]
    yield h
    await app.stop()


def sticker(fid: str) -> dict[str, Any]:
    return {"sticker": {"file_id": fid, "file_unique_id": f"uniq-{fid}", "type": "regular", "width": 512,
                        "height": 512, "is_animated": False, "is_video": False}}


@pytest.mark.media
async def test_sticker_text_translated_privately(mh: Harness) -> None:
    mh.tg.files["st1"] = text_image("NO WAY BRO", transparent=True, fmt="WEBP")
    await mh.send(group_message(sender=SPANISH_SPEAKER, name="Maria", extra=sticker("st1")))
    await mh.idle(timeout=60)
    sent = mh.tg.ephemeral_to(OWNER)
    assert len(sent) == 1 and sent[0].params["text"].startswith("¡NI DE BROMA!")  # translation only
    assert mh.tg.public_group_output() == []
    # the same sticker again: cached, no new download, no new vision call
    await mh.send(group_message(sender=SPANISH_SPEAKER, extra=sticker("st1")))
    await mh.idle(timeout=60)
    assert len(mh.tg.ephemeral_to(OWNER)) == 2
    assert mh.vision.calls == [1]  # type: ignore[attr-defined]
    assert sum(1 for c in mh.tg.calls if c.method == "GetFile") == 1


@pytest.mark.media
async def test_sticker_translated_in_private_chat(mh: Harness) -> None:
    from tests.test_e2e_group import dm

    await mh.app.storage.upsert_user(OUTSIDER, lang="es")
    mh.tg.files["st9"] = text_image("NO WAY BRO", transparent=True, fmt="WEBP")
    await mh.send(dm(OUTSIDER, mid=21, **sticker("st9")))
    mh.tg.files["st10"] = blank_image()
    await mh.send(dm(OUTSIDER, mid=22, **sticker("st10")))
    await mh.idle(timeout=60)
    a, b = mh.tg.dms_to(OUTSIDER)
    assert a.params["text"] == "¡NI DE BROMA!"  # only the translation
    assert "couldn't find any text" in b.params["text"]
    assert mh.tg.public_group_output() == []


@pytest.mark.media
async def test_photo_sent_as_file_translated_in_private_chat(mh: Harness) -> None:
    """Live simulation 2026-12-08: an uncompressed photo (sent as a file) got the generic "Send me text,
    stickers..." help instead of a translation."""
    from tests.test_e2e_group import dm

    await mh.app.storage.upsert_user(OUTSIDER, lang="es")
    mh.tg.files["doc1"] = text_image("NO WAY BRO", fmt="JPEG")
    await mh.send(dm(OUTSIDER, mid=31, document={"file_id": "doc1", "file_unique_id": "udoc1",
                                                 "file_name": "IMG_2041.jpg", "mime_type": "image/jpeg"}))
    await mh.idle(timeout=60)
    (a,) = mh.tg.dms_to(OUTSIDER)
    assert a.params["text"] == "¡NI DE BROMA!"
    assert mh.tg.public_group_output() == []


@pytest.mark.media
async def test_private_unreadable_or_too_big_file_says_why(mh: Harness) -> None:
    """Live simulation 2026-12-08: a 10 MB image file and a damaged one were both answered "Translation is
    unavailable right now - please try again in a minute", which a retry can never fix."""
    from tests.test_e2e_group import dm

    await mh.app.storage.upsert_user(OUTSIDER, lang="es")
    mh.tg.files["big"] = b"x"
    await mh.send(dm(OUTSIDER, mid=41, document={"file_id": "big", "file_unique_id": "ubig", "file_name": "scan.png",
                                                 "mime_type": "image/png", "file_size": 10_500_000}))
    mh.tg.files["bad"] = bytes([255, 216, 255]) + b"0" * 5000
    await mh.send(dm(OUTSIDER, mid=42, document={"file_id": "bad", "file_unique_id": "ubad", "file_name": "x.jpg",
                                                 "mime_type": "image/jpeg"}))
    await mh.idle(timeout=60)
    big, bad = mh.tg.dms_to(OUTSIDER)
    assert "too big" in big.params["text"] and "unavailable" not in big.params["text"]
    assert "couldn't open" in bad.params["text"] and "unavailable" not in bad.params["text"]
    assert mh.tg.calls and not any(c.method == "GetFile" and c.params.get("file_id") == "big" for c in mh.tg.calls)


@pytest.mark.media
async def test_private_media_timeout_says_slow_and_keeps_pool(mh: Harness) -> None:
    """Live 2026-11-22 (1/8-core VM): two GIFs hit the 30 s worker timeout; the user was told "no text", and the
    pool recycle made the next job reload the OCR model and time out as well."""
    from tests.test_e2e_group import dm
    from translator_bot.media.processor import _WorkerTimeout

    proc = mh.app.media
    assert proc is not None
    recycled: list[bool] = []

    async def slow(fn: Any, *a: Any, **k: Any) -> Any:
        raise _WorkerTimeout(fn.__name__)

    proc._run = slow  # type: ignore[method-assign]
    proc._recycle_pool = lambda: recycled.append(True)  # type: ignore[method-assign]
    mh.tg.files["st11"] = text_image("NO WAY BRO", transparent=True, fmt="WEBP")
    await mh.send(dm(OUTSIDER, mid=31, **sticker("st11")))
    await mh.idle(timeout=60)
    [out] = mh.tg.dms_to(OUTSIDER)
    assert "took too long" in out.params["text"] and recycled == []


@pytest.mark.media
async def test_textless_sticker_silent(mh: Harness) -> None:
    mh.tg.files["st2"] = blank_image()
    await mh.send(group_message(sender=SPANISH_SPEAKER, extra=sticker("st2")))
    await mh.idle(timeout=60)
    assert mh.tg.ephemeral_to(OWNER) == [] and mh.vision.calls == []  # type: ignore[attr-defined]


@pytest.mark.media
async def test_already_target_language_sticker_silent(mh: Harness) -> None:
    await mh.app.storage.upsert_user(OWNER, lang="en")  # FakeVision says the sticker text is English
    mh.tg.files["st3"] = text_image("NO WAY BRO", transparent=True, fmt="WEBP")
    await mh.send(group_message(sender=SPANISH_SPEAKER, extra=sticker("st3")))
    await mh.idle(timeout=60)
    assert mh.tg.ephemeral_to(OWNER) == []


async def test_caption_translated(mh: Harness) -> None:
    photo = {"photo": [{"file_id": "p1", "file_unique_id": "pu1", "width": 64, "height": 64}]}
    mh.tg.files["p1"] = blank_image(fmt="PNG", transparent=False)
    await mh.send(group_message(caption="Look at this amazing view from the mountain", sender=SPANISH_SPEAKER,
                                extra=photo))
    await mh.idle(timeout=60)
    sent = mh.tg.ephemeral_to(OWNER)
    assert len(sent) == 1 and "[es] Look at this amazing view" in sent[0].params["text"]


# --- inline -------------------------------------------------------------------------------------


def inline_update(uid: int, query: str, qid: str = "q1") -> Update:
    return Update.model_validate({"update_id": int(time.time() * 1000) % 10**9, "inline_query": {
        "id": qid, "from": {"id": uid, "is_bot": False, "first_name": "U"}, "query": query, "offset": ""}})


def answers(tg: FakeTelegram) -> list[dict[str, Any]]:
    return [c.params for c in tg.calls if c.method == "AnswerInlineQuery"]


async def test_inline_translates_to_english(mh: Harness) -> None:
    await mh.app.storage.upsert_user(OWNER, inline_lang=None)
    await mh.dp.feed_update(mh.app.bot, inline_update(OWNER, "Que locura jajaja 😂"))
    [a] = answers(mh.tg)
    first = a["results"][0]
    assert first["title"] == "🇬🇧 That's crazy hahaha 😂"  # flag of the language it's written into
    assert first["input_message_content"]["message_text"] == "That's crazy hahaha 😂"  # sends the real text
    assert first["description"].startswith("English") and a["is_personal"] is True
    assert "parse_mode" not in first["input_message_content"]  # plain text: no markdown breakage


async def test_inline_already_english_and_empty(mh: Harness) -> None:
    await mh.dp.feed_update(mh.app.bot, inline_update(OWNER, "Are you coming tonight?", "q2"))
    await mh.dp.feed_update(mh.app.bot, inline_update(OWNER, "   ", "q3"))
    a2, a3 = answers(mh.tg)
    assert a2["results"][0]["title"].startswith("Already in English")
    assert a3["results"] == [] and "button" in a3
    assert mh.gemini.jobs == []


async def test_inline_denied_for_unapproved(mh: Harness) -> None:
    await mh.dp.feed_update(mh.app.bot, inline_update(OUTSIDER, "Hola amigos"))
    [a] = answers(mh.tg)
    assert a["results"] == [] and "Private" in a["button"]["text"] and mh.gemini.jobs == []


async def test_inline_debounce_only_latest_query_translated(mh: Harness) -> None:
    import asyncio

    await asyncio.gather(*(mh.dp.feed_update(mh.app.bot, inline_update(OWNER, q, f"id{i}"))
                           for i, q in enumerate(["Que", "Que loc", "Que locura jajaja 😂"])))
    assert len(mh.gemini.jobs) == 1  # superseded keystrokes never reach the provider
    assert len(answers(mh.tg)) == 1


async def test_inline_provider_failure_no_stacktrace(mh: Harness) -> None:
    from translator_bot.providers.base import ErrorKind

    mh.gemini.fail = [ErrorKind.TRANSIENT, ErrorKind.TRANSIENT]
    await mh.dp.feed_update(mh.app.bot, inline_update(OWNER, "Ich komme morgen etwas später", "z"))
    [a] = answers(mh.tg)
    assert a["results"] == [] and "unavailable" in a["button"]["text"]


@pytest.mark.media
async def test_caption_edit_refreshes_caption_guided_reading(mh: Harness) -> None:
    import time as _time

    photo = {"photo": [{"file_id": "p9", "file_unique_id": "pu9", "width": 512, "height": 512}]}
    mh.tg.files["p9"] = text_image("NO WAY BRO")
    msg = group_message(caption="Look at this sign", sender=SPANISH_SPEAKER, message_id=4242, extra=photo)
    await mh.send(msg)
    await mh.idle(timeout=60)
    first = mh.tg.ephemeral_to(OWNER)
    assert len(first) == 1 and "¡NI DE BROMA!" in first[0].params["text"]
    calls_before = len(mh.vision.calls)  # type: ignore[attr-defined]
    edited = dict(msg, caption="Look at this funny sign", edit_date=int(_time.time()))
    await mh.send(edited, edited=True)
    await mh.idle(timeout=60)
    edits = mh.tg.ephemeral_edits_to(OWNER)
    assert len(edits) == 1
    text = edits[0].params["text"]
    assert "funny sign" in text and "¡NI DE BROMA!" in text  # caption updated, image text kept
    assert len(mh.vision.calls) == calls_before + 1  # type: ignore[attr-defined]  # changed vision hint
    assert len(mh.tg.ephemeral_to(OWNER)) == 1  # edited in place, not a new message


async def test_inline_offers_the_languages_the_group_reads(mh: Harness) -> None:
    """A Spanish speaker typing "@bot ..." in a group with Hindi and English readers gets both, flagged."""
    await mh.app.storage.set_approved(HINDI, True, by=OWNER)
    await mh.app.storage.upsert_user(HINDI, lang="hi")
    await mh.app.storage.set_approved(OUTSIDER, True, by=OWNER)
    await mh.app.storage.upsert_user(OUTSIDER, lang="en")
    await mh.dp.feed_update(mh.app.bot, inline_update(OWNER, "Que locura jajaja 😂", "multi"))
    [a] = answers(mh.tg)
    titles = [r["title"] for r in a["results"]]
    assert any(t.startswith("🇮🇳") for t in titles) and any(t.startswith("🇬🇧") for t in titles)
    assert titles[-1] == "Translation + original"


async def test_tr_reply_translates_for_me_only(mh: Harness) -> None:
    original = group_message("Que locura jajaja 😂", sender=SPANISH_SPEAKER)
    await mh.send(original)
    await mh.idle()
    await mh.app.storage.upsert_user(OWNER, lang="en", paused=True)  # paused: /tr still works on demand
    cmd = group_message("/tr", sender=OWNER, reply_to=original)
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    await mh.idle()
    [placeholder] = mh.tg.ephemeral_to(OWNER)  # instant "⏳ Translating…", replied to the original
    assert placeholder.params["text"].startswith("⏳")
    assert placeholder.params["reply_parameters"]["message_id"] == original["message_id"]
    assert mh.tg.ephemeral_edits_to(OWNER)[-1].params["text"] == "That's crazy hahaha 😂"  # filled in place
    assert mh.tg.public_group_output() == []


async def test_tr_text_gives_copy_and_send_in_the_groups_language(mh: Harness) -> None:
    await mh.app.storage.set_approved(OUTSIDER, True, by=OWNER)
    await mh.app.storage.upsert_user(OUTSIDER, lang="en")
    cmd = group_message("/tr Que locura jajaja 😂", sender=OWNER)  # OWNER reads Spanish; the group reads English
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    await mh.idle()
    edit = mh.tg.ephemeral_edits_to(OWNER)[-1]
    assert edit.params["text"] == "🇬🇧 That's crazy hahaha 😂"
    copies, send = edit.params["reply_markup"]["inline_keyboard"]
    assert copies[0]["copy_text"]["text"] == "That's crazy hahaha 😂"
    assert send[0]["switch_inline_query_current_chat"] == "Que locura jajaja 😂"
    assert mh.tg.public_group_output() == []


async def test_tr_text_translates_into_every_group_language_it_isnt_already_in(mh: Harness) -> None:
    """Live 2026-11-23: an English reader wrote "/tr kya horha hai" in a group with a Hindi and an English
    reader; the bot only tried Hindi and said "already Hindi". The English reader must get it."""
    await mh.app.storage.upsert_user(OWNER, lang="en")
    await mh.app.storage.set_approved(HINDI, True, by=OWNER)
    await mh.app.storage.upsert_user(HINDI, lang="hi")
    await mh.app.storage.set_approved(OUTSIDER, True, by=OWNER)
    await mh.app.storage.upsert_user(OUTSIDER, lang="en")
    cmd = group_message("/tr yaar kya scene hai", sender=OWNER)
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    await mh.idle()
    edit = mh.tg.ephemeral_edits_to(OWNER)[-1]
    assert edit.params["text"] == "🇬🇧 dude, what's the plan?"  # Hindi reader skipped: it's already Hindi
    assert mh.tg.public_group_output() == []


async def test_tr_needs_approval(mh: Harness) -> None:
    cmd = group_message("/tr hola", sender=OUTSIDER)
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    [eph] = mh.tg.ephemeral_to(OUTSIDER)
    assert "approve" in eph.params["text"] and mh.gemini.jobs == []


async def test_tr_respects_disabled_group(mh: Harness) -> None:
    await mh.app.storage.upsert_chat(GROUP_ID, enabled=False)
    mh.app.pipeline.invalidate_chat(GROUP_ID)  # type: ignore[union-attr]
    cmd = group_message("/tr Que locura jajaja 😂", sender=OWNER)
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    await mh.idle()
    [eph] = mh.tg.ephemeral_to(OWNER)
    assert "switched off" in eph.params["text"] and mh.gemini.jobs == []


async def test_group_ocr_fallback_stays_in_its_group(mh: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    p = mh.app.pipeline
    assert p
    uid = "uniq-local"
    await mh.app.storage.put_media(uid, has_text=True, text="shared sign", source_lang="en",
                                   confidence=1.0, translations={})

    async def contextual(*args: Any, **kwargs: Any) -> tuple[str, str, str]:
        return "local wording", "en", ""

    monkeypatch.setattr(p, "_translate_outcome", contextual)
    await mh.send(group_message(sender=SPANISH_SPEAKER, extra=sticker("local")))
    await mh.idle(timeout=60)
    assert "local wording" in mh.tg.ephemeral_to(OWNER)[0].params["text"]
    stored = await mh.app.storage.get_media(uid, 86400)
    assert stored and stored["translations"] == {}

async def test_media_retry_reports_current_outcome(mh: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_e2e_group import dm
    from translator_bot.media.processor import _WorkerTimeout

    proc = mh.app.media
    assert proc
    original = proc._run
    attempts = 0

    async def timeout_once(fn: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _WorkerTimeout(fn.__name__)
        return await original(fn, *args, **kwargs)

    monkeypatch.setattr(proc, "_run", timeout_once)
    mh.tg.files["retry"] = blank_image()
    for mid in (500, 501):
        await mh.send(dm(OUTSIDER, mid=mid, **sticker("retry")))
        await mh.idle(timeout=60)
    first, second = mh.tg.dms_to(OUTSIDER)
    assert "took too long" in first.params["text"]
    assert "couldn't find any text" in second.params["text"]


async def test_tr_text_offers_send_only_with_inline_access(mh: Harness) -> None:
    """Send opens inline mode; a reader approved only by this group's admins would get a locked picker."""
    await mh.app.storage.set_chat_approved(OUTSIDER, GROUP_ID, True, by=OWNER)
    await mh.app.storage.upsert_user(OUTSIDER, lang="en")
    cmd = group_message("/tr That's crazy hahaha 😂", sender=OUTSIDER)  # OWNER reads Spanish
    cmd["entities"] = [{"type": "bot_command", "offset": 0, "length": 3}]
    await mh.send(cmd)
    await mh.idle()
    rows = mh.tg.ephemeral_edits_to(OUTSIDER)[-1].params["reply_markup"]["inline_keyboard"]
    assert all("copy_text" in b for b in rows[0]) and len(rows) == 1
    assert mh.tg.public_group_output() == []
