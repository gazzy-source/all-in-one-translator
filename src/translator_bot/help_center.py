"""Private informational pages. Breadcrumbs travel with each button, never between users.

Organised around what a reader came to do: their status and the two most-used actions on the first screen,
then each topic exactly once. Readers only see pages for things they can use (a group-only reader is never
walked through private-chat pages that would just say "not available")."""

from __future__ import annotations

import html
from dataclasses import dataclass
from itertools import pairwise

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from translator_bot import billing, ui
from translator_bot.config import Settings
from translator_bot.languages import lang_name
from translator_bot.storage import User

TITLES = {
    "home": "🌐 Translation Help Center", "group": "📖 How It Works", "write": "✍️ Write & Reply",
    "inline": "✍️ Inline Translation", "private": "📩 Translate in This Chat", "prefs": "⚙️ Language & Settings",
    "issues": "🛠 Something’s Wrong", "missing": "🔕 No Translations", "delay": "⏳ Late or Missing Some",
    "wrong": "🌐 Wrong Language", "dm": "📩 This Chat Isn’t Translating", "media": "🖼 Photos, Voice & Stickers",
    "setup": "➕ Add to Your Group", "privacy": "🔒 Privacy & Data", "commands": "💬 Commands",
    "plans": "⭐ Plans & Payments", "terms": "📄 Purchase Terms", "admin": "👑 Owner Tools",
    "manage": "👥 Manage Groups & Readers", "ops": "📊 Diagnostics & Billing",
}
# Buttons from the previous layout may still sit in chats: open the closest page instead of a dead end.
RENAMED = {"start": "home", "more": "home", "members": "group", "read": "group"}
# Where each page may be opened from. Top-level pages may also be opened alone.
PARENTS = {"write": {"group"}, "inline": {"write"}, "missing": {"issues"}, "delay": {"issues"},
           "wrong": {"issues"}, "dm": {"issues", "private"}, "media": {"private", "issues", "dm"},
           "setup": {"issues"}, "plans": {"issues", "dm"}, "terms": {"plans"}, "manage": {"admin"},
           "ops": {"admin"}}


@dataclass(frozen=True)
class Reader:
    user: User
    group: bool
    private: bool
    owner: bool
    inline: bool
    username: str
    busy: bool = False


def btn(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data)


def normalize(path: str) -> str:
    """Map a path from the previous layout onto the current one ("start/group/members" -> "group",
    "more/plans" -> "plans"). Unknown paths are left for valid_path to reject."""
    out: list[str] = []
    for seg in path.split("/"):
        seg = RENAMED.get(seg, seg)
        if seg == "home" or (out and out[-1] == seg):
            continue
        out.append(seg)
    return "/".join(out) or "home"


def valid_path(path: str) -> bool:
    # Only routes emitted by the guides may be carried into another keyboard.
    parts = normalize(path).split("/")
    return parts[0] in TITLES and all(a in PARENTS.get(b, set()) for a, b in pairwise(parts))


def footer(path: str) -> list[InlineKeyboardButton]:
    parent = path.rpartition("/")[0] or "home"
    return [btn("‹ Back", "help:" + parent), btn("🌐 Help Home", "help:home")]


def controls(kb: InlineKeyboardMarkup, path: str, *, group: bool = True) -> InlineKeyboardMarkup:
    """Keep the origin through language pagination and settings changes."""
    if not path:
        return kb
    rows = []
    for row in kb.inline_keyboard:
        new = []
        for b in row:
            data = b.callback_data or ""
            if data in {"help:home", "home:open", "me:privacy"}:
                continue
            if not group and data.startswith(("me:groups", "me:stop", "me:resume", "me:dm", "me:orig", "also:")):
                continue
            new.append(btn(b.text, data + "~" + path))
        if new:
            rows.append(new)
    rows.append([btn("‹ Back", "help:" + path), btn("🌐 Help Home", "help:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _bullets(*lines: str) -> str:
    return "\n".join("• " + line for line in lines)


def render(path: str, r: Reader, s: Settings, plan: billing.Plan) -> tuple[str, InlineKeyboardMarkup]:
    path = normalize(path)
    if not valid_path(path):
        path = "home"
    page = path.split("/")[-1]
    paid_help = plan.enabled and r.private
    if ((page in {"admin", "manage", "ops"} and not r.owner)
            or (page in {"plans", "terms"} and not paid_help)):
        page = path = "home"
    user = r.user
    can_set = r.private or r.group
    rows: list[list[InlineKeyboardButton]] = []

    def dest(p: str) -> str:
        return p if path == "home" else path + "/" + p

    def links(*pages: str) -> None:
        for p in pages:
            rows.append([btn(TITLES[p], "help:" + dest(p))])

    def pair(*pages: str) -> None:  # short entries side by side keep the menu compact
        rows.append([btn(TITLES[p], "help:" + dest(p)) for p in pages])

    def action(label: str, data: str) -> None:
        rows.append([btn(label, data + "~" + path)])

    lang = html.escape(lang_name(user.effective_lang or s.default_target_lang))
    how_lang = "chosen by you" if user.lang else "automatic"
    ask_admin = ("To get translations in a group, ask one of its admins to reply <code>/approve</code> to a "
                 "message of yours there (only you and they see it).")
    no_private = "Translating in this private chat needs approval from the bot’s owner. Group translations don’t."

    if page == "home":
        status = [f"Your reading language: <b>{lang}</b> ({how_lang})"]
        if r.group:
            status.append("Group translations: " + ("⏸ <b>paused</b>" if user.paused else "▶️ on"))
        body = "\n".join(status)
        if not r.group and not r.private:
            body += "\n\n" + ask_admin
        body += "\n\nWhat do you need?"
        if r.group and user.paused:
            action("▶️ Resume my translations", "me:resume")
        if can_set:
            action("🌐 Change my language", "lang:menu")
        if r.group:
            action("🕘 Recent translations", "recent:menu:0")
        links("group")
        if r.private:
            links("private")
        links("issues")
        if can_set:
            links("prefs")
        links("setup")
        pair("privacy", "commands")
        if paid_help:
            links("plans")
        if r.owner:
            links("admin")
    elif page == "group":
        body = _bullets(
            "When someone writes in another language, a translation appears under their message. "
            "<b>Only you</b> can see it.",
            "Missed one, or want one now? Reply <code>/tr</code> to the message.",
            "Want to answer in their language? Type <code>/tr</code> and your text (see Write &amp; Reply).",
            "Too much? Pause everything, or mute just one group.",
            "Telegram can drop these private messages while you’re offline. Open Recent translations "
            "to catch up on the last 15 minutes.",
        )
        if not r.group:
            body += "\n\n" + ask_admin
        links("write")
        if r.group:
            action("🕘 Recent translations", "recent:menu:0")
            action("👥 My groups · mute one", "me:groups")
            action("▶️ Resume my translations" if user.paused else "⏸ Pause my translations",
                   "me:resume" if user.paused else "me:stop")
    elif page == "write":
        body = _bullets(
            "<b>Read a message:</b> reply <code>/tr</code> to it. Works even while your translations are paused.",
            "<b>Write a reply:</b> in the group, send <code>/tr Thanks for the update</code>. You get a private "
            "preview in the group’s language. Copy puts it on your clipboard (up to 256 characters).",
        )
        body += ("\n\nSend opens the inline picker, so you can post the translation yourself." if r.inline else
                 "\n\nTo post translations straight from the inline picker, ask the bot’s owner for inline access. "
                 "Until then, use Copy.")
        if r.inline:
            links("inline")
    elif page == "inline":
        handle = "@" + html.escape(r.username) if r.username else "the bot’s @username"
        body = (f"In any chat, type {handle}, a space, then your text. Tap a translation to send it there. "
                "Write-in language decides the language; Automatic uses your groups’ languages."
                if r.inline else "Inline translation needs approval from the bot’s owner. Group approval alone "
                "doesn’t include it.")
        if can_set and r.inline:
            action("✍️ Write-in language", "ilang:menu")
    elif page == "private":
        if r.private:
            body = _bullets("Send or forward any message here: I detect its language and translate it into "
                            f"<b>{lang}</b>.",
                            "Text already in your language is skipped.")
            body += ("\n\nYou can also send a screenshot, sticker, GIF, voice note or short video." if s.media_enabled
                     else "\n\nMedia translation is switched off here. Send the text instead.")
            if can_set:
                action("🌐 Change my language", "lang:menu")
            if s.media_enabled:
                links("media")
            links("dm")
        else:
            body = no_private
    elif page in {"prefs", "wrong"}:
        body = f"Your reading language: <b>{lang}</b> ({how_lang})."
        if page == "wrong" or not user.lang:
            body += ("\nAutomatic uses the language you write in, then your Telegram app language. "
                     "Choose one to always get translations in it.")
        if r.group and page == "prefs":
            body += "\n\n" + _bullets(
                "<b>Private-chat backup</b>: a copy here if a translation can’t be shown in the group.",
                "<b>I also read</b>: languages you understand are never translated for you.",
                "<b>Show the original</b>: quote the message above each translation.",
                "<b>Only replies to me and @mentions</b>: for busy groups; everything else stays untranslated "
                "for you.",
            )
        if page == "prefs" and can_set:
            rows.extend(controls(ui.settings_kb(user, s.default_target_lang), path, group=r.group).inline_keyboard[:-1])
        elif can_set:
            action("🌐 Change my language", "lang:menu")
        else:
            body += "\n\n" + ask_admin
    elif page == "issues":
        body = "What are you seeing?"
        links("missing", "delay", "wrong")
        if r.private:
            links("dm")
        if s.media_enabled:
            links("media")
        links("setup")
        if paid_help:
            links("plans")
    elif page == "missing":
        checks = [
            "Your translations aren’t paused, and the group isn’t muted for you (Settings → My groups).",
            "The message isn’t in your language or in one you marked as “I also read”.",
            "It isn’t your own message, emoji only, or a bot’s.",
        ]
        if not r.group:
            checks.insert(0, "You’re approved in that group. " + ask_admin)
        body = "Check these:\n" + _bullets(*checks)
        body += ("\n\nStill nothing? Reply <code>/tr</code> to the message. If <code>/tr</code> doesn’t answer "
                 "either, the group needs its setup checked: the bot must be an admin and the group switched on "
                 "(an admin can send <code>/check</code> there).")
        if s.group_daily_limit:
            body += (f"\n\nVery busy groups have a daily limit of {s.group_daily_limit:,} automatic translations. "
                     "They restart at midnight UTC; <code>/tr</code> keeps working.")
        if r.group:
            action("👥 My groups", "me:groups")
            if user.paused:
                action("▶️ Resume my translations", "me:resume")
    elif page == "delay":
        body = _bullets(
            "In a very fast conversation, translations can take a little longer, and a few may arrive "
            "together in one message.",
            "Telegram sometimes doesn’t show private messages to people who are offline.",
            "Anything held back is kept for 15 minutes in Recent translations.",
            "For an older message, reply <code>/tr</code> to it.",
        )
        if s.group_daily_limit:
            body += (f"\n\nIf a group used its daily {s.group_daily_limit:,} automatic translations, they restart "
                     "at midnight UTC.")
        if r.group:
            action("🕘 Recent translations", "recent:menu:0")
    elif page == "dm":
        if r.private:
            body = _bullets(
                "Try a short sentence in another language. If that works, the original may be unclear: crop "
                "small text or send clearer speech.",
                "“Slow down” or rate-limit notice: wait a minute, then retry.",
                "A service can be briefly unavailable; retry shortly.",
            )
            if paid_help:
                body += "\n• See your remaining allowance in Plans."
                links("plans")
            if s.media_enabled:
                links("media")
        else:
            body = no_private
    elif page == "media":
        body = ("Media translation is switched off here. Send or paste the text instead." if not s.media_enabled else
                _bullets(
                    f"Photos, screenshots and stickers with readable text, up to {s.max_download_bytes / 1048576:g} MB "
                    "(also JPEG, PNG or WebP sent as a file).",
                    f"GIFs and video stickers up to {s.max_video_seconds:g} seconds.",
                    f"Voice notes and videos up to {s.max_media_seconds:g} seconds "
                    f"({s.max_video_bytes / 1048576:g} MB).",
                ) + "\n\nTip: crop to the text, or trim a clip to the part with clear speech.")
    elif page == "setup":
        enabling = {"all": "It switches on automatically.",
                    "owner_added": "It switches on automatically when the bot’s owner adds it."}.get(
            s.enable_new_groups, "The bot’s owner then switches the group on.")
        body = ("1. Add the bot to your group.\n"
                "2. Make it an <b>admin with every permission turned off</b>. Admin status only lets it read "
                f"messages; it never posts in the group. {enabling}\n"
                "3. Members who want translations: an admin replies <code>/approve</code> to one of their "
                "messages. The group’s owner can send <code>/approveall</code> to include everyone who writes there.\n\n"
                "Each reader picks their own language. Send <code>/check</code> in the group to verify the setup.")
    elif page == "privacy":
        body = ui.privacy_text(s.cache_ttl_days, s.message_map_retention_h).partition("\n")[2]
    elif page == "commands":
        here = ["/language: your reading language", "/settings: preferences"]
        if r.group:
            here += ["/recent: catch up on recent translations", "/groups: mute or unmute a group",
                     "/pause · /resume: all your group translations"]
        body = ("<b>Here in this chat</b>\n" + _bullets(*here)
                + "\n\n<b>In a group</b> (only you see these)\n"
                + _bullets("Reply <code>/tr</code>: translate that message for you",
                           "<code>/tr your text</code>: write in the group’s language",
                           "/mute · /unmute: just this group"))
    elif page == "plans":
        exempt = billing.is_exempt(plan, is_owner=r.owner, user=user)
        body = ("Your private translations are free and unlimited." if exempt else billing.status_line(plan, user))
        body += ("\n\nOnly delivered private translations count toward an allowance. Group translations are free "
                 "for approved members. For purchase help or a refund, send /paysupport with the problem.")
        if not exempt and not user.lifetime:
            body += f"\nCounted deliveries: {user.private_used:,}. Purchased credits: {user.private_credit:,}."
            body += "\n\n" + billing.offer_text(plan)
            rows.extend(ui.paywall_kb(plan).inline_keyboard)
        links("terms")
    elif page == "terms":
        body = ui.terms_text(plan).partition("\n")[2]
    elif page == "admin":
        body = "Choose a task. Run account management commands in this private chat."
        links("manage", "ops")
    elif page == "manage":
        body = ("Open /chats here to enable a group, change media settings or verify setup. /recipients lists global "
                "approvals. Use <code>/approve 123456789</code> or <code>/revoke 123456789</code> here.\n\n"
                "In the group, reply /approve or /revoke to a member. A group administrator grants local access. "
                "A configured bot owner grants global access. Use /check there to verify setup or "
                "<code>/glossary Meow = Meow</code> to keep a name consistent.")
        action("Group settings", "own:chats")
        action("Approved recipients", "own:recipients")
    else:  # ops
        body = ("Open /status here for queues, delivery failures and provider usage. "
                "Use <code>/approvefree 123456789</code> or <code>/revokefree 123456789</code> here for a private "
                "free pass. You can also reply to the member in a group.\n\n"
                "To refund Stars, use <code>/refund payment_id</code> here with the ID from the payment notification.")
    if r.busy and page in {"home", "delay", "dm"}:
        body += "\n\n⏳ The translator is busy right now. Replies may take longer. Please retry shortly."
    if page != "home":
        rows.append(footer(path))
    return "<b>" + html.escape(TITLES[page]) + "</b>\n\n" + body, InlineKeyboardMarkup(inline_keyboard=rows)
