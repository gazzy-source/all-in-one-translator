from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from translator_bot.delivery import DeliveryError, TelegramTransport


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
