"""Private delivery of translations: Telegram ephemeral messages (Bot API 10.2+), never public.

Each recipient is delivered independently (separate task, separate error handling). If ephemeral delivery
fails, the only fallback is a private chat message to a recipient who explicitly consented to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import html
import logging
import random
import time
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import EphemeralMessageParameters, LinkPreviewOptions, ReplyParameters

from translator_bot import persian
from translator_bot.metrics import Metrics
from translator_bot.recent import Recent
from translator_bot.recipients import Recipient
from translator_bot.resilience import KeyedLimiter
from translator_bot.status_report import digest_text
from translator_bot.storage import Storage
from translator_bot.textutil import html_to_plain, sanitize_html, truncate, utf16_prefix

log = logging.getLogger(__name__)

MAX_TEXT = 4096


class DeliveryError(Exception):
    def __init__(self, reason: str, *, permanent: bool = False, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.reason, self.permanent, self.retry_after = reason, permanent, retry_after


class Transport(Protocol):
    async def send_ephemeral(self, chat_id: int, user_id: int, text_html: str, *, reply_to: int | None,
                             thread_id: int | None) -> int: ...

    async def edit_ephemeral(self, chat_id: int, user_id: int, ephemeral_id: int, text_html: str) -> None: ...

    async def send_private(self, user_id: int, text_html: str) -> int: ...


class TelegramTransport:
    """Pace private deliveries globally, with separate aggregate and per-reader ephemeral budgets."""

    max_wait_s = 20.0  # a send still waiting for its budget after this fails (the reader can use /recent)

    def __init__(self, bot: Bot, *, global_per_s: int = 25, chat_per_min: int = 360,
                 reader_per_min: int = 60) -> None:
        self.bot = bot
        self._interval = 1.0 / global_per_s
        self._next_send = 0.0
        self._resume_at = 0.0
        self._turn = asyncio.Lock()
        self._per_chat = KeyedLimiter(chat_per_min, 60.0)
        self._per_reader = KeyedLimiter(reader_per_min, 60.0)
        self._granted: dict[tuple[int, int], float] = {}
        # One queue per group: sends waiting for a group's budget are served in arrival order. Before, every
        # waiter slept and retried, so some readers got two turns while others timed out (live 2026-12-03:
        # 108 readers sharing 6 sends/s).
        self._group_turns: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def acquire(self, chat_id: int, user_id: int, *, max_wait: float | None = None) -> None:
        """Wait for a send slot for this reader in this group and hold it for the next send or edit to them.
        The caller decides what to send only once the slot is granted (Deliverer merges what queued meanwhile)."""
        await self._limit(chat_id, user_id, max_wait=max_wait)
        self._granted[(chat_id, user_id)] = time.monotonic()

    def release(self, chat_id: int, user_id: int) -> None:
        """A reserved slot that won't be used (the reader is no longer eligible) must not skip a later wait."""
        self._granted.pop((chat_id, user_id), None)

    async def _limit_or_grant(self, chat_id: int, user_id: int) -> None:
        granted = self._granted.pop((chat_id, user_id), None)
        if granted is None or time.monotonic() - granted > 5.0:  # an unused, stale slot is not reused
            await self._limit(chat_id, user_id)

    async def _limit(self, chat_id: int | None = None, user_id: int | None = None, *,
                     max_wait: float | None = None) -> None:
        limit = self.max_wait_s if max_wait is None else max_wait
        deadline = time.monotonic() + limit
        # What last made this send wait. A send held by a busy group's budget can run out of time while queued
        # for the next turn; that is still the group's limit, not the bot-wide pace.
        # Waiting in a group's queue behind its other readers is that group's limit.
        blocked_by = "global send limit" if chat_id is None else "chat send limit"
        try:
            async with asyncio.timeout(limit), (
                    self._group_turns[chat_id] if chat_id is not None else contextlib.nullcontext()):
                blocked_by = "global send limit"  # our turn in the group: from here only budgets/pace hold us
                while True:
                    async with self._turn:
                        spacing = self._next_send - time.monotonic()
                        if spacing > 0:
                            await asyncio.sleep(spacing)
                        now = time.monotonic()
                        wait, reason = max(0.0, self._resume_at - now), "telegram cooldown"
                        budgets = []
                        if chat_id is not None:
                            budgets = [(self._per_chat.get(chat_id), "chat send limit"),
                                       (self._per_reader.get((chat_id, user_id)), "reader send limit")]
                        for budget, label in budgets:
                            delay = budget.wait_time()
                            if delay > wait:
                                wait, reason = delay, label
                        if wait <= 0:
                            # No await between testing and consuming all budgets.
                            for budget, _ in budgets:
                                budget.try_acquire()
                            self._next_send = now + self._interval
                            return
                    if now + wait >= deadline:
                        raise DeliveryError(reason)
                    blocked_by = reason
                    # A busy reader or group must not hold the global sending turn.
                    await asyncio.sleep(wait + 0.001)
        except TimeoutError:
            raise DeliveryError(blocked_by) from None

    def _failure(self, exc: TelegramAPIError) -> DeliveryError:
        if isinstance(exc, TelegramRetryAfter):
            self._resume_at = max(self._resume_at, time.monotonic() + exc.retry_after)
        return self._map(exc)

    @staticmethod
    def _map(exc: TelegramAPIError) -> DeliveryError:
        msg = str(exc).lower()
        if isinstance(exc, TelegramRetryAfter):
            return DeliveryError("retry_after", retry_after=float(exc.retry_after))
        if isinstance(exc, TelegramForbiddenError):
            return DeliveryError("forbidden", permanent=True)
        if isinstance(exc, TelegramBadRequest):
            if "can't parse entities" in msg or "unsupported start tag" in msg:
                return DeliveryError("parse_error")
            # wording varies by API version: live 2026-11-22 Telegram returned "REPLY_MESSAGE_ID_INVALID"
            if ("message to be replied not found" in msg or "replied message not found" in msg
                    or "reply_message_id_invalid" in msg or "message to reply not found" in msg):
                return DeliveryError("reply_not_found")
            # specific outcomes first: their texts can also mention "ephemeral"
            if "message is not modified" in msg:
                return DeliveryError("not_modified", permanent=True)
            if "user not found" in msg or "participant" in msg or "not a member" in msg:
                return DeliveryError("not_member", permanent=True)
            if "not enough rights" in msg or "administrator" in msg or "ephemeral" in msg:
                return DeliveryError("ephemeral_not_allowed", permanent=True)
            return DeliveryError(f"bad_request:{msg[:60]}", permanent=True)
        return DeliveryError(f"api:{type(exc).__name__}")

    async def send_ephemeral(self, chat_id: int, user_id: int, text_html: str, *, reply_to: int | None,
                             thread_id: int | None) -> int:
        await self._limit_or_grant(chat_id, user_id)
        try:
            msg = await self.bot.send_message(
                chat_id=chat_id, text=text_html, parse_mode="HTML",
                message_thread_id=thread_id,
                ephemeral_message_parameters=EphemeralMessageParameters(receiver_user_id=user_id),
                reply_parameters=ReplyParameters(message_id=reply_to) if reply_to else None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_notification=True,
            )
        except TelegramAPIError as exc:
            raise self._failure(exc) from None
        if not msg.ephemeral_message_id:
            log.warning("ephemeral send returned no ephemeral_message_id")
            return 0  # recorded as "no id": later edits send a fresh message instead of editing
        return int(msg.ephemeral_message_id)

    async def edit_ephemeral(self, chat_id: int, user_id: int, ephemeral_id: int, text_html: str) -> None:
        await self._limit_or_grant(chat_id, user_id)
        try:
            await self.bot.edit_ephemeral_message_text(
                chat_id=chat_id, receiver_user_id=user_id, ephemeral_message_id=ephemeral_id, text=text_html,
                parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True))
        except TelegramAPIError as exc:
            raise self._failure(exc) from None

    async def send_private(self, user_id: int, text_html: str) -> int:
        if user_id <= 0:
            raise DeliveryError("not a private chat", permanent=True)
        await self._limit()
        try:
            msg = await self.bot.send_message(chat_id=user_id, text=text_html, parse_mode="HTML",
                                              link_preview_options=LinkPreviewOptions(is_disabled=True),
                                              disable_notification=True)
        except TelegramAPIError as exc:
            raise self._failure(exc) from None
        return msg.message_id


# --- formatting ----------------------------------------------------------------------------------


@dataclass(slots=True)
class Delivery:
    """One translated item to deliver to one or more recipients sharing a target language."""

    chat_id: int
    chat_title: str | None
    thread_id: int | None
    message_ids: list[int]  # originals (a burst may cover several); reply targets the last one
    sender_name: str
    source_lang: str | None
    target_lang: str
    translation_html: str
    kind: str = "text"  # text | caption | sticker | gif | image | album
    original_plain: str | None = None  # shown when the chat or reader enables show_original
    edited: bool = False
    show_sender: bool = False
    sender_id: int | None = None
    append_after: int | None = None  # exact preceding original in this sender's run
    parent_excerpt: str | None = None
    arrived: float | None = None  # time.monotonic() when the original reached the bot


@dataclass(slots=True)
class _Bubble:
    """The last translation a reader got in a chat/topic: consecutive messages of the same sender are appended
    to it (edited in place) instead of piling up new bubbles."""
    sender_id: int | None
    ephemeral_id: int
    text: str
    ts: float
    last_message_id: int
    target_lang: str
    show_original: bool
    show_sender: bool


BUBBLE_WINDOW_S = 20.0


@dataclass(slots=True, eq=False)
class _Queued:
    d: Delivery
    r: Recipient
    show_original: bool
    done: asyncio.Future[None] | None = None  # set for translations riding on another one's send slot
    queued_at: float = 0.0  # first time it started waiting (kept across a second attempt)
    retried: bool = False


@dataclass(slots=True, eq=False)
class _Waiting:
    """Translations for one reader in one chat/topic that are waiting for the same send slot. When the slot is
    granted they leave together as one message: during a busy minute a reader gets fewer, fuller messages
    instead of some translations timing out behind the send budget."""
    target_lang: str
    items: list[_Queued]


def format_delivery(d: Delivery, *, notice: str | None = None) -> str:
    # Only the translation: no "Spanish → English" / kind labels (the reply quote shows what it belongs to).
    # The sender's name is shown only if the chat enables show_sender; edits get a small marker.
    who = f"<b>{html.escape(d.sender_name or 'Someone')}:</b> " if d.show_sender else ""
    head = who + ("✏️ " if d.edited else "")
    parts = []
    if d.parent_excerpt:
        quote = d.parent_excerpt
        if d.target_lang == "fa":
            quote = persian.reading(quote) or quote
        parts.append("<blockquote>" + html.escape(truncate(quote, 240)) + "</blockquote>")
    if d.original_plain:
        parts.append(f"<blockquote>{html.escape(truncate(d.original_plain, 300))}</blockquote>")
    parts.append(head + sanitize_html(d.translation_html))
    if notice:
        parts.append(f"<i>{notice}</i>")  # built by notice_html(): trusted markup
    text = "\n".join(parts)
    if len(html_to_plain(text).encode("utf-16-le")) // 2 > MAX_TEXT - 100:
        body_index = -2 if notice else -1
        parts[body_index] = head
        reserved = len(html_to_plain("\n".join(parts)).encode("utf-16-le")) // 2
        budget = max(0, MAX_TEXT - 101 - reserved)
        body = utf16_prefix(html_to_plain(d.translation_html), budget)
        parts[body_index] = head + html.escape(body) + "\u2026"
        text = "\n".join(parts)
    return text


def format_private_fallback(d: Delivery, link: str | None) -> str:
    title = html.escape(d.chat_title or "a group")
    body = format_delivery(d)
    tail = f'\n<a href="{html.escape(link, quote=True)}">Open message</a>' if link else ""
    return f"<i>From {title}</i>\n{body}{tail}"


def message_link(chat_id: int, message_id: int, thread_id: int | None) -> str | None:
    s = str(chat_id)
    if not s.startswith("-100"):
        return None  # basic groups have no message links
    internal = s[4:]
    return f"https://t.me/c/{internal}/{thread_id}/{message_id}" if thread_id else f"https://t.me/c/{internal}/{message_id}"


DEFAULT_NOTICE = "Change your reading language in private with /language."


def notice_html(bot_username: str) -> str:
    """One-time note for readers on the default language. A link opens the bot's private settings in one tap;
    a bare /language would be sent to the group as a visible message when tapped."""
    if not bot_username:
        return html.escape(DEFAULT_NOTICE)
    link = html.escape(f"https://t.me/{bot_username}?start=settings", quote=True)
    return f'Not your language? <a href="{link}">Choose your reading language</a> (opens a private chat).'


# --- deliverer -----------------------------------------------------------------------------------


@dataclass
class FailureDigest:
    """Aggregates delivery failures for the owner; flushed periodically by DM (never to the group)."""

    counts: dict[tuple[int, str], int] = field(default_factory=lambda: defaultdict(int))
    titles: dict[int, str] = field(default_factory=dict)

    def add(self, chat_id: int, title: str | None, reason: str) -> None:
        self.counts[(chat_id, reason)] += 1
        if title:
            self.titles[chat_id] = title

    def drain(self, minutes: int = 30) -> str | None:
        if not self.counts:
            return None
        text = digest_text(self.counts, self.titles, minutes)
        self.counts.clear()
        return text


_inflight: set[asyncio.Task[None]] = set()


async def _finish(coros: Iterable[Coroutine[Any, Any, None]]) -> None:
    """Run per-recipient sends concurrently and shield them from the job's timeout/cancellation: a send that
    reached Telegram is always recorded (an unrecorded ephemeral would be duplicated by a later edit)."""
    tasks = [asyncio.ensure_future(c) for c in coros]
    for t in tasks:
        _inflight.add(t)
        t.add_done_callback(_inflight.discard)
    await asyncio.gather(*(asyncio.shield(t) for t in tasks), return_exceptions=True)


async def drain_deliveries(timeout: float, *, cancel_rest: bool = False) -> int:
    """Shutdown: wait for per-reader sends still in flight (outboxes included). With cancel_rest, whatever is
    still waiting afterwards is cancelled and recorded as held back. Returns how many were cancelled."""
    if _inflight:
        await asyncio.wait(set(_inflight), timeout=timeout)
    rest = [t for t in _inflight if not t.done()]
    if cancel_rest and rest:
        for t in rest:
            t.cancel()
        await asyncio.gather(*rest, return_exceptions=True)
    return len(rest) if cancel_rest else 0


class Deliverer:
    def __init__(self, transport: Transport, storage: Storage, metrics: Metrics,
                 member_check: Callable[[int, int], Awaitable[bool]] | None = None) -> None:
        self.transport = transport
        self.storage = storage
        self.recent = Recent()
        self.metrics = metrics
        self.member_check = member_check
        self.digest = FailureDigest()
        self._bubbles: OrderedDict[tuple[int, int | None, int], _Bubble] = OrderedDict()
        self._locks: WeakValueDictionary[tuple[int, int | None, int], asyncio.Lock] = WeakValueDictionary()
        self._waiting: dict[tuple[int, int | None, int], _Waiting] = {}
        self.bot_username = ""  # set at startup; the language notice links to the private chat
        # Outbox: text translations are queued per reader and sent when the group's fair turn comes, so
        # translation workers never wait for Telegram. A reader's queue waits at most max_hold_s for a turn.
        self.max_hold_s = 45.0
        # Re-checks a reader right before a send that waited (revoked, left, paused, muted, changed language).
        self.recheck: Callable[[int, int, str], Awaitable[bool]] | None = None
        self._pending: dict[tuple[int, int, int], asyncio.Future[None]] = {}  # (chat, message, reader) unsent

    def _lock(self, d: Delivery, r: Recipient) -> asyncio.Lock:
        key = (d.chat_id, d.thread_id, r.user_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def deliver(self, d: Delivery, recipients: list[Recipient], *, show_original: bool = False) -> None:
        """Deliver to every recipient concurrently; one recipient's failure never affects another.

        Text goes to each reader's outbox and this returns at once (the send happens on the group's next fair
        turn); media and edits are delivered before returning, as before."""
        if not (self._outbox and d.kind == "text" and not d.edited):
            await _finish(self._deliver_one(d, r, show_original) for r in recipients)
            return
        for r in recipients:
            task = asyncio.ensure_future(self._deliver_one(d, r, show_original))
            _inflight.add(task)
            task.add_done_callback(_inflight.discard)
            for mid in d.message_ids:
                key = (d.chat_id, mid, r.user_id)
                self._pending[key] = task
                task.add_done_callback(functools.partial(self._unpend, key))

    @property
    def _outbox(self) -> bool:
        return hasattr(self.transport, "acquire")

    def _unpend(self, key: tuple[int, int, int], task: asyncio.Future[None]) -> None:
        if self._pending.get(key) is task:
            del self._pending[key]

    async def _sent_or_settled(self, d: Delivery, r: Recipient) -> bool:
        """Wait until any queued translation of these originals for this reader has been sent (or failed), so
        an edit edits it instead of arriving next to it. False when the reader lost access during that wait."""
        waits = [t for mid in d.message_ids if (t := self._pending.get((d.chat_id, mid, r.user_id))) is not None]
        if not waits:
            return True
        await asyncio.wait(waits, timeout=self.max_hold_s + 15)
        if self.recheck is not None and not await self.recheck(d.chat_id, r.user_id, d.target_lang):
            self.metrics.inc("delivery.dropped_ineligible")
            return False
        return True

    async def _append_to_bubble(self, d: Delivery, r: Recipient, view: Delivery, addition: str | None = None,
                                ids: list[int] | None = None) -> bool:
        """Same sender continues: extend the reader's previous translation in place (no new bubble).
        `addition`/`ids` append several queued translations of that sender at once."""
        key = (d.chat_id, d.thread_id, r.user_id)
        b = self._bubbles.get(key)
        if (d.append_after is None or d.sender_id is None or d.kind != "text" or d.edited or b is None
                or b.sender_id != d.sender_id or b.last_message_id != d.append_after
                or min(d.message_ids) <= b.last_message_id or b.target_lang != d.target_lang
                or b.show_original != bool(view.original_plain) or b.show_sender != view.show_sender
                or time.monotonic() - b.ts > BUBBLE_WINDOW_S):
            return False
        text = b.text + "\n" + (addition if addition is not None else format_delivery(view))
        ids = ids or d.message_ids
        if len(html_to_plain(text).encode("utf-16-le")) // 2 > MAX_TEXT - 100:
            return False
        for attempt in range(2):
            try:
                await self.transport.edit_ephemeral(d.chat_id, r.user_id, b.ephemeral_id, text)
                break
            except DeliveryError as err:
                if attempt == 0 and err.retry_after is not None and err.retry_after <= 10:
                    self.metrics.inc("delivery_retry_after")
                    await asyncio.sleep(err.retry_after)
                    continue
                self._bubbles.pop(key, None)
                if err.reason == "ephemeral_not_allowed" or err.reason.startswith("bad_request:"):
                    return False  # expired/unknown: send a fresh bubble instead
                raise
        b.text, b.ts = text, time.monotonic()
        b.last_message_id = max(ids)
        if key in self._bubbles:  # other readers may evict this entry while the network call awaits
            self._bubbles.move_to_end(key)
        for mid in ids:
            await self.storage.record_delivery(d.chat_id, mid, r.user_id, channel="ephemeral", status="sent",
                                               lang=d.target_lang, ephemeral_id=b.ephemeral_id)
        self.metrics.inc("delivered.appended")
        self._observe_reader_wait(d)
        return True

    def _observe_reader_wait(self, d: Delivery) -> None:
        """Message reached the bot -> its translation reached the reader (the delay readers actually see)."""
        if d.arrived is not None:
            self.metrics.observe("reader_wait_ms", (time.monotonic() - d.arrived) * 1000)

    def _remember_bubble(self, d: Delivery, r: Recipient, eph_id: int, text: str) -> None:
        key = (d.chat_id, d.thread_id, r.user_id)
        if d.kind == "text" and not d.edited and eph_id:
            self._bubbles[key] = _Bubble(d.sender_id, eph_id, text, time.monotonic(), max(d.message_ids),
                                         d.target_lang, bool(d.original_plain), d.show_sender)
            self._bubbles.move_to_end(key)
        else:
            self._bubbles.pop(key, None)  # media/edit in between: the next text starts a new bubble
        while self._bubbles and (len(self._bubbles) > 2000
                                or time.monotonic() - next(iter(self._bubbles.values())).ts > BUBBLE_WINDOW_S):
            self._bubbles.popitem(last=False)

    def _remember_delivery(self, d: Delivery, r: Recipient) -> None:
        self.recent.put(r.user_id, d.chat_id, d.thread_id, d.message_ids[-1], d.target_lang,
                        d.chat_title or "Group", format_delivery(replace(d, original_plain=None, show_sender=True)),
                        d.original_plain if d.kind == "text" and len(d.message_ids) == 1 else None)

    def _remember_if_limited(self, d: Delivery, r: Recipient, err: DeliveryError) -> None:
        if err.reason in {"global send limit", "chat send limit", "reader send limit", "telegram cooldown", "retry_after"}:
            self._remember_delivery(d, r)
            self.metrics.inc("recent.rate_limited")

    async def _deliver_one(self, d: Delivery, r: Recipient, show_original: bool, *,
                           queued_at: float | None = None, retried: bool = False) -> None:
        acquire = getattr(self.transport, "acquire", None)
        if acquire is None or d.kind != "text" or d.edited:
            async with self._lock(d, r):
                await self._deliver_one_locked(d, r, show_original)
            return
        key = (d.chat_id, d.thread_id, r.user_id)
        box = self._waiting.get(key)
        if box is not None and box.target_lang == d.target_lang:
            # This reader already has a translation waiting for a send slot here: leave together with it.
            done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            box.items.append(_Queued(d, r, show_original, done, queued_at or time.monotonic(), retried))
            await done
            return
        box = _Waiting(d.target_lang, [_Queued(d, r, show_original, None, queued_at or time.monotonic(), retried)])
        self._waiting[key] = box
        second_chance: list[_Queued] = []
        try:
            async with self._lock(d, r):
                try:
                    await acquire(d.chat_id, r.user_id, max_wait=self.max_hold_s)
                except DeliveryError as err:
                    self._close(key, box)
                    # Translations that joined late have not had their own wait yet: they get one more slot
                    # instead of failing with the first (never worse than each waiting alone, as before).
                    young = time.monotonic() - self.max_hold_s / 2
                    for it in box.items:
                        if it.done is not None and not it.retried and it.queued_at > young:
                            second_chance.append(it)
                        else:
                            await self._failed(it.d, it.r, self._view(it), err)
                    return
                self._close(key, box)  # from here on, newer translations wait for the next slot
                waited = time.monotonic() - min(it.queued_at for it in box.items)
                if (self.recheck is not None and waited > 2.0
                        and not await self.recheck(d.chat_id, r.user_id, box.target_lang)):
                    # Revoked, left, paused, muted or changed language while waiting: never send it.
                    release = getattr(self.transport, "release", None)
                    if release is not None:
                        release(d.chat_id, r.user_id)
                    self.metrics.inc("delivery.dropped_ineligible", len(box.items))
                    return
                if len(box.items) == 1:
                    await self._deliver_one_locked(d, r, show_original)
                else:
                    await self._deliver_merged(box.items)
        finally:
            self._close(key, box)
            if second_chance:
                self.metrics.inc("delivery.second_slot", len(second_chance))
                await asyncio.gather(*(self._deliver_one(it.d, it.r, it.show_original, queued_at=it.queued_at,
                                                         retried=True) for it in second_chance),
                                     return_exceptions=True)
            for it in box.items:
                if it.done is not None and not it.done.done():
                    it.done.set_result(None)

    def _close(self, key: tuple[int, int | None, int], box: _Waiting) -> None:
        if self._waiting.get(key) is box:
            del self._waiting[key]

    @staticmethod
    def _view(it: _Queued) -> Delivery:
        return it.d if (it.show_original or it.r.show_original) else replace(it.d, original_plain=None)

    async def _failed(self, d: Delivery, r: Recipient, view: Delivery, err: DeliveryError) -> None:
        self._bubbles.pop((d.chat_id, d.thread_id, r.user_id), None)
        self.metrics.inc(f"delivery_fail.ephemeral.{err.reason.split(':')[0]}")
        self.digest.add(d.chat_id, d.chat_title, f"ephemeral {err.reason.split(':')[0]}")
        for mid in d.message_ids:
            await self.storage.record_delivery(d.chat_id, mid, r.user_id, channel="ephemeral", status="failed",
                                               lang=d.target_lang, error=err.reason[:80])
        self._remember_if_limited(d, r, err)
        await self._fallback(view, r, err)

    async def _deliver_merged(self, items: list[_Queued]) -> None:
        """Several translations for one reader got one send slot: send them as one message (split only where
        Telegram's length limit requires). Each part names its sender when the senders differ, because one
        message can reply to only one original."""
        r = items[0].r
        notice = notice_html(self.bot_username) if any(it.r.notice_pending for it in items) else None
        views = [self._view(it) for it in items]
        senders = {v.sender_id for v in views}
        one_sender = len(senders) == 1 and None not in senders and len({v.show_sender for v in views}) == 1
        shown = [v if one_sender else replace(v, show_sender=True) for v in views]
        parts = [format_delivery(v) for v in shown]
        plain_parts = [format_delivery(replace(v, translation_html=html.escape(html_to_plain(v.translation_html))))
                       for v in shown]
        tail = f"\n<i>{notice}</i>" if notice else ""
        chunks: list[list[int]] = [[]]
        for i in range(len(parts)):
            candidate = "\n".join(parts[j] for j in [*chunks[-1], i]) + tail
            if chunks[-1] and len(html_to_plain(candidate).encode("utf-16-le")) // 2 > MAX_TEXT - 100:
                chunks.append([])
            chunks[-1].append(i)
        self.metrics.inc("delivery.merged", len(items) - len(chunks))
        for n, chunk in enumerate(chunks):
            group = [items[i] for i in chunk]
            first, last = views[chunk[0]], views[chunk[-1]]
            ids = [mid for i in chunk for mid in views[i].message_ids]
            text = "\n".join(parts[i] for i in chunk)
            t0 = time.perf_counter()
            try:
                if n == 0 and notice is None and one_sender and await self._append_to_bubble(
                        items[chunk[0]].d, r, first, addition=text, ids=ids):
                    for it in group:
                        self._remember_delivery(it.d, it.r)
                    continue
                note = tail if n == 0 else ""
                plain = "\n".join(plain_parts[i] for i in chunk) + note
                text += note
                eph_id = await self._send_with_retries(first.chat_id, r.user_id, text, last.message_ids[-1],
                                                       first.thread_id, functools.partial(str, plain))
            except DeliveryError as err:
                for it in group:
                    await self._failed(it.d, it.r, self._view(it), err)
                continue
            self.metrics.observe("delivery_ms", (time.perf_counter() - t0) * 1000)
            if one_sender:
                self._remember_bubble(replace(last, message_ids=[max(ids)]), r, eph_id, text)
            else:
                self._bubbles.pop((first.chat_id, first.thread_id, r.user_id), None)
            for it in group:
                self._remember_delivery(it.d, it.r)
                self.metrics.inc("delivered.ephemeral")
                self._observe_reader_wait(it.d)
                for mid in it.d.message_ids:
                    await self.storage.record_delivery(it.d.chat_id, mid, r.user_id, channel="ephemeral",
                                                       status="sent", lang=it.d.target_lang, ephemeral_id=eph_id)
            if n == 0 and notice:
                await self.storage.upsert_user(r.user_id, default_notice_sent=True)

    async def _deliver_one_locked(self, d: Delivery, r: Recipient, show_original: bool) -> None:
        anchor = d.message_ids[-1]
        notice = notice_html(self.bot_username) if r.notice_pending else None
        view = d if (show_original or r.show_original) else replace(d, original_plain=None)
        text = format_delivery(view, notice=notice)
        t0 = time.perf_counter()
        try:
            if notice is None and await self._append_to_bubble(d, r, view):
                self._remember_delivery(d, r)
                return
            eph_id = await self._send_with_retries(
                d.chat_id, r.user_id, text, anchor, d.thread_id,
                lambda: format_delivery(replace(view, translation_html=html.escape(html_to_plain(
                    view.translation_html))), notice=notice))
        except DeliveryError as err:
            await self._failed(d, r, view, err)
            return
        self._remember_delivery(d, r)
        self.metrics.inc("delivered.ephemeral")
        self.metrics.observe("delivery_ms", (time.perf_counter() - t0) * 1000)
        self._observe_reader_wait(d)
        self._remember_bubble(view, r, eph_id, text)
        for mid in d.message_ids:
            await self.storage.record_delivery(d.chat_id, mid, r.user_id, channel="ephemeral", status="sent",
                                               lang=d.target_lang, ephemeral_id=eph_id)
        if notice:
            await self.storage.upsert_user(r.user_id, default_notice_sent=True)

    async def _send_with_retries(self, chat_id: int, user_id: int, text: str, anchor: int | None,
                                 thread_id: int | None, plain_text: Callable[[], str]) -> int:
        reply_to = anchor
        for attempt in range(3):
            try:
                return await self.transport.send_ephemeral(chat_id, user_id, text, reply_to=reply_to,
                                                           thread_id=thread_id)
            except DeliveryError as err:
                if err.reason == "reply_not_found" and reply_to is not None:
                    reply_to = None  # original deleted meanwhile; deliver without the reply link
                    continue
                if err.reason == "parse_error":
                    text = plain_text()
                    continue
                if err.retry_after is not None and err.retry_after <= 10 and attempt < 2:
                    self.metrics.inc("delivery_retry_after")
                    await asyncio.sleep(err.retry_after)
                    continue
                if err.reason.startswith("api:") and attempt == 0:
                    # network blip / Telegram 5xx: one jittered retry. Rarely the first request did arrive and
                    # the reader sees the translation twice - better than losing it (observed: laptop outages). Jitter only.
                    self.metrics.inc("delivery_retry_transient")
                    await asyncio.sleep(1.0 + random.random())  # nosec B311
                    continue
                raise
        raise DeliveryError("retries exhausted")

    async def _fallback(self, d: Delivery, r: Recipient, err: DeliveryError) -> None:
        if not r.dm_fallback:
            return  # no consent -> record only. NEVER downgrade to public delivery.
        if err.reason in ("not_member", "forbidden"):
            return  # removed from the group (or blocked us): their access ends here
        if self.member_check is not None:
            try:
                still_member = await self.member_check(d.chat_id, r.user_id)  # uncached, right before DM
            except Exception:
                still_member = False
            if not still_member:
                self.metrics.inc("delivery_fail.dm.not_member")
                return
        try:
            mid = await self.transport.send_private(r.user_id, format_private_fallback(
                d, message_link(d.chat_id, d.message_ids[-1], d.thread_id)))
        except DeliveryError as err2:
            self.metrics.inc(f"delivery_fail.dm.{err2.reason.split(':')[0]}")
            if err2.reason == "forbidden":  # user blocked the bot: stop trying DM until they /start again
                await self.storage.upsert_user(r.user_id, started=False)
            return
        self._remember_delivery(d, r)
        self.metrics.inc("delivered.dm_fallback")
        for m in d.message_ids:
            await self.storage.record_delivery(d.chat_id, m, r.user_id, channel="dm", status="sent",
                                               lang=d.target_lang, dm_message_id=mid, error=err.reason[:80])

    async def update(self, d: Delivery, recipients: list[Recipient], *, show_original: bool = False) -> None:
        """Message edited: edit existing ephemeral translations in place; send new ones where none exist."""
        still = await asyncio.gather(*(self._sent_or_settled(d, r) for r in recipients))
        recipients = [r for r, ok in zip(recipients, still, strict=True) if ok]
        existing = {row["recipient_id"]: row for mid in d.message_ids
                    for row in await self.storage.deliveries_for(d.chat_id, mid)}
        tasks = []
        for r in recipients:
            row = existing.get(r.user_id)
            if row and row["channel"] == "ephemeral" and row["status"] == "sent" and row["ephemeral_id"] and (
                    set(await self.storage.ephemeral_originals(d.chat_id, r.user_id, int(row["ephemeral_id"])))
                    <= set(d.message_ids)):
                tasks.append(self._edit_one(d, r, int(row["ephemeral_id"]), show_original))
            else:
                # No translation yet, or it shares one message with other originals (appended or combined):
                # editing it would replace the others, so the edit arrives as a new ✏️ message instead.
                tasks.append(self._deliver_one(d, r, show_original))
        await _finish(tasks)

    async def _edit_one(self, d: Delivery, r: Recipient, eph_id: int, show_original: bool) -> None:
        async with self._lock(d, r):
            self._bubbles.pop((d.chat_id, d.thread_id, r.user_id), None)
            await self._edit_one_locked(d, r, eph_id, show_original)

    async def _edit_one_locked(self, d: Delivery, r: Recipient, eph_id: int, show_original: bool) -> None:
        view = d if (show_original or r.show_original) else replace(d, original_plain=None)
        text = format_delivery(view)
        for attempt in range(3):
            try:
                await self.transport.edit_ephemeral(d.chat_id, r.user_id, eph_id, text)
                self._remember_delivery(d, r)
                self.metrics.inc("delivery_edit.ok")
                return
            except DeliveryError as err:
                if err.reason == "not_modified":
                    return
                if err.reason == "parse_error" and attempt == 0:  # same plain-text fallback as sends
                    text = format_delivery(replace(view, translation_html=html.escape(html_to_plain(
                        view.translation_html))))
                    continue
                if err.retry_after is not None and err.retry_after <= 10 and attempt < 2:
                    await asyncio.sleep(err.retry_after)
                    continue
                self._remember_if_limited(d, r, err)
                self.metrics.inc(f"delivery_edit.fail.{err.reason.split(':')[0]}")
                if err.permanent and err.reason not in ("not_member", "forbidden", "parse_error"):
                    # the ephemeral is gone (expired / not found): deliver a fresh one marked edited
                    await self._deliver_one_locked(d, r, show_original)
                # transient failures (rate limits, network) keep the old translation rather than duplicating it
                return

