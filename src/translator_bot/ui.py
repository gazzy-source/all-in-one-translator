"""Texts and inline keyboards for private-chat UX. All group interaction is ephemeral and minimal."""

from __future__ import annotations

import html

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from translator_bot.billing import Plan
from translator_bot.languages import LANGUAGES, POPULAR, Language, lang_name
from translator_bot.storage import DEFAULT_CHAT_SETTINGS, Chat, User

PAGE = 18


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _rows(buttons: list[InlineKeyboardButton], per_row: int) -> list[list[InlineKeyboardButton]]:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def lang_button(lang: Language, current: str | None, prefix: str) -> InlineKeyboardButton:
    mark = "✅ " if lang.code == current else flag(lang.code) + " "
    return _btn(f"{mark}{lang.native}", f"{prefix}:set:{lang.code}")


def language_menu(current: str | None, prefix: str = "lang") -> InlineKeyboardMarkup:
    codes = [c for c in POPULAR if c in LANGUAGES]
    if current in LANGUAGES and current not in codes:
        codes.insert(0, current)  # e.g. Burmese: the reader's own language is always on the first page
    pop = [lang_button(LANGUAGES[c], current, prefix) for c in codes]
    rows = _rows(pop, 3)
    rows.append([_btn("🌍 More languages A–Z ›", f"{prefix}:page:0")])
    if prefix == "ilang":
        rows.append([_btn(("✅ " if current is None else "") + "↺ Automatic (your groups’ languages)", "ilang:auto")])
    rows.append([_btn("🌐 Help Home", "help:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def language_page(page: int, current: str | None, prefix: str = "lang") -> InlineKeyboardMarkup:
    # the languages not on the first page, A–Z (the first page lists the most used ones)
    langs = sorted((lg for lg in LANGUAGES.values() if lg.code not in POPULAR), key=lambda lang: lang.name)
    pages = max(1, (len(langs) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    chunk = langs[page * PAGE:(page + 1) * PAGE]
    rows = _rows([_btn(("✅ " if lg.code == current else flag(lg.code) + " ") + lg.name, f"{prefix}:set:{lg.code}")
                  for lg in chunk], 3)
    nav = []
    if page > 0:
        nav.append(_btn("‹ Prev", f"{prefix}:page:{page - 1}"))
    nav.append(_btn(f"{page + 1}/{pages}", f"{prefix}:menu"))
    if page < pages - 1:
        nav.append(_btn("Next ›", f"{prefix}:page:{page + 1}"))
    rows.append(nav)
    rows.append([_btn("🌐 Help Home", "help:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def suggestions_kb(langs: list[Language], current: str | None, prefix: str = "lang") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[*_rows([lang_button(lg, current, prefix) for lg in langs], 2), [_btn("🌍 All languages", f"{prefix}:page:0")]])


LANGUAGE_PROMPT = (
    "🌐 <b>Which language should I translate into?</b>\n"
    "Tap one below, or type its name (e.g. <i>Hindi</i>, <i>español</i>, <i>ja</i>)."
)


MEDIA_TYPES = "text, stickers, GIFs, photos, videos and voice notes"


def home(user: User, default_lang: str, *, approved: bool, private_ok: bool) -> tuple[str, InlineKeyboardMarkup]:
    lang = user.effective_lang or default_lang
    how = "chosen by you" if user.lang else "automatic"
    lines = [f"<b>Your translator</b> · {html.escape(lang_name(lang))} ({how})"]
    if approved:
        lines.append("⏸ Your group translations are paused." if user.paused else
                     "In your groups, messages in other languages get a translation under them that only you see.")
    else:
        lines.append("For group translations, ask a group admin to reply /approve to one of your messages there.")
    if private_ok:
        lines.append("To translate something here, just send or forward it.")
    rows = [[_btn("▶️ Resume translations", "me:resume")]] if approved and user.paused else []
    rows += [[_btn("🌐 Change language", "lang:menu"), _btn("⚙️ Settings", "me:show")]]
    if approved:
        rows.append([_btn("🕘 Recent translations", "recent:menu:0")])
    rows.append([_btn("❓ Help", "help:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


ACCESS_DENIED = (
    "🔒 Ask a group admin to approve you — they reply /approve to one of your messages in the group "
    "(only they see it). Your Telegram ID: <code>{uid}</code>"
)


def flag(code: str | None) -> str:
    """Emoji flag of a language (decorative; 🌐 where no flag exists, e.g. Catalan, Esperanto)."""
    lg = LANGUAGES.get(code or "")
    return (lg.flag if lg and lg.flag else "🌐") if code else "🌐"


def help_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[_btn("🌐 Help Home", "help:home")]])


def paywall_kb(plan: Plan) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"⭐ {plan.pack_price:,} · {plan.pack_size:,} more translations", "pay:pack")],
        [_btn(f"♾ {plan.lifetime_price:,} · Unlimited forever", "pay:life")],
    ])


def terms_text(plan: Plan) -> str:
    if not plan.enabled:
        return ("<b>Terms</b>\n• Private-chat translations are free here; nothing is sold.\n"
                "• Translations are made by AI services and may contain mistakes; delivery speed depends on "
                "Telegram and those services.\n"
                "• Group translations are free for eligible, approved group members.")
    return (
        "<b>Terms of purchase</b>\n"
        f"• Everyone gets {plan.free:,} free private-chat translations. After that: {plan.pack_size:,} more for "
        f"{plan.pack_price:,} ⭐, or unlimited for life for {plan.lifetime_price:,} ⭐ (Telegram Stars).\n"
        "• A translation counts only when it's delivered to you. Purchases are digital, tied to your Telegram "
        "account, and take effect immediately.\n"
        "• \"Lifetime\" means for as long as this bot is operated. Translations are made by AI services and may "
        "contain mistakes; delivery speed depends on Telegram and those services.\n"
        "• Problems or refund requests: /paysupport. Refunds are made in Stars to the same account.\n"
        "• Group translations are free for eligible, approved group members."
    )


def privacy_text(cache_days: int, retention_h: int) -> str:
    return (
        "<b>Privacy</b>\n"
        "• To translate, the bot receives group messages (as an admin) and what you send it here. Message text "
        "is processed in memory, never written to disk, and never logged.\n"
        "• Text that needs translating is sent to the translation services (DeepL, Google Gemini). Stickers, GIFs, "
        "photos, video frames and voice audio may be sent to Google Gemini to read text and speech. Their privacy "
        "terms apply to what they receive.\n"
        "• Media is downloaded temporarily, processed and deleted immediately. "
        + (f"Text recognized in shared stickers/GIFs and its translations are cached by Telegram file id for reuse, "
           f"for up to {cache_days} days.\n" if cache_days > 0 else "Recognized text is not kept for reuse.\n")
        +
        "• Stored: your user ID and first name, chosen and automatically detected languages (including your Telegram "
        "app language), pause/mute settings, approval status, the groups you were seen writing in, and "
        f"message/delivery IDs (no content) for up to {retention_h} h to handle edits and avoid duplicates.\n"
        "• Translations are shown only to you via Telegram ephemeral messages. Telegram may not deliver them when "
        "you're offline and may remove them later; this is not end-to-end encryption.\n"
        "• Translations are kept in memory for reuse for up to 6 hours; /recent keeps yours for up to 15 minutes. "
        "Nothing in memory survives a restart. Pages opened here remain in your Telegram chat.\n"
        "• Purchases: Telegram processes Stars payments; the bot keeps the payment ID, amount and what it unlocked "
        "(needed for refunds) and a count of your private-chat translations.\n"
        "/forgetme deletes preferences, group-specific records and delivery history. Bot-owner approval, free passes, "
        "purchases and private usage counts are kept."
    )


def settings_kb(user: User, default_lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [_btn(f"🌐 Language: {lang_name(user.effective_lang or default_lang)}", "lang:menu")],
        [_btn("▶️ Resume translations" if user.paused else "⏸ Pause translations", "me:resume" if user.paused else "me:stop")],
        [_btn(("✅" if user.dm_fallback else "⬜") + " Private-chat backup if in-group delivery fails",
              "me:dm:off" if user.dm_fallback else "me:dm:on")],
        [_btn("📚 I also read: " + (", ".join(flag(c) for c in sorted(user.also_reads_set)) or "—"), "also:menu")],
        [_btn(("✅" if user.show_original else "⬜") + " Show the original above translations", "me:orig:off" if user.show_original else "me:orig:on")],
        [_btn(("✅" if user.only_mine else "⬜") + " Only replies to me and @mentions", "me:mine:off" if user.only_mine else "me:mine:on")],
        [_btn("✍️ Write-in language (/tr, inline): " + (lang_name(user.inline_lang) if user.inline_lang
                                                            else "Automatic"), "ilang:menu")],
        [_btn("👥 My groups", "me:groups"), _btn("🔒 Privacy", "me:privacy")],
        [_btn("‹ Home", "home:open")],
    ])


ALSO_PROMPT = ("📚 <b>Languages you also read</b>\nAutomatic group translations skip messages confidently identified "
               "as one of these languages. Mixed or uncertain messages may still be translated. "
               "Tap to switch on/off. You can always request a translation with /tr.")


def also_reads_kb(user: User, default_lang: str, page: int = 0) -> InlineKeyboardMarkup:
    mine = user.effective_lang or default_lang
    picked = user.also_reads_set
    codes = [c for c in POPULAR if c in LANGUAGES and c != mine]
    codes += sorted((c for c in LANGUAGES if c != mine and c not in codes), key=lambda c: LANGUAGES[c].name)
    pages = max(1, (len(codes) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    buttons = [_btn(("✅ " if c in picked else flag(c) + " ") + LANGUAGES[c].native, f"also:{'remove' if c in picked else 'add'}:{c}:{page}")
               for c in codes[page * PAGE:(page + 1) * PAGE]]
    nav = []
    if page:
        nav.append(_btn("‹ Back", f"also:page:{page - 1}"))
    if page + 1 < pages:
        nav.append(_btn("More languages ›", f"also:page:{page + 1}"))
    return InlineKeyboardMarkup(inline_keyboard=[*_rows(buttons, 3), *([nav] if nav else []),
                                                 [_btn("✔️ Done", "also:done")]])


def _list_page(rows: list[list[InlineKeyboardButton]], page: int, route: str) -> list[list[InlineKeyboardButton]]:
    last = max(0, (len(rows) - 1) // PAGE)
    page = min(last, max(0, page))
    nav = []
    if page:
        nav.append(_btn("‹ Previous", f"{route}:{page - 1}"))
    if page < last:
        nav.append(_btn("Next ›", f"{route}:{page + 1}"))
    return rows[page * PAGE:(page + 1) * PAGE] + ([nav] if nav else [])


def groups_kb(groups: list[tuple[Chat, bool]], page: int = 0) -> InlineKeyboardMarkup:
    rows = [[_btn(("🔕 " if muted else "🔔 ") + (c.title or str(c.chat_id))[:40], f"me:{'unmute' if muted else 'quiet'}:{c.chat_id}")]
            for c, muted in groups]
    return InlineKeyboardMarkup(inline_keyboard=[*(_list_page(rows, page, "me:groups") or [[_btn("↻ Refresh", "me:groups")]]),
                                                [_btn("🌐 Help Home", "help:home")]])


# --- owner ---------------------------------------------------------------------------------------

CHAT_TOGGLES = [("enabled", "Translation"), ("text", "Text"), ("captions", "Captions"), ("images", "Images (OCR)"),
                ("stickers", "Stickers"), ("animated", "Animated/video stickers"), ("gifs", "GIFs"),
                ("videos", "Videos (speech + text, ≤{limit})"), ("voice", "Voice messages (≤{limit})"),
                ("show_sender", "Show sender name"),
                ("context", "Conversation context"), ("show_original", "Quote original"),
                ("translate_bots", "Translate other bots")]


def chats_kb(chats: list[Chat], page: int = 0) -> InlineKeyboardMarkup:
    rows = [[_btn(("🟢 " if c.enabled and c.bot_is_admin else "🟡 " if c.enabled else "⚪ ")
                  + (c.title or str(c.chat_id))[:40], f"own:chat:{c.chat_id}")] for c in chats]
    return InlineKeyboardMarkup(inline_keyboard=_list_page(rows, page, "own:chats") or [[_btn("↻ Refresh", "own:chats")]])


def _duration(seconds: float) -> str:
    return f"{int(seconds) // 60} min" if seconds >= 60 and int(seconds) % 60 == 0 else f"{int(seconds)} s"


def chat_settings_kb(chat: Chat, max_media_seconds: float = 60) -> InlineKeyboardMarkup:
    rows = []
    for key, template in CHAT_TOGGLES:
        label = template.format(limit=_duration(max_media_seconds))
        on = chat.enabled if key == "enabled" else bool(chat.settings.get(key, DEFAULT_CHAT_SETTINGS.get(key)))
        rows.append([_btn(("✅ " if on else "⬜ ") + label, f"own:tog:{chat.chat_id}:{key}")])
    rows.append([_btn("🔍 Re-check setup", f"own:check:{chat.chat_id}"), _btn("‹ Back", "own:chats")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def recipients_kb(users: list[User], page: int = 0) -> InlineKeyboardMarkup:
    rows = [[_btn(f"❌ {(u.first_name or '')[:24]} ({u.user_id}) · {lang_name(u.effective_lang or 'en')}",
                  f"own:revoke:{u.user_id}")] for u in users]
    return InlineKeyboardMarkup(inline_keyboard=_list_page(rows, page, "own:recipients") or [[_btn("↻ Refresh", "own:recipients")]])
