"""aiogram routers: group (silent), private (1:1 translator, onboarding & settings), callbacks, inline mode."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any
from weakref import WeakValueDictionary

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChatAdministrators,
    BotCommandScopeChatMember,
    CallbackQuery,
    ChatMemberUpdated,
    CopyTextButton,
    EphemeralMessageParameters,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
    ReplyParameters,
    TelegramObject,
)

from translator_bot import billing, help_center, ui
from translator_bot.app import App
from translator_bot.delivery import message_link
from translator_bot.detect import Verdict
from translator_bot.eligibility import Eligible, Skip, classify
from translator_bot.languages import LANGUAGES, lang_name, resolve_language, suggest_languages
from translator_bot.pipeline import PrivateResult, _media_file, html_escape_truncate, topic_of
from translator_bot.providers.base import TranslationJob
from translator_bot.storage import User
from translator_bot.textutil import ContentKind, html_to_plain, normalize_for_key, profile_text, truncate, utf16_prefix

log = logging.getLogger(__name__)
_INT_RE = re.compile(r"-?\d{1,20}")  # callback/command ids: "--5" or "x" must not reach int()

GROUP = F.chat.type.in_({"group", "supergroup"})
PRIVATE = F.chat.type == "private"

PRIVATE_COMMANDS = [
    BotCommand(command="start", description="Open your translator"),
    BotCommand(command="recent", description="Browse recent group translations"),
    BotCommand(command="language", description="Change your translation language"),
    BotCommand(command="settings", description="Personal preferences"),
    BotCommand(command="groups", description="Groups where you receive translations"),
    BotCommand(command="pause", description="Pause your translations"),
    BotCommand(command="resume", description="Resume your translations"),
    BotCommand(command="help", description="How it works"),
    BotCommand(command="privacy", description="What is processed and stored"),
    BotCommand(command="buy", description="More private translations (Telegram Stars)"),
    BotCommand(command="paysupport", description="Help with a payment"),
    BotCommand(command="terms", description="Terms of purchase"),
]
OWNER_GROUP_COMMANDS = [  # registered per owner per group; hidden from everyone else
    BotCommand(command="approve", description="Reply to a member: approve as recipient", is_ephemeral=True),
    BotCommand(command="revoke", description="Reply to a member: revoke recipient", is_ephemeral=True),
    BotCommand(command="approvefree", description="Reply to a member: free private chat for life", is_ephemeral=True),
    BotCommand(command="revokefree", description="Reply to a member: remove free pass", is_ephemeral=True),
    BotCommand(command="check", description="Verify translator setup", is_ephemeral=True),
    BotCommand(command="glossary", description="term = rendering  |  -term", is_ephemeral=True),
    BotCommand(command="mute", description="Stop my translations here", is_ephemeral=True),
    BotCommand(command="unmute", description="Resume my translations here", is_ephemeral=True),
]
# Every member: hidden (ephemeral) commands - nobody else sees the command or the answer.
MEMBER_GROUP_COMMANDS = [
    BotCommand(command="tr", description="Reply: translate for me · /tr text: write in the group's language",
               is_ephemeral=True),
    BotCommand(command="mute", description="Stop my translations here", is_ephemeral=True),
    BotCommand(command="unmute", description="Resume my translations here", is_ephemeral=True),
]
OWNER_GROUP_COMMANDS.insert(0, MEMBER_GROUP_COMMANDS[0])
# The group's owner/admins: approve members for this group (hidden), plus the member commands.
ADMIN_GROUP_COMMANDS = [
    BotCommand(command="approve", description="Reply to a member: translations for them in this group",
               is_ephemeral=True),
    BotCommand(command="revoke", description="Reply to a member: remove their approval here", is_ephemeral=True),
    BotCommand(command="approveall", description="Group owner: translations for everyone", is_ephemeral=True),
    BotCommand(command="revokeall", description="Back to approving members one by one", is_ephemeral=True),
    BotCommand(command="glossary", description="term = rendering (names, in-jokes) | -term", is_ephemeral=True),
    *MEMBER_GROUP_COMMANDS,
]
SETUP_GUIDE = (
    "👋 <b>Thanks for adding me!</b> Two steps, then everyone reads everyone:\n"
    "1. Make me an <b>admin</b> (all rights can stay off) — that's how translations show up only for each reader.\n"
    "2. Reply <code>/approve</code> to a member's message — the group owner can send <code>/approveall</code> for everyone here.\n\n"
    "Then messages, stickers, GIFs and voice notes are translated into each reader's language, visible only to "
    "them. Members can reply <code>/tr</code> to any message, or write <code>/tr text</code> to answer in the "
    "group's languages."
)


def build_routers(app: App) -> list[Router]:
    return [_group_router(app), _private_router(app), _callback_router(app), _inline_router(app)]


async def register_commands(app: App) -> None:
    await app.bot.set_my_commands(PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    with contextlib.suppress(TelegramAPIError):
        await app.bot.delete_my_commands(scope=BotCommandScopeAllGroupChats())
    # existing groups: hidden /approve for their owner/admins (new groups get it when the bot is added)
    for chat in (await app.storage.active_chats())[:200]:
        await register_owner_group_commands(app, chat.chat_id)


async def register_owner_group_commands(app: App, chat_id: int) -> None:
    configured: set[int] = set()
    with contextlib.suppress(TelegramAPIError):
        await app.bot.delete_my_commands(scope=BotCommandScopeChatAdministrators(chat_id=chat_id))
        for member in await app.bot.get_chat_administrators(chat_id):
            if member.user.is_bot:
                continue
            commands = [c for c in ADMIN_GROUP_COMMANDS if c.command != "approveall" or member.status == "creator"]
            if member.user.id in app.s.owner_ids:
                commands = [*commands, *(c for c in OWNER_GROUP_COMMANDS
                                        if c.command not in {a.command for a in commands})]
            await app.bot.set_my_commands(commands, scope=BotCommandScopeChatMember(
                chat_id=chat_id, user_id=member.user.id))
            configured.add(member.user.id)
    for oid in app.s.owner_ids:
        if oid in configured:
            continue
        with contextlib.suppress(TelegramAPIError):
            await app.bot.set_my_commands(OWNER_GROUP_COMMANDS,
                                          scope=BotCommandScopeChatMember(chat_id=chat_id, user_id=oid))


async def _guide_adder(app: App, chat_id: int, user_id: int, *, ready: bool) -> None:
    """Whoever added/promoted the bot gets the setup steps - privately, in the group (DM fallback)."""
    text = ("✅ <b>I'm ready.</b> Reply <code>/approve</code> to a member's message, or "
            "ask the group owner to use <code>/approveall</code> for everyone here." if ready else SETUP_GUIDE)
    try:
        await app.bot.send_message(chat_id=chat_id, text=text,
                                   ephemeral_message_parameters=EphemeralMessageParameters(receiver_user_id=user_id))
        return
    except TelegramAPIError:
        pass  # not an admin yet: ephemeral messages need it
    with contextlib.suppress(TelegramAPIError):
        await app.bot.send_message(user_id, text)  # works if they've opened the bot before


async def ephemeral_reply(bot: Bot, msg: Message, text: str) -> None:
    """Answer a command in a group so that ONLY its sender sees the answer."""
    if msg.from_user is None:
        return
    reply = ReplyParameters(ephemeral_message_id=msg.ephemeral_message_id) if msg.ephemeral_message_id else None
    with contextlib.suppress(TelegramAPIError):
        await bot.send_message(chat_id=msg.chat.id, text=text, reply_parameters=reply,
                               message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
                               ephemeral_message_parameters=EphemeralMessageParameters(
                                   receiver_user_id=msg.from_user.id))


# --- group -----------------------------------------------------------------------------------------


def _group_router(app: App) -> Router:
    r = Router(name="group")
    intake: WeakValueDictionary[tuple[int, int | None], asyncio.Lock] = WeakValueDictionary()

    async def ordered(handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                      event: TelegramObject, data: dict[str, Any]) -> Any:
        # aiogram filters can yield before the pipeline sees a message. Order admission before those
        # filters and SQLite, then release as soon as translation has been queued.
        if isinstance(event, Message) and event.chat.type in ("group", "supergroup"):
            text = event.text or ""
            if not text.startswith("/") or re.match(r"/play(?:@|\s|$)", text, re.IGNORECASE):
                async with intake.setdefault((event.chat.id, topic_of(event)), asyncio.Lock()):
                    return await handler(event, data)
        return await handler(event, data)

    r.message.outer_middleware(ordered)
    r.edited_message.outer_middleware(ordered)

    @r.my_chat_member(GROUP)
    async def bot_membership(ev: ChatMemberUpdated) -> None:
        status = ev.new_chat_member.status
        chat_id = ev.chat.id
        if status in ("left", "kicked"):
            await app.storage.upsert_chat(chat_id, active=False, bot_is_admin=False)
            app.membership.invalidate(chat_id)
            app.context.forget_chat(chat_id)
            if app.pipeline:
                app.pipeline.invalidate_chat(chat_id)
            await app.notify_owners(f"ℹ️ Removed from <b>{html.escape(ev.chat.title or str(chat_id))}</b>.")
            return
        existing = await app.storage.get_chat(chat_id)
        actor = ev.from_user.id if ev.from_user else 0
        if existing is None:
            policy = app.s.enable_new_groups
            enabled = policy == "all" or (policy == "owner_added" and actor in app.s.owner_ids)
            await app.storage.upsert_chat(chat_id, title=ev.chat.title, type=ev.chat.type, enabled=enabled,
                                          active=True)
        await register_owner_group_commands(app, chat_id)
        try:
            report = await app.verify_setup(chat_id)
        except TelegramAPIError:
            log.warning("setup check failed", extra={"chat_id": chat_id})
            return
        chat = await app.storage.get_chat(chat_id)
        if chat and chat.enabled:
            state = "enabled"
        elif existing is None and app.s.enable_new_groups == "owner_added":
            state = "added by a non-owner — DISABLED until you enable it in /chats"
        elif existing is None:
            state = "DISABLED (ENABLE_NEW_GROUPS=none) until you enable it in /chats"
        else:
            state = "DISABLED in /chats"
        who = html.escape(ev.from_user.full_name) if ev.from_user else "someone"
        await app.notify_owners(f"{report.render()}\n\nAdded/updated by {who}. Translation: {state}.")
        if ev.from_user is not None and not ev.from_user.is_bot and chat is not None and chat.enabled:
            await _guide_adder(app, chat_id, ev.from_user.id, ready=status == "administrator")

    @r.chat_member(GROUP)
    async def member_changed(ev: ChatMemberUpdated) -> None:
        st = ev.new_chat_member.status
        is_member = st in ("creator", "administrator", "member") or (
            st == "restricted" and bool(getattr(ev.new_chat_member, "is_member", False)))
        app.membership.set(ev.chat.id, ev.new_chat_member.user.id, is_member)
        if is_member and not ev.new_chat_member.user.is_bot:
            await app.storage.mark_participant(ev.new_chat_member.user.id, ev.chat.id)  # joiners read from day one

    @r.message(GROUP, F.migrate_to_chat_id)
    async def migrated(msg: Message) -> None:
        if msg.migrate_to_chat_id:
            await app.storage.migrate_chat_id(msg.chat.id, msg.migrate_to_chat_id)

    @r.message(GROUP, F.text.startswith("/"))
    async def group_command(msg: Message, bot: Bot) -> None:
        """Hidden owner/recipient commands. Never answered publicly; unauthorized users are ignored."""
        if msg.from_user is None or not msg.text:
            return
        fields = msg.text.split(maxsplit=1)
        head, arg = fields[0], fields[1] if len(fields) > 1 else ""
        cmd, _, target = head[1:].partition("@")
        if cmd.lower() == "play" and arg and app.pipeline:
            await app.pipeline.on_message(msg)
            return
        if target and target.lower() != app.bot_username.lower():
            return
        uid = msg.from_user.id
        is_owner = app.resolver.is_owner(uid)
        group_admin = (cmd in ("approve", "revoke", "revokeall", "glossary") and not is_owner
                       and await app.is_chat_admin(msg.chat.id, uid))
        if cmd in ("approveall", "revokeall"):
            if cmd == "approveall":
                if msg.sender_chat is not None or not await app.is_chat_owner(msg.chat.id, uid):
                    return
            elif not (is_owner or group_admin):
                return
            chat = await app.storage.get_chat(msg.chat.id)
            settings = dict(chat.settings) if chat else {}
            settings["everyone"] = cmd == "approveall"
            await app.storage.upsert_chat(msg.chat.id, settings=settings)
            if app.pipeline:
                app.pipeline.invalidate_chat(msg.chat.id)
            app.reply_targets.clear()
            await ephemeral_reply(bot, msg, "✅ Everyone here now gets translations (people are picked up as they "
                                            "write, join or use /tr)." if cmd == "approveall"
                                  else "Back to approving members one by one (/approve as a reply).")
            return
        if cmd in ("approve", "revoke", "approvefree", "revokefree", "check", "glossary") and not (is_owner or
                                                                                                group_admin):
            return
        if cmd in ("approvefree", "revokefree"):
            r_msg = msg.reply_to_message
            if (r_msg is None or r_msg.from_user is None or r_msg.from_user.is_bot or r_msg.sender_chat is not None
                    or r_msg.forum_topic_created is not None
                    or (msg.is_topic_message and r_msg.message_id == msg.message_thread_id)):
                await ephemeral_reply(bot, msg, f"Reply to a member's message with /{cmd}.")
                return
            member = r_msg.from_user
            await app.storage.upsert_user(member.id, first_name=member.first_name, free_pass=cmd == "approvefree")
            verb = ("🎁 free for life in private chat (not counted, never charged)" if cmd == "approvefree"
                    else "free pass removed")
            await ephemeral_reply(bot, msg, f"{html.escape(member.full_name)} ({member.id}): {verb}.")
            return
        if cmd in ("approve", "revoke"):
            r_msg = msg.reply_to_message
            # In forum topics Telegram fills reply_to_message with the topic's creation message when the owner
            # didn't reply to anything: never approve/revoke the topic creator by accident.
            if (r_msg is None or r_msg.from_user is None or r_msg.from_user.is_bot or r_msg.sender_chat is not None
                    or r_msg.forum_topic_created is not None
                    or (msg.is_topic_message and r_msg.message_id == msg.message_thread_id)):
                await ephemeral_reply(bot, msg, "Reply to a member's message with /approve or /revoke.")
                return
            member = r_msg.from_user
            await app.storage.upsert_user(member.id, first_name=member.first_name)
            if is_owner:  # bot owner: every group
                await app.storage.set_approved(member.id, cmd == "approve", by=uid)
            await app.storage.set_chat_approved(member.id, msg.chat.id, cmd == "approve", by=uid)  # this group
            app.membership.invalidate(msg.chat.id, member.id)
            app.reply_targets.clear()
            if cmd == "approve":
                verb = ("approved ✅ — they now get translations, only they see them" if is_owner
                        else "approved ✅ for this group — they now get translations, only they see them")
            elif await app.resolver.is_approved_in(msg.chat.id, member.id, require_seen=True):
                # Readers are the union of every approval: say what still applies instead of "revoked".
                user = await app.storage.get_user(member.id)
                if app.resolver.is_owner(member.id):
                    why = "they are a bot owner"
                elif user and user.approved:
                    why = "a bot owner approved them for every group; only a bot owner can revoke that"
                else:
                    why = "everyone seen in this group is approved (/approveall); use /revokeall to approve one by one"
                verb = f"removed from this group's approvals, but still receives translations here: {why}"
            else:
                verb = "revoked ❌" if is_owner else "revoked ❌ for this group"
            await ephemeral_reply(bot, msg, f"{html.escape(member.full_name)} ({member.id}) {verb}.")
        elif cmd == "check":
            report = await app.verify_setup(msg.chat.id)
            await ephemeral_reply(bot, msg, report.render())
        elif cmd == "glossary":
            await ephemeral_reply(bot, msg, await _glossary_cmd(app, msg.chat.id, arg))
        elif cmd in ("mute", "unmute"):
            if not await app.resolver.is_approved_in(msg.chat.id, uid):
                return
            await app.storage.set_muted(uid, msg.chat.id, cmd == "mute")
            await ephemeral_reply(bot, msg, "🔕 Translations muted in this group." if cmd == "mute"
                                  else "🔔 Translations resumed in this group.")
        elif cmd == "tr":
            await _tr_command(app, bot, msg, arg)
        elif cmd in ("start", "language", "settings", "help") and await app.resolver.is_approved_in(msg.chat.id, uid):
            await ephemeral_reply(bot, msg, f'Settings live in our private chat: <a href="https://t.me/'
                                            f'{app.bot_username}?start=settings">open</a>.')

    @r.message(GROUP)
    async def group_message(msg: Message) -> None:
        if app.pipeline is not None:
            await app.pipeline.on_message(msg)  # enqueues and returns immediately

    @r.edited_message(GROUP)
    async def group_edit(msg: Message) -> None:
        if app.pipeline is not None:
            await app.pipeline.on_edit(msg)

    return r


async def _reply_targets(app: App, uid: int, chat_id: int | None = None) -> list[str]:
    """Languages to write *into* so the other people understand: the reader languages of the group (or of all
    the user's groups, for inline mode, which doesn't say which chat it is), most common first. The sender's own
    language is not excluded (live: "/tr kya horha hai" from an English reader skipped the English reader); the
    languages the text is already in are skipped by the caller. An explicit inline target comes first."""
    key = (uid, chat_id)
    hit = app.reply_targets.get(key)
    if hit is not None and time.monotonic() - hit[0] < 300:
        return hit[1]
    user = await app.storage.get_user(uid)
    own = ((user.effective_lang if user else None) or app.s.default_target_lang).split("-")[0]
    counts: Counter[str] = Counter()
    try:
        chats = [c for c in await app.storage.active_chats() if c.enabled and (chat_id is None or c.chat_id == chat_id)]
        for c in chats[:20]:
            if chat_id is None and not await app.membership.is_member(c.chat_id, uid):
                continue
            for rcp in await app.resolver.resolve(c.chat_id, uid):
                counts[rcp.lang] += 1
    except Exception:
        log.debug("reply targets failed", exc_info=True)
    out: list[str] = []
    if user is not None and user.inline_lang:
        out.append(user.inline_lang)
    out += [lg for lg, _n in counts.most_common()]
    if not out:
        out.append("en" if own != "en" else own)  # nobody else known yet: English is the safest bridge
    seen: list[str] = []
    for lg in out:
        if lg not in seen:
            seen.append(lg)
    result = seen[:3]
    app.reply_targets[key] = (time.monotonic(), result)
    if len(app.reply_targets) > 10_000:
        app.reply_targets.clear()
    return result


async def _translate_text(app: App, text: str, target: str, *, purpose: str = "inline",
                          deadline_s: float | None = None) -> tuple[str | None, str]:
    """Plain text -> (translation or None, reason: "" | "same" | "failed")."""
    assert app.detector is not None and app.orchestrator is not None
    det = await asyncio.to_thread(app.detector.detect, text, target)
    if det.verdict is Verdict.TARGET:
        return None, "same"
    job = TranslationJob(text=text, target=target, source_hint=det.lang if det.verdict is Verdict.OTHER else None,
                         romanized=det.romanized, mixed=det.mixed, unsure=det.verdict is Verdict.UNSURE)
    try:
        res = await app.orchestrator.translate(job, det, purpose=purpose,  # type: ignore[arg-type]
                                               deadline_s=deadline_s or app.s.inline_timeout_s)
    except Exception:
        log.warning("translation failed", exc_info=True)
        return None, "failed"
    if res is None:
        return None, "failed"
    if not res.needs_translation or not res.translation:
        return None, "same"
    return res.translation, ""


async def _send_ephemeral(app: App, msg: Message, text: str, *, reply_to: int | None = None,
                          markup: InlineKeyboardMarkup | None = None, plain: bool = False) -> int | None:
    """Only the command's sender sees this (never the group). Returns its ephemeral id (for editing)."""
    if msg.from_user is None:
        return None
    reply = (ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to
             else ReplyParameters(ephemeral_message_id=msg.ephemeral_message_id) if msg.ephemeral_message_id else None)
    try:
        sent = await app.bot.send_message(chat_id=msg.chat.id, text=text, reply_parameters=reply, reply_markup=markup,
                                          parse_mode=None if plain else "HTML",
                                          message_thread_id=msg.message_thread_id if msg.is_topic_message else None,
                                          link_preview_options=LinkPreviewOptions(is_disabled=True),
                                          ephemeral_message_parameters=EphemeralMessageParameters(
                                              receiver_user_id=msg.from_user.id))
    except TelegramAPIError:
        return None
    return sent.ephemeral_message_id or None


async def _show(app: App, msg: Message, placeholder: int | None, text: str, *, reply_to: int | None = None,
                markup: InlineKeyboardMarkup | None = None, plain: bool = False) -> None:
    """Replace the "⏳ Translating…" placeholder with the result (fresh ephemeral if editing isn't possible)."""
    if msg.from_user is None or not await _readable(app, msg.chat.id, msg.from_user.id,
                                                    msg.message_thread_id if msg.is_topic_message else None):
        return
    if placeholder:
        try:
            await app.bot.edit_ephemeral_message_text(
                chat_id=msg.chat.id, receiver_user_id=msg.from_user.id, ephemeral_message_id=placeholder, text=text,
                parse_mode=None if plain else "HTML", reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=True))
            return
        except TelegramAPIError:
            pass
    await _send_ephemeral(app, msg, text, reply_to=reply_to, markup=markup, plain=plain)


async def _tr_command(app: App, bot: Bot, msg: Message, arg: str) -> None:
    """Hidden /tr in a group (only the sender sees the command and the answer):
    * as a reply: translate that message (text, caption, sticker, GIF, voice...) into my language, for me only -
      also when my translations are paused or muted here;
    * with text: translate what I want to say into the group's language, with Copy and Send buttons, so I
      never leave the chat."""
    if msg.from_user is None or app.pipeline is None:
        return
    uid = msg.from_user.id
    if not await app.resolver.is_approved_in(msg.chat.id, uid):
        await _send_ephemeral(app, msg, "🔒 Ask a group admin to approve you: they reply /approve to one of your "
                                        "messages (only they see it).")
        return
    await app.storage.mark_participant(uid, msg.chat.id)
    # same gates as every group message: chat enabled + active, bot is admin, topic enabled, chat toggles
    chat = await app.pipeline.chat(msg)
    thread = msg.message_thread_id if msg.is_topic_message else None
    if not (chat.enabled and chat.active and chat.bot_is_admin) or not await app.storage.topic_enabled(
            msg.chat.id, thread):
        await _send_ephemeral(app, msg, "⏸ Translation is switched off here.")
        return
    if not app.tr_limiter.try_acquire(uid):  # generous: approved members shouldn't feel it
        await _send_ephemeral(app, msg, "⏳ That's a lot at once — give me a few seconds.")
        return
    reply = msg.reply_to_message
    if not arg.strip() and (reply is None or (msg.is_topic_message and reply.message_id == msg.message_thread_id)):
        await _send_ephemeral(app, msg, "Reply <code>/tr</code> to a message to translate it for you, or write "
                                        "<code>/tr your text</code> to get it in the group's languages.")
        return
    if reply and not arg.strip() and (reply.text or reply.caption):
        user = await app.storage.get_user(uid)
        lang = (user.effective_lang if user else None) or app.s.default_target_lang
        hit = app.deliverer.recent.exact(uid, msg.chat.id, reply.message_id, lang, reply.text or reply.caption or "")
        if hit and hit.topic == (thread or 0):
            await _show(app, msg, None, hit.html, reply_to=reply.message_id)
            return
    # instant feedback (only you see it); the result replaces it in place
    placeholder = await _send_ephemeral(app, msg, "⏳ Translating…",
                                        reply_to=None if arg.strip() or reply is None else reply.message_id)
    lane = app.pipeline.media_lane if (not arg.strip() and reply is not None and _media_file(reply)[0]) \
        else app.pipeline.text_lane
    if not await lane.submit(msg.chat.id, lambda: _tr_work(app, msg, arg, chat.settings, placeholder),
                             key=f"tr:{msg.chat.id}:{msg.message_id}"):
        await _show(app, msg, placeholder, "⏳ I'm busy right now — please try again in a moment.")


async def _tr_work(app: App, msg: Message, arg: str, settings: dict[str, Any], placeholder: int | None) -> None:
    assert msg.from_user is not None and app.pipeline is not None
    uid = msg.from_user.id
    user = await app.storage.get_user(uid)
    mine = (user.effective_lang if user else None) or app.s.default_target_lang
    text = arg.strip()
    if text:
        targets = await _reply_targets(app, uid, msg.chat.id) or ["en"]
        src = truncate(text, app.s.max_text_chars)
        outs = await asyncio.gather(*(_translate_text(app, src, t, deadline_s=8.0) for t in targets))
        lines: list[str] = []
        copies: list[InlineKeyboardButton] = []
        for t, (out, _why) in zip(targets, outs, strict=True):
            if out:
                lines.append(f"{ui.flag(t)} {truncate(out, 1200)}")
                copies.append(InlineKeyboardButton(text=f"📋 {ui.flag(t)}" if len(targets) > 1 else "📋 Copy",
                                                   copy_text=CopyTextButton(text=truncate(out, 256))))
        if not lines:
            names = ", ".join(lang_name(t) for t in targets)
            await _show(app, msg, placeholder, f"✅ Already readable for everyone here ({names})."
                        if all(why == "same" for _o, why in outs)
                        else "⚠️ Couldn't translate right now — try again in a moment.", plain=True)
            return
        rows = [copies]
        if app.s.inline_access == "everyone" or await app.resolver.is_approved(uid):
            # Send opens inline mode, which answers only readers with inline access.
            rows.append([InlineKeyboardButton(text="✍️ Send", switch_inline_query_current_chat=truncate(text, 200))])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        await _show(app, msg, placeholder, "\n".join(lines), markup=kb, plain=True)
        return
    target_msg = msg.reply_to_message
    assert target_msg is not None  # checked before queueing
    el = classify(target_msg, bot_id=app.bot_id, settings=settings, media_enabled=app.s.media_enabled)
    if isinstance(el, Skip):
        await _show(app, msg, placeholder, "🤷 Nothing to translate in that message.", reply_to=target_msg.message_id)
        return
    if len(el.plain) > app.s.max_text_chars:
        el = Eligible(el.kind, html_escape_truncate(el.plain, app.s.max_text_chars),
                      truncate(el.plain, app.s.max_text_chars), el.has_media)
    try:
        res = await app.pipeline.recover_group(target_msg, el, mine, settings)  # the lane bounds the time
    except Exception:
        log.warning("/tr failed", exc_info=True)
        res = PrivateResult(None, None, "failed")
    body = res.text or _PRIVATE_REASONS.get(res.reason, _PRIVATE_REASONS["no_text"]).format(
        lang=html.escape(lang_name(mine)), secs=int(app.s.max_media_seconds))
    await _show(app, msg, placeholder, body, reply_to=target_msg.message_id)


async def _glossary_cmd(app: App, chat_id: int, arg: str) -> str:
    arg = arg.strip()
    if not arg:
        items = await app.storage.glossary(chat_id)
        if not items:
            return "Glossary is empty. Add: <code>/glossary term = rendering</code> (use the same word to keep it " \
                   "untranslated). Remove: <code>/glossary -term</code>."
        return "<b>Glossary</b>\n" + "\n".join(f"• {html.escape(t)} → {html.escape(r)}" for t, r in items)
    if arg.startswith("-"):
        await app.storage.set_glossary(chat_id, arg[1:].strip(), None)
        return "Removed."
    term, sep, rendering = arg.partition("=")
    term, rendering = term.strip(), (rendering.strip() if sep else term.strip())
    if not term or len(term) > 64 or len(rendering) > 64:
        return "Usage: <code>/glossary term = rendering</code> (max 64 chars each)."
    await app.storage.set_glossary(chat_id, term, rendering)
    if app.orchestrator:
        app.orchestrator.cache.clear()
    return f"Saved: {html.escape(term)} → {html.escape(rendering)}"


# --- private ---------------------------------------------------------------------------------------


def _private_router(app: App) -> Router:
    r = Router(name="private")
    r.message.filter(PRIVATE)
    awaiting_lang: dict[int, float] = {}  # user id -> when the language prompt was shown (typed names resolve)

    async def access(msg: Message, *, controls: bool = False) -> tuple[bool, bool]:
        """(may use the private chat, is approved for group translations). Replies when access is denied."""
        if msg.from_user is None:
            return False, False
        await app.storage.upsert_user(msg.from_user.id, first_name=msg.from_user.first_name, started=True)
        approved = await app.resolver.is_approved(msg.from_user.id)
        if controls:
            approved = approved or await app.resolver.has_group_access(msg.from_user.id)
        if approved or app.s.private_access == "everyone":
            return True, approved
        await msg.answer(ui.ACCESS_DENIED.format(uid=msg.from_user.id) +
                         "\nFor private translation, ask a configured bot owner for approval.",
                         reply_markup=ui.help_back_kb())
        return False, False

    async def gate(msg: Message) -> bool:
        """Group-translation features (groups, pause): readers of at least one group."""
        ok, approved = await access(msg, controls=True)
        if not ok or msg.from_user is None:
            return False
        reader = approved or await app.resolver.has_group_access(msg.from_user.id)
        if not reader:
            await msg.answer(ui.ACCESS_DENIED.format(uid=msg.from_user.id), reply_markup=ui.help_back_kb())
        return reader

    def prompt_language(uid: int) -> None:
        awaiting_lang[uid] = time.monotonic()
        if len(awaiting_lang) > 10_000:
            awaiting_lang.pop(next(iter(awaiting_lang)))

    # -- Telegram Stars: payment results arrive as service messages in the private chat --------------
    @r.message(F.successful_payment)
    async def paid(msg: Message) -> None:
        sp = msg.successful_payment
        if sp is None or msg.from_user is None:
            return
        uid = msg.from_user.id
        parsed = billing.parse_payload(sp.invoice_payload)
        charge = html.escape(sp.telegram_payment_charge_id)
        if sp.currency != "XTR" or parsed is None or parsed[1] != uid or parsed[2] != sp.total_amount:
            log.error("unexpected payment", extra={"user_id": uid, "amount": sp.total_amount})
            # recorded with nothing granted, so the owner's /refund can find and refund it
            await app.storage.record_payment(sp.telegram_payment_charge_id, uid, "invalid", sp.total_amount, 0)
            await app.notify_owners(f"⚠️ Unexpected Stars payment from <code>{uid}</code> ({sp.total_amount} ⭐). "
                                    f"Check it, or refund: <code>/refund {charge}</code>")
            await _say(msg, "Payment received — the owner will check it and get back to you.")
            return
        product = parsed[0]
        new = await app.storage.record_payment(sp.telegram_payment_charge_id, uid, product, sp.total_amount,
                                               app.plan.grant(product))
        user = await app.storage.get_user(uid)
        if not new:
            await _say(msg, "✅ This payment is already on your account.\n" + billing.status_line(app.plan, user))
            return
        app.metrics.inc(f"payments.{product}")
        thanks = ("♾ <b>Lifetime unlocked</b> — thank you!" if product == billing.LIFETIME
                  else f"✅ <b>+{billing.fmt(app.plan.grant(product))} translations</b> — thank you!")
        await _say(msg, thanks + "\n" + billing.status_line(app.plan, user))
        who = html.escape(msg.from_user.full_name)
        await app.notify_owners(f"💰 {who} (<code>{uid}</code>) paid {sp.total_amount} ⭐ · {product}\n"
                                f"Refund: <code>/refund {charge}</code>")

    @r.message(F.refunded_payment)
    async def refunded(msg: Message) -> None:
        rp = msg.refunded_payment
        if rp is None:
            return
        await app.storage.mark_refunded(rp.telegram_payment_charge_id)
        user = await app.storage.get_user(msg.from_user.id) if msg.from_user else None
        await _say(msg, "↩️ Your payment was refunded.\n" + billing.status_line(app.plan, user))

    @r.message(Command("buy"))
    async def buy(msg: Message) -> None:
        ok, _approved = await access(msg)
        if not ok:
            return
        assert msg.from_user is not None
        uid = msg.from_user.id
        user = await app.storage.get_user(uid)
        if billing.is_exempt(app.plan, is_owner=app.resolver.is_owner(uid), user=user):
            await msg.answer("🎁 Private translations are free for you — nothing to buy.")
            return
        if user is not None and user.lifetime:
            await msg.answer(billing.status_line(app.plan, user))
            return
        await msg.answer(billing.status_line(app.plan, user) + "\n\n" + billing.offer_text(app.plan),
                         reply_markup=ui.paywall_kb(app.plan))

    @r.message(Command("terms"))
    async def terms(msg: Message) -> None:
        await msg.answer(ui.terms_text(app.plan))

    @r.message(Command("paysupport"))
    async def paysupport(msg: Message, command: CommandObject) -> None:
        """Required by Telegram for bots selling digital goods."""
        if msg.from_user is None:
            return
        text = (command.args or "").strip()
        if not text:
            await msg.answer("🆘 <b>Payment help</b>\nDescribe the problem after the command, e.g.\n"
                             "<code>/paysupport I paid but didn't get the translations</code>\n"
                             "The owner gets your message and your Telegram ID, and can refund you.")
            return
        u = msg.from_user
        contact = f"@{html.escape(u.username)}" if u.username else "no username"
        await app.notify_owners(f"🆘 Payment support from {html.escape(u.full_name)} ({contact}, "
                                f"<code>{u.id}</code>):\n{html.escape(truncate(text, 1000))}")
        await msg.answer("📨 Sent to the owner — they'll get back to you.")

    @r.message(Command("refund"))
    async def refund(msg: Message, command: CommandObject) -> None:
        """Owner: /refund <telegram_payment_charge_id> - refunds the Stars and removes what was bought."""
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            return
        charge = (command.args or "").strip()
        pay = await app.storage.payment(charge) if charge else None
        if pay is None:
            await msg.answer("Usage: <code>/refund &lt;payment id&gt;</code> (the id is in the payment notification).")
            return
        if pay["refunded"]:
            await msg.answer("Already refunded.")
            return
        try:
            await app.bot.refund_star_payment(user_id=int(pay["user_id"]), telegram_payment_charge_id=charge)
        except TelegramAPIError as exc:
            await msg.answer(f"Refund failed: {html.escape(str(exc))[:200]}")
            return
        await app.storage.mark_refunded(charge)
        await msg.answer(f"↩️ Refunded {pay['stars']} ⭐ to <code>{pay['user_id']}</code>; their "
                         f"{html.escape(str(pay['product']))} was removed.")

    @r.message(Command("start"))
    async def start(msg: Message) -> None:
        ok, approved = await access(msg, controls=True)
        if not ok:
            return
        assert msg.from_user is not None
        user = await app.storage.get_user(msg.from_user.id)
        assert user is not None
        if (msg.text or "").split()[1:] == ["settings"]:
            await _send_help(app, msg, user.user_id, path="prefs")
            return
        text, kb = ui.home(user, app.s.default_target_lang, approved=approved,
                           private_ok=app.s.private_access == "everyone" or await app.resolver.is_approved(user.user_id))
        await msg.answer(text, reply_markup=kb)

    @r.message(Command("recent"))
    async def recent(msg: Message) -> None:
        if msg.from_user and (await access(msg, controls=True))[0]:
            await _recent_page(app, msg, msg.from_user.id, "menu:0", edit=False)

    @r.message(Command("language"))
    async def language(msg: Message) -> None:
        ok, _approved = await access(msg, controls=True)
        if not ok:
            return
        assert msg.from_user is not None
        user = await app.storage.get_user(msg.from_user.id)
        prompt_language(msg.from_user.id)
        await msg.answer(ui.LANGUAGE_PROMPT, reply_markup=ui.language_menu(
            (user.effective_lang if user else None) or app.s.default_target_lang))

    @r.message(Command("settings"))
    async def settings(msg: Message) -> None:
        ok, _approved = await access(msg, controls=True)
        if not ok:
            return
        assert msg.from_user is not None
        user = await app.storage.get_user(msg.from_user.id)
        assert user is not None
        await _send_help(app, msg, user.user_id, path="prefs")

    @r.message(Command("groups"))
    async def groups(msg: Message) -> None:
        if not await gate(msg):
            return
        assert msg.from_user is not None
        await _send_groups(app, msg, msg.from_user.id)

    @r.message(Command("pause", "resume"))
    async def pause(msg: Message, command: CommandObject) -> None:
        if not await gate(msg):
            return
        assert msg.from_user is not None
        paused = command.command == "pause"
        await app.storage.upsert_user(msg.from_user.id, paused=paused)
        await msg.answer("⏸ Your automatic group translations are paused. One-off /tr requests still work."
                         if paused else "▶️ Your automatic group translations are active again.",
                         reply_markup=ui.help_back_kb())

    @r.message(Command("help"))
    async def help_(msg: Message) -> None:
        if msg.from_user:
            await _send_help(app, msg, msg.from_user.id)

    @r.message(Command("privacy"))
    async def privacy(msg: Message) -> None:
        await msg.answer(ui.privacy_text(app.s.cache_ttl_days, app.s.message_map_retention_h))  # available to everyone

    @r.message(Command("forgetme"))
    async def forget(msg: Message) -> None:
        if msg.from_user is None:
            return
        app.deliverer.recent.forget(msg.from_user.id)
        await app.storage.delete_user_data(msg.from_user.id)
        await msg.answer("🗑 Deleted your preferences, delivery records and group-specific records (group-admin "
                         "approvals, group mutes, groups you were seen in). Bot-owner approval, free passes, "
                         "purchases and private usage counts are kept.")

    # owner commands
    @r.message(Command("approve", "revoke"))
    async def approve(msg: Message, command: CommandObject) -> None:
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            await msg.answer(ui.ACCESS_DENIED.format(uid=msg.from_user.id if msg.from_user else 0))
            return
        ids = [int(x) for x in (command.args or "").replace(",", " ").split() if _INT_RE.fullmatch(x)]
        if not ids or any(i <= 0 for i in ids):
            await msg.answer(f"Usage: <code>/{command.command} 123456789 [more ids]</code> — numeric Telegram user "
                             "IDs. Or reply to a member's message in the group with the hidden "
                             f"<code>/{command.command}</code> command.")
            return
        for i in ids:
            await app.storage.set_approved(i, command.command == "approve", by=msg.from_user.id)
        await msg.answer(f"{'Approved' if command.command == 'approve' else 'Revoked'}: "
                         + ", ".join(f"<code>{i}</code>" for i in ids))

    @r.message(Command("approvefree", "revokefree"))
    async def approve_free(msg: Message, command: CommandObject) -> None:
        """Owner: free lifetime private-chat use (never counted, never charged). Separate from /approve."""
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            return
        ids = [int(x) for x in (command.args or "").replace(",", " ").split() if _INT_RE.fullmatch(x)]
        if not ids or any(i <= 0 for i in ids):
            users = await app.storage.free_pass_users()
            listing = ", ".join(f"{html.escape(u.first_name or '')} <code>{u.user_id}</code>" for u in users) or "none"
            await msg.answer(f"Usage: <code>/{command.command} 123456789</code> — or reply "
                             f"<code>/{command.command}</code> to someone's message in a group.\n"
                             f"🎁 Free for life: {listing}")
            return
        grant = command.command == "approvefree"
        for i in ids:
            await app.storage.upsert_user(i, free_pass=grant)
        await msg.answer(("🎁 Free for life: " if grant else "Free pass removed: ")
                         + ", ".join(f"<code>{i}</code>" for i in ids))

    @r.message(Command("recipients"))
    async def recipients(msg: Message) -> None:
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            return
        users = await app.storage.approved_users()
        await msg.answer(f"<b>Approved recipients</b> ({len(users)}). Owners always receive translations. "
                         "Tap to revoke.", reply_markup=ui.recipients_kb(users))

    @r.message(Command("chats"))
    async def chats(msg: Message) -> None:
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            return
        await msg.answer("<b>Groups</b> 🟢 active · 🟡 enabled but bot isn't admin · ⚪ disabled",
                         reply_markup=ui.chats_kb(await app.storage.active_chats()))

    @r.message(Command("status"))
    async def status(msg: Message) -> None:
        if msg.from_user is None or not app.resolver.is_owner(msg.from_user.id):
            return
        await msg.answer(_status_text(app))

    @r.message(F.text)
    async def free_text(msg: Message) -> None:
        waiting_for_language = bool(msg.from_user and
                                    time.monotonic() - awaiting_lang.get(msg.from_user.id, -1e9) < 600)
        ok, approved = await access(msg, controls=waiting_for_language)
        if not ok or not msg.text:
            return
        assert msg.from_user is not None
        uid = msg.from_user.id
        user = await app.storage.get_user(uid)
        current = (user.effective_lang if user else None) or app.s.default_target_lang
        text = msg.text.strip()
        if text.startswith("/"):
            await msg.answer("Unknown command — see /help.")
            return
        waiting = time.monotonic() - awaiting_lang.pop(uid, -1e9) < 600
        exact = resolve_language(text) if len(text) <= 40 else None
        if exact is not None and not waiting and text.lower() == exact.code.lower():
            exact = None  # bare codes ("hi", "no", "it") are ordinary words unless the language prompt is open
        if exact is not None:
            await msg.answer(f"Translate into <b>{html.escape(exact.label)}</b>?",
                             reply_markup=ui.suggestions_kb([exact], current))
            return
        if waiting and len(text) <= 40:
            hits = suggest_languages(text)
            if hits:
                await msg.answer("Did you mean:", reply_markup=ui.suggestions_kb(hits, current))
                return
        if waiting_for_language:
            ok, approved = await access(msg)
            if not ok:
                return
        await _private_translate(app, msg, current, approved)

    @r.message()
    async def media(msg: Message) -> None:
        ok, approved = await access(msg)
        if not ok:
            return
        assert msg.from_user is not None
        user = await app.storage.get_user(msg.from_user.id)
        await _private_translate(app, msg, (user.effective_lang if user else None) or app.s.default_target_lang, approved)

    return r


_PRIVATE_REASONS = {
    "same": "✅ Already in <b>{lang}</b>. To translate into another language: /language",
    "no_text": "🤷 I couldn't find any text or speech to translate in that.",
    "too_long": "⏱ That's longer than {secs} s — I translate voice notes and videos up to {secs} s.",
    "failed": "⚠️ Translation is unavailable right now — please try again in a minute.",
    "slow": "⏳ That took too long to read — please send it again in a minute.",
}


_GLOBAL_KEY = 0  # Telegram user ids are positive: key 0 counts all users who aren't approved


def _daily_ok(app: App, uid: int) -> bool:
    """Per-user and total per-day caps on private translations for users who aren't approved (protects the
    groups' free-tier quota). In memory: a restart resets the counters."""
    today = time.strftime("%Y-%m-%d", time.gmtime())

    def count(key: int) -> int:
        day, n = app.private_daily.get(key, (today, 0))
        return n if day == today else 0

    per_user, total = app.s.private_daily_limit, app.s.private_global_daily_limit
    if (per_user and count(uid) >= per_user) or (total and count(_GLOBAL_KEY) >= total):
        return False
    app.private_daily[uid] = (today, count(uid) + 1)
    app.private_daily[_GLOBAL_KEY] = (today, count(_GLOBAL_KEY) + 1)
    if len(app.private_daily) > 50_000:  # bounded: forget other days' counters
        for k in [k for k, (d, _n) in app.private_daily.items() if d != today]:
            del app.private_daily[k]
    return True


async def _say(msg: Message, text: str) -> None:
    with contextlib.suppress(TelegramAPIError):
        await msg.answer(text)


async def _reply_safe(msg: Message, body_html: str) -> bool:
    """Reply in the private chat; never silently lose the answer to length or markup problems.
    Returns True when the reply was delivered."""
    if len(body_html) > 4096:
        body_html = html.escape(truncate(html_to_plain(body_html), 4000), quote=False)
    preview = LinkPreviewOptions(is_disabled=True)
    for attempt in range(2):
        try:
            await msg.reply(body_html, link_preview_options=preview)
            return True
        except TelegramRetryAfter as exc:
            if attempt or exc.retry_after > 10:
                break
            await asyncio.sleep(exc.retry_after)
        except TelegramBadRequest as exc:
            if "parse" not in str(exc).lower() and "tag" not in str(exc).lower():
                break
            with contextlib.suppress(TelegramAPIError):  # broken markup: send it as plain text
                await msg.reply(truncate(html_to_plain(body_html), 4096), parse_mode=None,
                                link_preview_options=preview)
                return True
            break
        except TelegramAPIError:
            break
    log.warning("private reply failed")
    return False


async def _private_translate(app: App, msg: Message, target: str, approved: bool) -> None:
    """1:1 translator: a message sent to the bot privately is translated into the user's language."""
    pipeline = app.pipeline
    if pipeline is None or msg.from_user is None:
        return
    el = classify(msg, bot_id=app.bot_id, settings={}, media_enabled=app.s.media_enabled, private=True)
    if isinstance(el, Skip):
        if el in (Skip.NON_LINGUISTIC, Skip.NO_CONTENT, Skip.UNSUPPORTED, Skip.MEDIA_DISABLED):
            await _say(msg, f"Send me {ui.MEDIA_TYPES} to translate." if app.s.media_enabled
                       else "Send me text or captions to translate.")
        return
    uid = msg.from_user.id
    if not app.private_limiter.try_acquire(uid):
        await _say(msg, "⏳ That's a lot at once — give me a few seconds.")
        return
    is_owner = app.resolver.is_owner(uid)
    lock = _plan_lock(app, uid)
    async with lock:  # read usage + reserve atomically against finishing jobs (count + release)
        user = await app.storage.get_user(uid)
        metered = not billing.is_exempt(app.plan, is_owner=is_owner, user=user)
        left = billing.remaining(app.plan, user) if metered else None
        # translations still in flight are reserved, so a burst can't overshoot the allowance
        paywall = left is not None and left - app.private_pending.get(uid, 0) <= 0
        if metered and not paywall:
            app.private_pending[uid] = app.private_pending.get(uid, 0) + 1  # reservation
    if paywall:
        await _send_paywall(app, msg)
        return
    reserved = metered
    if not approved and not is_owner and not billing.has_paid(user) and not _daily_ok(app, uid):
        if reserved:
            _release(app, uid)
        await _say(msg, "📅 Today's limit of private translations is reached. It resets at 00:00 UTC.")
        return
    if len(el.plain) > app.s.max_text_chars:
        el = Eligible(el.kind, html_escape_truncate(el.plain, app.s.max_text_chars),
                      truncate(el.plain, app.s.max_text_chars), el.has_media)
    lane = pipeline.media_lane if el.has_media else pipeline.text_lane

    async def job() -> None:
        released = False

        def release_once() -> None:  # this job's own reservation, exactly once, however the job ends
            nonlocal released
            if reserved and not released:
                released = True
                _release(app, uid)

        try:
            t0 = time.perf_counter()
            with contextlib.suppress(TelegramAPIError):
                await app.bot.send_chat_action(uid, "typing")
            try:
                res = await asyncio.wait_for(pipeline.translate_private(msg, el, target),
                                             timeout=max(3.0, lane.job_timeout - 2))
            except Exception:
                log.warning("private translation failed", exc_info=True)
                res = PrivateResult(None, None, "failed")
            lang = html.escape(lang_name(target))
            if res.text:
                body = res.text  # only the translation
            else:
                body = _PRIVATE_REASONS.get(res.reason, _PRIVATE_REASONS["no_text"]).format(
                    lang=lang, secs=int(app.s.max_media_seconds))
            delivered = await _reply_safe(msg, body)
            pipeline.metrics.observe(f"private_ms.{el.kind.value}", (time.perf_counter() - t0) * 1000)
            after: int | None = None
            if reserved:
                async with lock:  # count + release together, so a concurrent check never counts this twice
                    if res.text and delivered:  # only delivered translations count
                        await app.storage.add_private_use(uid)
                        after = billing.remaining(app.plan, await app.storage.get_user(uid))
                    release_once()
            if after in (100, 10):
                await _say(msg, f"🎟 {billing.fmt(after)} private translations left · /buy")
        finally:
            release_once()

    if not await lane.submit(uid, job, key=f"p:{uid}:{msg.message_id}"):
        if reserved:
            _release(app, uid)
        await _say(msg, "⏳ I'm busy right now — please try again in a moment.")


def _plan_lock(app: App, uid: int) -> asyncio.Lock:
    lk = app.plan_locks.get(uid)
    if lk is None:
        if len(app.plan_locks) > 10_000:
            # only idle users: a lock still referenced by an in-flight job (reservation outstanding) must stay,
            # or the next message would get a fresh lock that doesn't exclude that job
            idle = [k for k, v in app.plan_locks.items() if not v.locked() and k not in app.private_pending]
            for k in idle[:5000]:
                del app.plan_locks[k]
        lk = app.plan_locks[uid] = asyncio.Lock()
    return lk


def _release(app: App, uid: int) -> None:
    n = app.private_pending.get(uid, 0) - 1
    if n > 0:
        app.private_pending[uid] = n
    else:
        app.private_pending.pop(uid, None)


async def _send_paywall(app: App, msg: Message) -> None:
    with contextlib.suppress(TelegramAPIError):
        await msg.answer(billing.paywall_text(app.plan), reply_markup=ui.paywall_kb(app.plan))


async def _send_invoice(app: App, uid: int, product: str) -> str | None:
    """Telegram Stars invoice (currency XTR, no provider token). Returns an error text, or None when sent."""
    price = app.plan.price(product)
    if price is None or not app.plan.enabled:
        return "This purchase isn't available."
    user = await app.storage.get_user(uid)
    if billing.is_exempt(app.plan, is_owner=app.resolver.is_owner(uid), user=user) or (user and user.lifetime):
        return "Your private translations are already unlimited."
    title, description = billing.product_title(app.plan, product)
    try:
        await app.bot.send_invoice(chat_id=uid, title=title, description=description,
                                   payload=billing.payload(product, uid, price), currency="XTR",
                                   prices=[LabeledPrice(label=title, amount=price)])
    except TelegramAPIError:
        log.warning("send_invoice failed", exc_info=True)
        return "Couldn't create the invoice — please try again."
    return None


async def _readable(app: App, chat_id: int, uid: int, topic: int | None, *, require_seen: bool = False) -> bool:
    chat = await app.storage.get_chat(chat_id)
    if not (chat and chat.active and chat.enabled and chat.bot_is_admin
            and await app.storage.topic_enabled(chat_id, topic)
            and await app.resolver.is_approved_in(chat_id, uid, require_seen=require_seen)):
        return False
    try:
        return await app._is_member(chat_id, uid)
    except TelegramAPIError:
        return False


async def _recent_page(app: App, msg: Message, uid: int, request: str, *, edit: bool, path: str = "") -> None:
    user = await app.storage.get_user(uid)
    entries = app.deliverer.recent.rows(uid, (user.effective_lang if user else None) or app.s.default_target_lang)
    rows: list[list[InlineKeyboardButton]] = []

    def button(label: str, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(text=label, callback_data="recent:" + action)

    text = "<b>Recent translations</b>\nFrom the past 15 minutes, including translations held back by send limits."
    parts = request.split(":")
    if len(parts) == 2 and parts[0] == "menu" and _INT_RE.fullmatch(parts[1]):
        scopes = list(dict.fromkeys((e.chat, e.topic) for e in entries))
        offset = max(0, min(int(parts[1]), len(scopes) - 1))
        for chat, topic in scopes[offset:offset + 6]:
            if await _readable(app, chat, uid, topic or None, require_seen=True):
                title = next(e.title for e in entries if (e.chat, e.topic) == (chat, topic))
                rows.append([button(title[:40] + (f" · Topic {topic}" if topic else ""), f"p:{chat}:{topic}:0")])
        if not rows:
            text += "\nNo translations available here. Reply /tr to a group message to translate it again."
        nav = []
        if offset:
            nav.append(button("Previous groups", f"menu:{max(0, offset - 6)}"))
        if offset + 6 < len(scopes):
            nav.append(button("More groups", f"menu:{offset + 6}"))
        if nav:
            rows.append(nav)
    elif len(parts) == 4 and parts[0] == "p" and all(_INT_RE.fullmatch(n) for n in parts[1:]):
        chat, topic, anchor = map(int, parts[1:])
        group = sorted((e for e in entries if (e.chat, e.topic) == (chat, topic)), key=lambda e: -e.mid)
        if group and await _readable(app, chat, uid, topic or None, require_seen=True):
            page = [e for e in group if not anchor or e.mid <= anchor][:5]
            text = f"<b>{html.escape(group[0].title[:64])}</b>"
            for e in reversed(page):
                link = message_link(chat, e.mid, topic or None)
                line = html.escape(utf16_prefix(truncate(html_to_plain(e.html), 500), 650))
                text += "\n\n" + line + (f'  <a href="{link}">↗</a>' if link else "")
            if page:
                older = [e for e in group if e.mid < page[-1].mid]
                newer = [e for e in group if e.mid > page[0].mid]
                nav = []
                if older:
                    nav.append(button("‹ Older", f"p:{chat}:{topic}:{older[0].mid}"))
                if newer:
                    nav.append(button("Newer ›", f"p:{chat}:{topic}:{newer[max(0, len(newer)-5)].mid}"))
                if nav:
                    rows.append(nav)
            else:
                text += "\nThis page expired."
        else:
            text += "\nThis conversation is unavailable."
        rows.append([button("‹ Groups", "menu:0")])
    rows.append([InlineKeyboardButton(text="‹ Home", callback_data="home:open")])
    method = msg.edit_text if edit else msg.answer
    try:
        await method(text, reply_markup=help_center.controls(InlineKeyboardMarkup(inline_keyboard=rows), path),
                     link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _send_help(app: App, msg: Message, uid: int, *, path: str = "home", edit: bool = False) -> None:
    approved = await app.resolver.is_approved(uid)
    user = await app.storage.get_user(uid) or User(uid)
    reader = help_center.Reader(user, approved or await app.resolver.has_group_access(uid),
                                approved or app.s.private_access == "everyone", app.resolver.is_owner(uid),
                                approved or app.s.inline_access == "everyone", app.bot_username, app.busy)
    text, kb = help_center.render(path, reader, app.s, app.plan)
    if edit:
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


async def _can_manage_mute(app: App, chat_id: int, uid: int) -> bool:
    return (await app.resolver.is_approved_in(chat_id, uid, require_seen=True)
            and await app.membership.is_member(chat_id, uid))


async def _send_groups(app: App, msg: Message, user_id: int, edit: bool = False, path: str = "", page: int = 0) -> None:
    rows = []
    muted = set()
    for chat in await app.storage.active_chats():
        if not chat.enabled or not chat.bot_is_admin:
            continue
        if await _can_manage_mute(app, chat.chat_id, user_id):
            if user_id in await app.storage.muted_users(chat.chat_id):
                muted.add(chat.chat_id)
            rows.append((chat, chat.chat_id in muted))
    text = ("<b>Your groups</b> — tap to mute/unmute translations for one group." if rows else
            "No eligible groups right now. Check membership, approval and group setup.")
    if edit:
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text(text, reply_markup=help_center.controls(ui.groups_kb(rows, page), path))
    else:
        await msg.answer(text, reply_markup=help_center.controls(ui.groups_kb(rows, page), path))


def _status_text(app: App) -> str:
    snap = app.metrics.snapshot()
    c = snap["counters"]
    assert isinstance(c, dict)
    keys = ("updates.message", "cache_hit", "cache_miss", "delivered.ephemeral", "delivered.dm_fallback",
            "fallback", "validation_fail", "skip.already_target", "media.vision", "media.no_text",
            "private.translated", "private.nothing", "queue.text.shed", "queue.media.shed")
    lines = ["<b>Status</b>", f"uptime {snap['uptime_s']}s · public output blocked: {app.guard.blocked}"]
    lines += [f"{k}: {c.get(k, 0)}" for k in keys]
    media = {k: v for k, v in c.items() if k.startswith(("media.too_long", "media.no_text.", "media.rejected",
                                                          "media.vision_error", "media.error"))}
    if media:
        lines.append("<b>Media skipped</b>")
        lines += [f"{html.escape(k)}: {v}" for k, v in sorted(media.items())]
    fails = {k: v for k, v in c.items() if k.startswith(("delivery_fail", "provider_error"))}
    if fails:
        lines.append("<b>Failures</b>")
        lines += [f"{html.escape(k)}: {v}" for k, v in sorted(fails.items())]
    lat = snap["latency_ms"]
    assert isinstance(lat, dict)
    for k in ("queue_wait_ms.text", "queue_wait_ms.media", "latency.gemini", "latency.deepl", "delivery_ms", "pipeline_text_ms"):
        if lat.get(k):
            lines.append(f"{k}: {lat[k]}")
    for k in sorted(k for k in lat if k.startswith(("pipeline_media_ms.", "private_ms."))):
        lines.append(f"{html.escape(k)}: {lat[k]}")
    if app.gemini:
        lines.append(f"gemini quota: {json.dumps(app.gemini.quota_snapshot())} · hedged: {app.gemini.hedged}")
    if app.deepl and app.deepl.char_limit:
        lines.append(f"deepl chars: {app.deepl.char_count}/{app.deepl.char_limit}")
    if app.pipeline:
        lines.append(f"queues: text {app.pipeline.text_lane.size} · media {app.pipeline.media_lane.size}")
    sold = {k: v for k, v in c.items() if k.startswith("payments.")}
    if sold:
        lines.append("stars sales since start: " + ", ".join(f"{k[9:]} × {v}" for k, v in sorted(sold.items())))
    return "\n".join(lines)


# --- callbacks (private chat keyboards only) --------------------------------------------------------


async def _answer_callback(cb: CallbackQuery, text: str | None = None, *, show_alert: bool = False) -> None:
    try:
        await cb.answer(text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        if "query is too old" not in exc.message.lower() and "query id is invalid" not in exc.message.lower():
            raise


def _callback_router(app: App) -> Router:
    r = Router(name="callbacks")

    @r.callback_query()
    async def on_cb(cb: CallbackQuery) -> None:
        if cb.message is None or not isinstance(cb.message, Message) or cb.message.chat.type != "private":
            await _answer_callback(cb)
            return
        uid = cb.from_user.id
        data = cb.data or ""
        msg = cb.message
        if msg.chat.id != uid:
            await _answer_callback(cb)
            return
        data, _, origin = data.partition("~")
        if origin and not help_center.valid_path(origin):
            await _answer_callback(cb, "Open /help for the current menu.")
            return
        prefix, _, rest = data.partition(":")
        if prefix == "help":
            await _answer_callback(cb)
            await _send_help(app, msg, uid, path="group/members" if rest == "read" else rest, edit=True)
            return
        personal = prefix in {"lang", "ilang", "me", "also", "home", "recent"}
        controls_ok = personal and await app.resolver.has_group_access(uid)
        private_ok = app.s.private_access == "everyone" or await app.resolver.is_approved(uid)
        if prefix == "own" and not app.resolver.is_owner(uid):
            await _answer_callback(cb, "Owners only.", show_alert=True)
            return
        if (personal and not (controls_ok or private_ok)) or (prefix == "pay" and not private_ok):
            await _answer_callback(cb, "This translator is private.", show_alert=True)
            return
        if not personal and prefix not in {"own", "pay"}:
            await _answer_callback(cb, "Open /help for the current menu.")
            return
        user = await app.storage.get_user(uid) or await app.storage.upsert_user(uid)
        if prefix == "recent":
            await _answer_callback(cb)
            await _recent_page(app, msg, uid, rest, edit=True, path=origin if origin in {"delay", "issues/delay"} else "")
            return
        if prefix == "home":
            home_text, kb = ui.home(user, app.s.default_target_lang, approved=controls_ok, private_ok=private_ok)
            with contextlib.suppress(TelegramAPIError):
                await msg.edit_text(home_text, reply_markup=kb)
            await _answer_callback(cb)
            return
        if prefix in ("lang", "ilang"):
            # unset write-in language is "automatic" (group languages), never shown as a chosen English
            current = (user.effective_lang or app.s.default_target_lang) if prefix == "lang" else user.inline_lang
            action, _, val = rest.partition(":")
            if prefix == "ilang" and action == "auto":
                await app.storage.upsert_user(uid, inline_lang=None)
                app.reply_targets.clear()
                with contextlib.suppress(TelegramAPIError):
                    await msg.edit_text("✅ Write-in translations (/tr, inline) use your groups’ languages.",
                                        reply_markup=help_center.controls(ui.help_back_kb(), origin))
                await _answer_callback(cb, "Saved")
                return
            if action == "set":
                lang = resolve_language(val)
                if lang is None:
                    await _answer_callback(cb, "Unknown language", show_alert=True)
                    return
                if prefix == "lang":
                    await app.storage.upsert_user(uid, lang=lang.code, onboarded=True, default_notice_sent=True)
                    note = f"✅ You'll receive translations in <b>{html.escape(lang.label)}</b>."
                else:
                    await app.storage.upsert_user(uid, inline_lang=lang.code)
                    app.reply_targets.clear()  # /tr and inline targets are cached for 5 minutes
                    note = f"✅ Write-in translations (/tr, inline) go to <b>{html.escape(lang.label)}</b> first."
                with contextlib.suppress(TelegramAPIError):
                    await msg.edit_text(note + ("\nAutomatic group translations remain paused." if user.paused else ""),
                                        reply_markup=help_center.controls(ui.help_back_kb(), origin))
                await _answer_callback(cb, "Saved")
                return
            if action == "page":
                kb = ui.language_page(int(val) if _INT_RE.fullmatch(val or "") else 0, current, prefix)
            else:
                kb = ui.language_menu(current, prefix)
            with contextlib.suppress(TelegramAPIError):
                keyboard = help_center.controls(kb, origin)
                if action == "page":
                    await msg.edit_reply_markup(reply_markup=keyboard)
                else:
                    await msg.edit_text("Choose a language below. Use /language to enter a language name.",
                                        reply_markup=keyboard)
            await _answer_callback(cb)
            return
        if prefix == "me":
            action, _, val = rest.partition(":")
            if action in ("pause", "stop", "resume", "groups", "mygroups", "mute", "unmute", "quiet", "dm") and not controls_ok:
                await _answer_callback(cb, "Group approval required.", show_alert=True)
                return
            if action in ("pause", "stop", "resume"):
                user = await app.storage.upsert_user(
                    uid, paused=not user.paused if action == "pause" else action == "stop")
            elif action == "dm":
                user = await app.storage.upsert_user(uid, dm_fallback=(val == "on" if val else not user.dm_fallback))
            elif action == "orig":
                user = await app.storage.upsert_user(uid, show_original=(val == "on" if val else not user.show_original))
            elif action == "groups":
                page = int(val) if _INT_RE.fullmatch(val) else 0
                await _send_groups(app, msg, uid, edit=True, path=origin, page=page)
                await _answer_callback(cb)
                return
            elif action in ("mute", "quiet", "unmute") and _INT_RE.fullmatch(val):
                chat_id = int(val)
                chat = await app.storage.get_chat(chat_id) if -(2**63) <= chat_id < 0 else None
                if not (chat and chat.active and chat.enabled and chat.bot_is_admin
                        and await _can_manage_mute(app, chat_id, uid)):
                    await _answer_callback(cb, "This group is unavailable.", show_alert=True)
                    return
                muted = uid in await app.storage.muted_users(chat_id)
                await app.storage.set_muted(uid, chat_id, not muted if action == "mute" else action == "quiet")
                await _send_groups(app, msg, uid, edit=True, path=origin)
                await _answer_callback(cb, "Saved")
                return
            elif action == "privacy":
                with contextlib.suppress(TelegramBadRequest):
                    await msg.edit_text(ui.privacy_text(app.s.cache_ttl_days, app.s.message_map_retention_h), reply_markup=ui.help_back_kb())
                await _answer_callback(cb)
                return
            elif action == "mygroups":
                await _send_groups(app, msg, uid, edit=True, path=origin)
                await _answer_callback(cb)
                return
            elif action != "show":
                await _answer_callback(cb, "Open /help for the current menu.")
                return
            await _send_help(app, msg, uid, path=origin or "prefs", edit=True)
            await _answer_callback(cb)
            return
        if prefix == "also":
            action, _, val = rest.partition(":")
            page = 0
            if action in ("tog", "add", "remove"):
                val, _, raw_page = val.partition(":")
                page = int(raw_page) if _INT_RE.fullmatch(raw_page) else 0
            elif action == "page":
                page = int(val) if _INT_RE.fullmatch(val) else 0
            if action in ("tog", "add", "remove") and val in LANGUAGES:
                picked = set(user.also_reads_set)
                if action == "remove" or (action == "tog" and val in picked):
                    picked.discard(val)
                else:
                    picked.add(val)
                user = await app.storage.upsert_user(uid, also_reads=",".join(sorted(picked)))
            with contextlib.suppress(TelegramAPIError):
                if action == "menu":
                    await msg.edit_text(ui.ALSO_PROMPT, reply_markup=help_center.controls(ui.also_reads_kb(user, app.s.default_target_lang), origin))
                elif action == "done":
                    await _send_help(app, msg, uid, path=origin or "prefs", edit=True)
                else:
                    await msg.edit_reply_markup(reply_markup=help_center.controls(ui.also_reads_kb(user, app.s.default_target_lang, page), origin))
            await _answer_callback(cb)
            return
        if prefix == "pay":
            err = await _send_invoice(app, uid, rest)
            await _answer_callback(cb, err or "", show_alert=bool(err))
            return
        if prefix == "own":
            await _owner_cb(app, cb, msg, rest, origin if origin in {"manage", "admin/manage"} else "")
            return
        await _answer_callback(cb)

    @r.pre_checkout_query()
    async def pre_checkout(q: PreCheckoutQuery) -> None:
        """Telegram asks before charging: re-validate product, buyer and price (10 s deadline)."""
        parsed = billing.parse_payload(q.invoice_payload)
        error: str | None = None
        if not app.plan.enabled or parsed is None or q.currency != "XTR":
            error = "This purchase is no longer available."
        else:
            product, buyer, price = parsed
            if buyer != q.from_user.id or q.total_amount != price or app.plan.price(product) != price:
                error = "The price has changed — please tap /buy again."
            elif product == billing.LIFETIME:
                user = await app.storage.get_user(buyer)
                if user is not None and user.lifetime:
                    error = "You already have lifetime access."
        with contextlib.suppress(TelegramAPIError):
            await q.answer(ok=error is None, error_message=error)

    return r


async def _owner_cb(app: App, cb: CallbackQuery, msg: Message, rest: str, origin: str = "") -> None:
    parts = rest.split(":")
    action = parts[0]
    page = int(parts[1]) if len(parts) == 2 and _INT_RE.fullmatch(parts[1]) else 0
    if action == "chats":
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text("<b>Group settings</b> · Choose a group.", reply_markup=help_center.controls(
                ui.chats_kb(await app.storage.active_chats(), page), origin))
    elif (action in ("chat", "tog", "check") and len(parts) >= 2 and _INT_RE.fullmatch(parts[1])
          and -(2**63) <= int(parts[1]) < 0):
        chat_id = int(parts[1])
        chat = await app.storage.get_chat(chat_id)
        if chat is None:
            await _answer_callback(cb, "Unknown group", show_alert=True)
            return
        if action == "tog" and len(parts) == 3:
            key = parts[2]
            if key == "enabled":
                chat = await app.storage.upsert_chat(chat_id, enabled=not chat.enabled)
            elif key in dict(ui.CHAT_TOGGLES):
                settings = dict(chat.settings)
                settings[key] = not bool(settings.get(key))
                chat = await app.storage.upsert_chat(chat_id, settings=settings)
            if app.pipeline:
                app.pipeline.invalidate_chat(chat_id)
        heading = f"<b>{html.escape(chat.title or str(chat_id))}</b> — settings"
        if action == "check":
            try:
                report = await app.verify_setup(chat_id)
                heading = report.render()
            except TelegramAPIError:
                heading = "Could not check this group. Confirm the bot is still a member."
            chat = await app.storage.get_chat(chat_id) or chat
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text(heading,
                                reply_markup=help_center.controls(
                                    ui.chat_settings_kb(chat, app.s.max_media_seconds), origin))
    elif action == "recipients":
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text("<b>Approved recipients</b> · Select a member to revoke approval.",
                                reply_markup=help_center.controls(ui.recipients_kb(await app.storage.approved_users(), page), origin))
    elif (action == "revoke" and len(parts) == 2 and _INT_RE.fullmatch(parts[1])
          and 0 < int(parts[1]) < 2**63):
        await app.storage.set_approved(int(parts[1]), False, by=cb.from_user.id)
        with contextlib.suppress(TelegramAPIError):
            await msg.edit_text("<b>Approved recipients</b> · Select a member to revoke approval.",
                                reply_markup=help_center.controls(ui.recipients_kb(await app.storage.approved_users()), origin))
        await _answer_callback(cb, "Revoked")
        return
    await _answer_callback(cb)


# --- inline ----------------------------------------------------------------------------------------


def _inline_router(app: App) -> Router:
    r = Router(name="inline")
    latest: dict[int, str] = {}

    @r.inline_query()
    async def inline(q: InlineQuery) -> None:
        uid = q.from_user.id
        if app.s.inline_access == "approved" and not await app.resolver.is_approved(uid):
            await q.answer([], cache_time=60, is_personal=True, button=InlineQueryResultsButton(
                text="🔒 Private translator — tap for info", start_parameter="inline"))
            return
        query = normalize_for_key(q.query or "")
        prof = profile_text(query)
        if not query or prof.kind in (ContentKind.EMPTY, ContentKind.EMOJI_ONLY, ContentKind.URL_ONLY,
                                      ContentKind.NUMERIC, ContentKind.MENTION_ONLY):
            await q.answer([], cache_time=5, is_personal=True, button=InlineQueryResultsButton(
                text="Type text to translate it", start_parameter="inline"))
            return
        # debounce: per-keystroke queries — only the newest one reaches a provider
        latest[uid] = q.id
        if len(latest) > 10_000:
            latest.pop(next(iter(latest)))
        await asyncio.sleep(0.35)
        if latest.get(uid) != q.id:
            return
        if not app.inline_limiter.try_acquire(uid):
            await q.answer([], cache_time=5, is_personal=True, button=InlineQueryResultsButton(
                text="Slow down a little — try again in a moment", start_parameter="inline"))
            return
        # write into the languages the user's groups read (explicit inline target first), up to 3, in parallel
        targets = await _reply_targets(app, uid) or ["en"]
        outs = await asyncio.gather(*(_translate_text(app, query, t) for t in targets))
        if latest.get(uid) != q.id:
            return  # superseded while translating
        rid = hashlib.sha256(f"{','.join(targets)}:{query}".encode()).hexdigest()[:24]
        results: list[Any] = []
        for t, (out, _why) in zip(targets, outs, strict=True):
            if out:
                translation = truncate(out, 4096)
                results.append(InlineQueryResultArticle(
                    id=f"t{t}{rid}"[:64], title=f"{ui.flag(t)} {truncate(translation, 110)}",
                    description=f"{lang_name(t)} · tap to send",
                    input_message_content=InputTextMessageContent(message_text=translation, parse_mode=None)))
        if results:
            first = results[0].input_message_content.message_text
            both = truncate(f"{first}\n\n— {query}", 4096)
            results.append(InlineQueryResultArticle(
                id=f"b{rid}", title="Translation + original", description=truncate(both.replace("\n", " "), 120),
                input_message_content=InputTextMessageContent(message_text=both, parse_mode=None)))
        elif all(why == "same" for _o, why in outs):
            results.append(InlineQueryResultArticle(
                id=f"same{rid}", title=f"Already in {lang_name(targets[0])}", description=truncate(query, 120),
                input_message_content=InputTextMessageContent(message_text=query, parse_mode=None)))
        else:
            await q.answer([], cache_time=5, is_personal=True, button=InlineQueryResultsButton(
                text="Translation unavailable right now — try again", start_parameter="inline"))
            return
        with contextlib.suppress(TelegramAPIError):
            await q.answer(results, cache_time=300, is_personal=True)
        app.metrics.inc("inline.answered")
        if latest.get(uid) == q.id:
            del latest[uid]  # bounded: only users with a query in flight are tracked

    return r
