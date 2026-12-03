from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from translator_bot.delivery import DeliveryError, TelegramTransport, drain_deliveries
from translator_bot.resilience import KeyedLimiter


async def test_busy_group_can_deliver_to_55_independent_readers() -> None:
    bot = AsyncMock()
    bot.send_message.return_value.ephemeral_message_id = 1
    transport = TelegramTransport(bot)
    started = time.monotonic()
    await asyncio.gather(*(transport.send_ephemeral(-1001, i % 55 + 1, "test", reply_to=1, thread_id=None)
                           for i in range(301)))
    assert bot.send_message.await_count == 301
    assert time.monotonic() - started >= 300 / 25
    assert all(call.kwargs["ephemeral_message_parameters"].receiver_user_id > 0
               for call in bot.send_message.await_args_list)


async def test_reader_rejection_does_not_spend_another_readers_slot() -> None:
    transport = TelegramTransport(AsyncMock(), chat_per_min=2, reader_per_min=1)
    await transport._limit(-1, 10)
    with pytest.raises(DeliveryError, match="reader send limit"):
        await transport._limit(-1, 10)
    await transport._limit(-1, 11)
    with pytest.raises(DeliveryError, match="chat send limit"):
        await transport._limit(-1, 12)
    await transport._limit(-2, 10)


async def test_send_that_times_out_behind_a_group_budget_is_reported_as_the_group_limit() -> None:
    # Owner digests must name the real bottleneck: a send held by a busy group's budget that then runs out of
    # time waiting for its turn was stopped by the group's limit, not the bot-wide pace.
    transport = TelegramTransport(AsyncMock())
    transport.max_wait_s = 0.5
    transport._per_chat = KeyedLimiter(1, 0.2)
    await transport._limit(-1, 10)
    waiter = asyncio.create_task(transport._limit(-1, 11))
    await asyncio.sleep(0.05)  # the waiter now sleeps on the group budget
    async with transport._turn:  # ...and then cannot get a turn before its time is up
        with pytest.raises(DeliveryError, match="chat send limit"):
            await waiter
    transport._per_chat = KeyedLimiter(100, 60.0)
    transport._next_send = time.monotonic() + 5  # only the bot-wide pace is in the way
    with pytest.raises(DeliveryError, match="global send limit"):
        await transport._limit(-2, 12)


async def test_telegram_backoff_applies_to_other_private_deliveries() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(method=SendMessage(chat_id=123, text="sample"),
                                                      message="flood control", retry_after=35)
    transport = TelegramTransport(bot)
    with pytest.raises(DeliveryError, match="retry_after"):
        await transport.send_ephemeral(-1, 10, "test", reply_to=None, thread_id=None)
    with pytest.raises(DeliveryError, match="telegram cooldown"):
        await transport.edit_ephemeral(-2, 11, 9, "test")
    with pytest.raises(DeliveryError, match="telegram cooldown"):
        await transport.send_private(11, "test")
    assert bot.send_message.await_count == 1
    bot.edit_ephemeral_message_text.assert_not_awaited()


@pytest.mark.parametrize(("reason", "recoverable"), [("global send limit", True), ("retry_after", True),
                                                     ("not_member", False), ("forbidden", False)])
async def test_rate_limited_translation_is_available_only_to_its_reader(reason: str, recoverable: bool) -> None:
    from translator_bot.delivery import Deliverer, Delivery
    from translator_bot.metrics import Metrics
    from translator_bot.recipients import Recipient

    transport = AsyncMock()
    transport.send_ephemeral.side_effect = DeliveryError(reason)
    storage = AsyncMock()
    deliverer = Deliverer(transport, storage, Metrics())
    message = Delivery(-1, "Group", None, [4], "A", "fa", "en", "They have the keys.")
    await deliverer.deliver(message, [Recipient(12, "en", False, False, False)])
    await drain_deliveries(5.0)  # text is sent from the reader's outbox in the background
    assert bool(deliverer.recent.rows(12, "en")) == recoverable
    assert not deliverer.recent.rows(13, "en")
    assert storage.record_delivery.await_args.kwargs["status"] == "failed"
    transport.send_private.assert_not_awaited()


async def test_rate_limited_edit_replaces_private_recovery_copy() -> None:
    from translator_bot.delivery import Deliverer, Delivery
    from translator_bot.metrics import Metrics
    from translator_bot.recipients import Recipient

    transport = AsyncMock()
    transport.edit_ephemeral.side_effect = DeliveryError("chat send limit")
    storage = AsyncMock()
    storage.deliveries_for.return_value = [{"recipient_id": 12, "channel": "ephemeral", "status": "sent", "ephemeral_id": 7}]
    deliverer = Deliverer(transport, storage, Metrics())
    deliverer.recent.put(12, -1, None, 4, "en", "Group", "old", "old")
    await deliverer.update(Delivery(-1, "Group", None, [4], "A", "fa", "en", "Corrected text", edited=True),
                           [Recipient(12, "en", False, False, False)])
    entries = deliverer.recent.rows(12, "en")
    assert len(entries) == 1 and "Corrected text" in entries[0].html
    transport.send_ephemeral.assert_not_awaited()


async def test_reserved_slot_is_spent_by_exactly_one_send() -> None:
    bot = AsyncMock()
    bot.send_message.return_value.ephemeral_message_id = 1
    transport = TelegramTransport(bot, reader_per_min=1)
    await transport.acquire(-1, 10)  # the reader's only slot this minute
    await transport.send_ephemeral(-1, 10, "merged", reply_to=None, thread_id=None)  # uses it, no second wait
    transport.max_wait_s = 0.2
    with pytest.raises(DeliveryError, match="reader send limit"):
        await transport.send_ephemeral(-1, 10, "next", reply_to=None, thread_id=None)
    assert bot.send_message.await_count == 1
