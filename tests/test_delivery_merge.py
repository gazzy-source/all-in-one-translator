"""Busy groups: translations waiting for the same reader's send slot leave as one message (one API call),
so readers stop losing translations to the send budget while the bot stays inside Telegram's limits."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from translator_bot.delivery import Deliverer, Delivery, DeliveryError, drain_deliveries
from translator_bot.metrics import Metrics
from translator_bot.recipients import Recipient
from translator_bot.storage import Storage

CHAT, READER = -100, 42


class GatedTransport:
    """The send slot opens only when the test says so; every send and edit is recorded."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.fail: DeliveryError | None = None
        self.sends: list[dict[str, Any]] = []
        self.edits: list[tuple[int, str]] = []
        self.next_id = 100

    async def acquire(self, chat_id: int, user_id: int, *, max_wait: float | None = None) -> None:
        await self.gate.wait()
        if self.fail:
            raise self.fail

    async def send_ephemeral(self, chat_id: int, user_id: int, text_html: str, *, reply_to: int | None,
                             thread_id: int | None) -> int:
        self.next_id += 1
        self.sends.append({"text": text_html, "reply_to": reply_to, "id": self.next_id})
        return self.next_id

    async def edit_ephemeral(self, chat_id: int, user_id: int, ephemeral_id: int, text_html: str) -> None:
        self.edits.append((ephemeral_id, text_html))

    async def send_private(self, user_id: int, text_html: str) -> int:
        raise AssertionError("no private fallback expected")


@pytest.fixture
async def storage() -> AsyncIterator[Storage]:
    s = Storage(":memory:")
    await s.open()
    yield s
    await s.close()


def reader(notice: bool = False) -> Recipient:
    return Recipient(READER, "en", using_default=False, dm_fallback=False, notice_pending=notice)


def msg(mid: int, text: str, sender: int, name: str, after: int | None = None) -> Delivery:
    return Delivery(CHAT, "Group", None, [mid], name, "fa", "en", text, sender_id=sender, append_after=after)


async def settle(t: GatedTransport, *deliveries: asyncio.Task[None]) -> None:
    await asyncio.sleep(0.01)  # every delivery has queued behind the first one's slot
    t.gate.set()
    await asyncio.gather(*deliveries)
    await drain_deliveries(5.0)  # text deliveries are queued per reader and sent in the background


async def test_queued_translations_from_different_senders_leave_as_one_labelled_message(storage: Storage) -> None:
    t, metrics = GatedTransport(), Metrics()
    dl = Deliverer(t, storage, metrics)
    jobs = [asyncio.create_task(dl.deliver(d, [reader()])) for d in
            (msg(1, "hello", 7, "Sara"), msg(2, "how are you", 8, "Reza"), msg(3, "fine &amp; you", 7, "Sara"))]
    await settle(t, *jobs)
    assert len(t.sends) == 1 and not t.edits  # one API call for three translations
    text = t.sends[0]["text"]
    assert text.index("<b>Sara:</b> hello") < text.index("<b>Reza:</b> how are you") < text.index("fine &amp; you")
    assert t.sends[0]["reply_to"] == 3  # replies to the newest original
    for mid in (1, 2, 3):
        [row] = await storage.deliveries_for(CHAT, mid)
        assert row["status"] == "sent" and row["ephemeral_id"] == t.sends[0]["id"]
    assert metrics.counters["delivery.merged"] == 2 and metrics.counters["delivered.ephemeral"] == 3
    assert len(dl.recent.rows(READER, "en")) == 3  # each translation stays individually in /recent


async def test_one_senders_queued_messages_leave_together_without_names(storage: Storage) -> None:
    t = GatedTransport()
    dl = Deliverer(t, storage, Metrics())
    jobs = [asyncio.create_task(dl.deliver(d, [reader()])) for d in
            (msg(1, "one", 7, "Sara"), msg(2, "two", 7, "Sara", after=1))]
    await settle(t, *jobs)
    assert [s["text"] for s in t.sends] == ["one\ntwo"]
    # the sender keeps typing: the next message extends that same bubble
    t.gate.set()
    await dl.deliver(msg(3, "three", 7, "Sara", after=2), [reader()])
    await drain_deliveries(5.0)
    assert len(t.sends) == 1 and t.edits == [(t.sends[0]["id"], "one\ntwo\nthree")]


async def test_no_waiting_means_no_merging(storage: Storage) -> None:
    t = GatedTransport()
    t.gate.set()
    dl = Deliverer(t, storage, Metrics())
    await dl.deliver(msg(1, "hello", 7, "Sara"), [reader()])
    await drain_deliveries(5.0)
    await dl.deliver(msg(2, "hi", 8, "Reza"), [reader()])
    await drain_deliveries(5.0)
    assert [s["text"] for s in t.sends] == ["hello", "hi"]  # unchanged when the budget has room


async def test_slot_that_never_comes_keeps_every_queued_translation_in_recent(storage: Storage) -> None:
    t, metrics = GatedTransport(), Metrics()
    t.fail = DeliveryError("chat send limit")
    dl = Deliverer(t, storage, metrics)
    jobs = [asyncio.create_task(dl.deliver(d, [reader()])) for d in (msg(1, "a", 7, "S"), msg(2, "b", 8, "R"))]
    await settle(t, *jobs)
    assert not t.sends and len(dl.recent.rows(READER, "en")) == 2
    assert metrics.counters["delivery_fail.ephemeral.chat send limit"] == 2


async def test_edit_of_a_message_sharing_a_bubble_arrives_new_instead_of_replacing_the_others(
        storage: Storage) -> None:
    t = GatedTransport()
    dl = Deliverer(t, storage, Metrics())
    jobs = [asyncio.create_task(dl.deliver(d, [reader()])) for d in (msg(1, "a", 7, "S"), msg(2, "b", 8, "R"))]
    await settle(t, *jobs)
    edited = Delivery(CHAT, "Group", None, [2], "R", "fa", "en", "b, corrected", sender_id=8, edited=True)
    await dl.update(edited, [reader()])
    assert not t.edits and len(t.sends) == 2 and "b, corrected" in t.sends[1]["text"]
    # a message alone in its bubble is still edited in place
    await dl.update(Delivery(CHAT, "Group", None, [2], "R", "fa", "en", "b again", sender_id=8, edited=True),
                    [reader()])
    assert t.edits == [(t.sends[1]["id"], "✏️ b again")]


async def test_language_notice_is_added_once_to_a_merged_message(storage: Storage) -> None:
    t = GatedTransport()
    dl = Deliverer(t, storage, Metrics())
    dl.bot_username = "TranslatorBot"
    jobs = [asyncio.create_task(dl.deliver(d, [reader(notice=True)])) for d in
            (msg(1, "a", 7, "S"), msg(2, "b", 8, "R"))]
    await settle(t, *jobs)
    assert len(t.sends) == 1 and t.sends[0]["text"].count("Choose your reading language") == 1


async def test_translation_that_joined_late_gets_its_own_slot_when_the_shared_one_fails(storage: Storage) -> None:
    t, metrics = GatedTransport(), Metrics()
    t.fail = DeliveryError("chat send limit")
    dl = Deliverer(t, storage, metrics)
    first = asyncio.create_task(dl.deliver(msg(1, "waited long", 7, "S"), [reader()]))
    await asyncio.sleep(0.01)
    late = asyncio.create_task(dl.deliver(msg(2, "just arrived", 8, "R"), [reader()]))
    await asyncio.sleep(0.01)
    t.gate.set()  # the shared slot fails...
    await asyncio.sleep(0)
    t.fail = None  # ...and the next one is granted
    await asyncio.gather(first, late)
    await drain_deliveries(5.0)
    assert [s["text"] for s in t.sends] == ["just arrived"]
    assert (await storage.deliveries_for(CHAT, 1))[0]["status"] == "failed"
    assert metrics.counters["delivery.second_slot"] == 1


async def test_deliver_returns_before_the_send_and_an_edit_waits_for_it(storage: Storage) -> None:
    """Outbox: a translation worker is free as soon as the text is queued (live 2026-12-03: four workers held
    for ~18 s each by a 108-reader group filled the queue). An edit arriving meanwhile edits that translation
    once it is sent instead of arriving next to it."""
    t = GatedTransport()
    dl = Deliverer(t, storage, Metrics())
    await asyncio.wait_for(dl.deliver(msg(1, "hello", 7, "Sara"), [reader()]), 0.5)  # gate closed: still queued
    assert not t.sends
    edit = asyncio.create_task(dl.update(
        Delivery(CHAT, "Group", None, [1], "Sara", "fa", "en", "hello there", sender_id=7, edited=True), [reader()]))
    await asyncio.sleep(0.01)
    t.gate.set()
    await edit
    await drain_deliveries(5.0)
    assert [s["text"] for s in t.sends] == ["hello"] and t.edits == [(t.sends[0]["id"], "✏️ hello there")]


async def test_a_reader_who_lost_access_while_waiting_gets_nothing(storage: Storage) -> None:
    import time as _time

    t, metrics = GatedTransport(), Metrics()
    dl = Deliverer(t, storage, metrics)
    asked: list[tuple[int, int, str]] = []

    async def recheck(chat: int, user: int, lang: str) -> bool:
        asked.append((chat, user, lang))
        return False  # revoked / left / paused while the translation waited

    dl.recheck = recheck
    await dl.deliver(msg(1, "secret", 7, "Sara"), [reader()])
    await asyncio.sleep(0.01)
    for box in dl._waiting.values():  # pretend it waited longer than the re-check threshold
        for it in box.items:
            it.queued_at = _time.monotonic() - 5
    t.gate.set()
    await drain_deliveries(5.0)
    assert not t.sends and asked == [(CHAT, READER, "en")]
    assert metrics.counters["delivery.dropped_ineligible"] == 1


async def test_an_edit_that_waited_for_its_original_is_not_sent_to_a_reader_who_lost_access(
        storage: Storage) -> None:
    t, metrics = GatedTransport(), Metrics()
    dl = Deliverer(t, storage, metrics)
    allowed = True

    async def recheck(chat: int, user: int, lang: str) -> bool:
        return allowed

    dl.recheck = recheck
    await dl.deliver(msg(1, "hello", 7, "Sara"), [reader()])  # gate closed: still queued
    edit = asyncio.create_task(dl.update(
        Delivery(CHAT, "Group", None, [1], "Sara", "fa", "en", "hello there", sender_id=7, edited=True), [reader()]))
    await asyncio.sleep(0.01)
    allowed = False  # access revoked while the edit waited for its original
    t.gate.set()
    await edit
    await drain_deliveries(5.0)
    assert [s["text"] for s in t.sends] == ["hello"] and not t.edits
    assert metrics.counters["delivery.dropped_ineligible"] == 1
