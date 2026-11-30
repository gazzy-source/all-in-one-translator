"""Private informational pages. Breadcrumbs travel with each button, never between users."""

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
    "home": "🌐 Translation Help Center", "start": "🚀 Getting Started",
    "private": "📩 Private Translation", "group": "🌍 Group Translation",
    "members": "👥 For Group Members", "setup": "👥 Group Setup", "write": "✍️ Write & Reply",
    "inline": "✍️ Inline Translation", "prefs": "⚙️ Language & Settings",
    "issues": "🛠 Troubleshooting", "more": "📚 More Help", "missing": "🔕 Not Receiving Translations",
    "wrong": "🌐 Wrong Language", "dm": "📩 Private Translation Issues", "media": "🖼 Supported Media",
    "delay": "⏳ Missing or Delayed Results", "privacy": "🔒 Privacy & Data", "plans": "⭐ Plans & Payments",
    "terms": "📄 Purchase Terms", "commands": "💬 Commands & Examples", "admin": "👑 Owner Administration",
    "manage": "👥 Manage Groups & Readers", "ops": "📊 Diagnostics & Billing",
}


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


def valid_path(path: str) -> bool:
    # Only routes emitted by the guides may be carried into another keyboard.
    parents = {"private": {"start"}, "group": {"start"}, "members": {"group"}, "setup": {"group", "issues"},
               "inline": {"write"}, "dm": {"issues", "private"}, "media": {"private", "dm", "issues"},
               "missing": {"members", "issues"}, "wrong": {"issues"}, "delay": {"issues"},
               "privacy": {"more"}, "commands": {"more"}, "plans": {"issues", "more", "dm"},
               "terms": {"plans"}, "manage": {"admin"}, "ops": {"admin"}}
    parts = path.split("/")
    return parts[0] in TITLES and all(a in parents.get(b, set()) for a, b in pairwise(parts))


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


def render(path: str, r: Reader, s: Settings, plan: billing.Plan) -> tuple[str, InlineKeyboardMarkup]:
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

    def links(*pages: str) -> None:
        for p in pages:
            dest = p if path == "home" else path + "/" + p
            rows.append([btn(TITLES[p], "help:" + dest)])

    def action(label: str, data: str) -> None:
        rows.append([btn(label, data + "~" + path)])

    def language() -> None:
        if can_set:
            action("🌐 Change Language", "lang:menu")

    approved = "Ask a group administrator to reply /approve to one of your messages in that group."
    access = "Private translation here requires approval from a configured bot owner."
    if page == "home":
        body = ("Translate messages privately, follow conversations in other languages, and manage your preferences."
                "\n\nWhat would you like help with?")
        if r.group and user.paused:
            body += "\n\nYour automatic group translations are paused."
            action("▶ Resume my translations", "me:resume")
        links("start", "private", "group", "write", "prefs", "issues", "more")
        if r.owner:
            links("admin")
    elif page == "start":
        body = ("Send or forward a message here to translate it into your reading language." if r.private else access)
        body += "\n\nIn an enabled group, each approved reader sees a personal translation beside the conversation."
        if not r.group:
            body += " " + approved
        links("private", "group")
        language()
    elif page == "private":
        body = ("Send or forward text here. I detect its language and translate into yours. "
                "Text already in your language may be skipped." if r.private else access + " Group approval is separate.")
        if r.private:
            body += ("\n\nYou can also send a screenshot, sticker, GIF, voice note or video." if s.media_enabled
                     else "\n\nMedia translation is switched off. Send text instead.")
        language()
        links("media", "dm")
    elif page == "group":
        body = ("Read the same conversation in different languages. Your translation appears beside the original "
                "and only you can see it. Telegram may miss these messages while you’re offline.")
        links("members", "setup")
    elif page == "members":
        body = ("Your account has group approval. Membership and settings are checked for each group."
                if r.group else approved)
        body += ("\n\nI use the language you write in, then your Telegram language, then the configured default. "
                 "A language you choose takes priority.")
        if s.onboarding_required and not user.onboarded:
            body += "\nChoose a language to finish setup."
        if r.group:
            action("👥 My Groups · mute or unmute", "me:groups")
            action("▶ Resume my translations" if user.paused else "⏸ Pause my translations",
                   "me:resume" if user.paused else "me:stop")
        language()
        links("missing")
    elif page == "setup":
        body = ("Add this bot to the group and promote it to administrator. "
                + {"all": "New groups are enabled automatically.", "owner_added": "New groups are enabled automatically "
                   "when a configured bot owner adds the bot."}.get(s.enable_new_groups, "New groups require activation.")
                + " A bot owner can check activation and media settings in /chats.\n\n"
                + approved + " Only the Telegram group owner can use /approveall for people seen there. "
                "Group administrators can revoke local approval. Each reader controls their language.")
    elif page == "write":
        body = ("Reply <code>/tr</code> to a group message to read it, even while paused. To compose a reply, "
                "try <code>/tr Thanks for the update</code> in an enabled group where you’re approved. "
                "The preview is personal. Copy puts up to 256 characters on your clipboard.")
        body += (" Send opens the inline picker. Select a result to share it." if r.inline else
                 " Sharing through inline mode requires approval from a bot owner, so use Copy.")
        links("inline")
    elif page == "inline":
        handle = "@" + html.escape(r.username) if r.username else "the bot’s @username"
        body = (f"In a chat, type {handle} followed by a space and your text. Select a translation "
                "to send it into that chat. Write-in language in Settings picks the language; automatic uses "
                "your groups’ languages."
                if r.inline else "Inline translation requires approval from a bot owner. Group approval alone "
                "doesn’t unlock it.")
        if can_set and r.inline:
            action("✍️ Write-in language", "ilang:menu")
    elif page in {"prefs", "wrong"}:
        lang = html.escape(lang_name(user.effective_lang or s.default_target_lang))
        body = f"Reading language · <b>{lang}</b> ({'chosen by you' if user.lang else 'automatic'})."
        body += "\nChoose a language to keep translations in it, even when you write in another language."
        if r.group:
            body += "\n\nGroup translations are " + ("paused." if user.paused else "active unless muted for a group.")
        if page == "prefs" and r.group:
            body += (" Private-chat backup can send a copy here if delivery fails. "
                     "Choose ‘I also read’ to skip other languages you understand.")
        if page == "prefs" and can_set:
            rows.extend(controls(ui.settings_kb(user, s.default_target_lang), path, group=r.group).inline_keyboard[:-1])
        else:
            language()
        if not can_set:
            body += "\n\nPreferences become available with private or group access."
    elif page == "issues":
        body = "Choose the problem you’re seeing."
        links("missing", "wrong", "dm", "media", "setup", "delay")
        if paid_help:
            links("plans")
    elif page == "missing":
        body = ("Confirm you’re a current member and approved in this group. The group must be enabled and the bot "
                "must be an administrator. Check pause, group mute and languages you already read.\n\n"
                "Your own messages, emoji-only messages and understood languages can be skipped. "
                "If Telegram missed a translation, reply /tr to the original."
                + (f" A busy group can reach its daily limit of {s.group_daily_limit:,} translations; automatic "
                   "translations there resume at midnight UTC, and /tr still works." if s.group_daily_limit else ""))
        if r.group:
            action("👥 My Groups", "me:groups")
            if user.paused:
                action("▶ Resume my translations", "me:resume")
    elif page == "delay":
        body = ("Fast conversations can fill the translation queue. Telegram or the translation service may "
                "also ask the bot to wait. Give it a moment, then reply /tr to the original. "
                "Open /recent here to read translations held back by a send limit."
                + (f" If a group reached its daily limit of {s.group_daily_limit:,} translations, automatic "
                   "translations there resume at midnight UTC." if s.group_daily_limit else ""))
        if r.group:
            action("Recent translations", "recent:menu:0")
    elif page == "dm":
        body = (access if not r.private else "Send a short sentence in another language. If that works, check the "
                "original for readable text or clear speech. If the bot is busy, wait briefly before retrying.")
        if r.private:
            body += " A rate-limit notice means wait before retrying. A service error can also delay a result."
        if paid_help:
            body += " Check your private balance if you see an allowance notice."
            links("plans")
        links("media")
    elif page == "media":
        body = ("Media translation is disabled here. Send or paste the text instead." if not s.media_enabled else
                f"Send a clear photo or sticker with readable text (up to {s.max_download_bytes / 1048576:g} MiB). "
                f"GIFs and video stickers can run up to {s.max_video_seconds:g} seconds. "
                f"Voice notes and videos can run up to {s.max_media_seconds:g} seconds. "
                f"GIF, voice and video downloads are limited to {s.max_video_bytes / 1048576:g} MiB.\n\n"
                "Crop small text or trim a clip to clear speech. Group media settings and temporary service "
                "availability can also affect results.")
    elif page == "more":
        body = "Find privacy details, account help and examples."
        links("privacy", "commands")
        if paid_help:
            links("plans")
    elif page == "privacy":
        body = ui.privacy_text(s.cache_ttl_days, s.message_map_retention_h).partition("\n")[2]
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
    elif page == "commands":
        body = ("Here in private chat, /language chooses your reading language and /settings opens preferences. "
                + ("/groups manages group mutes. /recent browses recent translations.\n\n" if r.group else "\n\n")
                + "In an enabled group, reply /tr to the message you want to read.")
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
