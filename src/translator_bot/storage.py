"""SQLite persistence (aiosqlite, WAL). All dynamic SQL interpolates only allow-listed column names; values are
always bound parameters (the `nosec B608` markers below).
 Stores preferences, approvals, chat config and *IDs/hashes* of messages.

Message text and translations are NOT persisted. The only persisted text is OCR output for media keyed by
Telegram `file_unique_id` (stickers/GIFs are shared assets), with a TTL.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE users (
        user_id INTEGER PRIMARY KEY,
        first_name TEXT,
        lang TEXT,
        onboarded INTEGER NOT NULL DEFAULT 0,
        approved INTEGER NOT NULL DEFAULT 0,
        approved_by INTEGER,
        approved_at INTEGER,
        paused INTEGER NOT NULL DEFAULT 0,
        started INTEGER NOT NULL DEFAULT 0,
        dm_fallback INTEGER NOT NULL DEFAULT 0,
        inline_lang TEXT,
        default_notice_sent INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL
    );
    CREATE TABLE chats (
        chat_id INTEGER PRIMARY KEY,
        title TEXT,
        type TEXT,
        active INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1,
        bot_is_admin INTEGER NOT NULL DEFAULT 0,
        settings TEXT NOT NULL DEFAULT '{}',
        updated_at INTEGER NOT NULL
    );
    CREATE TABLE topics (
        chat_id INTEGER NOT NULL,
        thread_id INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (chat_id, thread_id)
    );
    CREATE TABLE user_chat (
        user_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL,
        muted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, chat_id)
    );
    CREATE TABLE messages (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        thread_id INTEGER,
        sender_id INTEGER,
        source_lang TEXT,
        content_hash TEXT,
        status TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    );
    CREATE INDEX messages_created ON messages(created_at);
    CREATE TABLE deliveries (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        recipient_id INTEGER NOT NULL,
        channel TEXT NOT NULL,
        ephemeral_id INTEGER,
        dm_message_id INTEGER,
        lang TEXT,
        status TEXT NOT NULL,
        error TEXT,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (chat_id, message_id, recipient_id)
    );
    CREATE INDEX deliveries_created ON deliveries(created_at);
    CREATE TABLE media_cache (
        file_unique_id TEXT PRIMARY KEY,
        has_text INTEGER NOT NULL,
        text TEXT,
        source_lang TEXT,
        confidence REAL,
        translations TEXT NOT NULL DEFAULT '{}',
        created_at INTEGER NOT NULL
    );
    CREATE TABLE glossary (
        chat_id INTEGER NOT NULL,
        term TEXT NOT NULL,
        rendering TEXT NOT NULL,
        PRIMARY KEY (chat_id, term)
    );
    """,
    # 2: automatic reader language for approved members who never chose one (codes only, never text)
    """
    ALTER TABLE users ADD COLUMN lang_guess TEXT;
    ALTER TABLE users ADD COLUMN tg_lang TEXT;
    """,
    # 3: private-chat plan (Telegram Stars). Payments are kept for refunds and are never deleted.
    """
    ALTER TABLE users ADD COLUMN private_used INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN private_credit INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN lifetime INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE users ADD COLUMN free_pass INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE payments (
        charge_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        product TEXT NOT NULL,
        stars INTEGER NOT NULL,
        granted INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        refunded INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 4: approval by a group's own owner/admins - valid in that group only
    """
    ALTER TABLE user_chat ADD COLUMN approved INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE user_chat ADD COLUMN approved_by INTEGER;
    ALTER TABLE user_chat ADD COLUMN seen INTEGER NOT NULL DEFAULT 0;
    """,
    # 5: personal reading preferences (never amend an already released migration)
    """
    ALTER TABLE users ADD COLUMN also_reads TEXT NOT NULL DEFAULT '';
    ALTER TABLE users ADD COLUMN show_original INTEGER NOT NULL DEFAULT 0;
    """,
    # 6: provider daily request counts survive restarts (counts only), so a deploy can't re-spend a quota
    """
    CREATE TABLE provider_usage (
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        day TEXT NOT NULL,
        used INTEGER NOT NULL,
        PRIMARY KEY (provider, model)
    );
    """,
    # 7: reader preference: translate only messages that reply to or mention them (busy groups)
    """
    ALTER TABLE users ADD COLUMN only_mine INTEGER NOT NULL DEFAULT 0;
    """,
]

DEFAULT_CHAT_SETTINGS: dict[str, Any] = {
    "text": True,
    "captions": True,
    "images": True,
    "stickers": True,
    "animated": True,  # TGS + video stickers
    "gifs": True,
    "videos": True,  # videos & video notes up to MAX_MEDIA_SECONDS: speech + on-screen text
    "voice": True,  # voice messages & audio up to MAX_MEDIA_SECONDS
    "show_sender": False,  # include the sender's name in the private translation header
    "context": True,
    "show_original": False,  # include a short quote of the original in the ephemeral message
    "translate_bots": False,
}


@dataclass(slots=True)
class User:
    user_id: int
    first_name: str | None = None
    lang: str | None = None
    onboarded: bool = False
    approved: bool = False
    paused: bool = False
    started: bool = False
    dm_fallback: bool = False
    inline_lang: str | None = None
    default_notice_sent: bool = False
    lang_guess: str | None = None  # language they write in (majority of recent messages)
    tg_lang: str | None = None  # their Telegram app language
    private_used: int = 0  # private-chat translations delivered
    private_credit: int = 0  # purchased private-chat translations
    lifetime: bool = False  # bought unlimited
    free_pass: bool = False  # owner granted free lifetime use (/approvefree)
    also_reads: str = ""  # comma-separated languages they read besides their own (never translated for them)
    show_original: bool = False  # quote the original above each translation
    only_mine: bool = False  # translate only messages that reply to or mention them

    @property
    def also_reads_set(self) -> frozenset[str]:
        return frozenset(c for c in self.also_reads.split(",") if c)

    @property
    def effective_lang(self) -> str | None:
        """Chosen language, else the one they write in, else their Telegram app language."""
        return self.lang or self.lang_guess or self.tg_lang


@dataclass(slots=True)
class Chat:
    chat_id: int
    title: str | None = None
    type: str | None = None
    active: bool = True
    enabled: bool = True
    bot_is_admin: bool = False
    settings: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_CHAT_SETTINGS))


def _now() -> int:
    return int(time.time())


class Storage:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self._db: aiosqlite.Connection | None = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("storage not opened")
        return self._db

    async def open(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self.migrate()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def migrate(self) -> int:
        await self.db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        cur = await self.db.execute("SELECT MAX(version) FROM schema_version")
        row = await cur.fetchone()
        current = int(row[0] or 0) if row else 0
        for i, sql in enumerate(MIGRATIONS, start=1):
            if i <= current:
                continue
            # migration SQL is a compile-time constant from MIGRATIONS; `i` is an int
            await self.db.executescript(f"BEGIN; {sql} INSERT INTO schema_version(version) VALUES ({int(i)}); COMMIT;")  # noqa: S608  # nosec B608
            current = i
        return current

    # -- users -----------------------------------------------------------------------------------
    @staticmethod
    def _user(row: aiosqlite.Row) -> User:
        return User(
            user_id=row["user_id"], first_name=row["first_name"], lang=row["lang"], onboarded=bool(row["onboarded"]),
            approved=bool(row["approved"]), paused=bool(row["paused"]), started=bool(row["started"]),
            dm_fallback=bool(row["dm_fallback"]), inline_lang=row["inline_lang"],
            default_notice_sent=bool(row["default_notice_sent"]),
            lang_guess=row["lang_guess"], tg_lang=row["tg_lang"],
            private_used=int(row["private_used"]), private_credit=int(row["private_credit"]),
            lifetime=bool(row["lifetime"]), free_pass=bool(row["free_pass"]),
            also_reads=row["also_reads"] or "", show_original=bool(row["show_original"]),
            only_mine=bool(row["only_mine"]),
        )

    async def get_user(self, user_id: int) -> User | None:
        cur = await self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        return self._user(row) if row else None

    async def upsert_user(self, user_id: int, **fields: Any) -> User:
        allowed = {"first_name", "lang", "onboarded", "approved", "approved_by", "approved_at", "paused", "started",
                   "dm_fallback", "inline_lang", "default_notice_sent", "lang_guess", "tg_lang", "free_pass", "also_reads", "show_original", "only_mine"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown user fields: {bad}")
        await self.db.execute("INSERT OR IGNORE INTO users(user_id, updated_at) VALUES (?, ?)", (user_id, _now()))
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)  # keys validated against allow-list above
            vals = [int(v) if isinstance(v, bool) else v for v in fields.values()]
            await self.db.execute(f"UPDATE users SET {cols}, updated_at=? WHERE user_id=?",  # noqa: S608  # nosec B608
                                  (*vals, _now(), user_id))
        await self.db.commit()
        user = await self.get_user(user_id)
        assert user is not None
        return user

    async def set_approved(self, user_id: int, approved: bool, by: int) -> User:
        return await self.upsert_user(user_id, approved=approved, approved_by=by if approved else None,
                                      approved_at=_now() if approved else None)

    async def approved_users(self) -> list[User]:
        cur = await self.db.execute("SELECT * FROM users WHERE approved=1 ORDER BY user_id")
        return [self._user(r) for r in await cur.fetchall()]

    async def delete_user_data(self, user_id: int) -> None:
        """/forgetme: removes preferences and delivery records. Kept: approval (owner decision) and the private-chat
        plan counters (purchases and usage - deleting them would void what the user paid for, or reset the free
        allowance). Payment records stay in `payments` for refunds."""
        cur = await self.db.execute("SELECT approved, private_used, private_credit, lifetime, free_pass FROM users "
                                    "WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        approved = bool(row["approved"]) if row else False
        plan = (int(row["private_used"]), int(row["private_credit"]), int(row["lifetime"]),
                int(row["free_pass"])) if row else (0, 0, 0, 0)
        await self.db.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        await self.db.execute("DELETE FROM user_chat WHERE user_id=?", (user_id,))
        await self.db.execute("DELETE FROM deliveries WHERE recipient_id=?", (user_id,))
        await self.db.execute("UPDATE messages SET sender_id=NULL WHERE sender_id=?", (user_id,))
        if approved or any(plan):
            await self.db.execute("INSERT INTO users(user_id, approved, private_used, private_credit, lifetime, "
                                  "free_pass, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                  (user_id, int(approved), *plan, _now()))
        await self.db.commit()

    # -- private-chat plan (Telegram Stars) ------------------------------------------------------
    async def add_private_use(self, user_id: int) -> None:
        await self.db.execute("INSERT OR IGNORE INTO users(user_id, updated_at) VALUES (?, ?)", (user_id, _now()))
        await self.db.execute("UPDATE users SET private_used = private_used + 1 WHERE user_id=?", (user_id,))
        await self.db.commit()

    async def record_payment(self, charge_id: str, user_id: int, product: str, stars: int, granted: int) -> bool:
        """Credit a Stars payment exactly once. Returns False if this charge was already recorded."""
        await self.db.execute("INSERT OR IGNORE INTO users(user_id, updated_at) VALUES (?, ?)", (user_id, _now()))
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO payments(charge_id, user_id, product, stars, granted, created_at) "
            "VALUES (?,?,?,?,?,?)", (charge_id, user_id, product, stars, granted, _now()))
        if cur.rowcount == 0:
            await self.db.commit()
            return False
        if product == "life":
            await self.db.execute("UPDATE users SET lifetime=1, updated_at=? WHERE user_id=?", (_now(), user_id))
        else:
            await self.db.execute("UPDATE users SET private_credit = private_credit + ?, updated_at=? WHERE user_id=?",
                                  (granted, _now(), user_id))
        await self.db.commit()
        return True

    async def payment(self, charge_id: str) -> dict[str, Any] | None:
        cur = await self.db.execute("SELECT * FROM payments WHERE charge_id=?", (charge_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def mark_refunded(self, charge_id: str) -> dict[str, Any] | None:
        """Revert a payment's grant once (owner refund or Telegram refund). Returns the payment, or None."""
        cur = await self.db.execute("UPDATE payments SET refunded=1 WHERE charge_id=? AND refunded=0", (charge_id,))
        if cur.rowcount == 0:
            await self.db.commit()
            return None
        pay = await self.payment(charge_id)
        assert pay is not None
        if pay["product"] == "life":
            await self.db.execute("UPDATE users SET lifetime=0, updated_at=? WHERE user_id=?",
                                  (_now(), pay["user_id"]))
        else:
            await self.db.execute("UPDATE users SET private_credit = MAX(0, private_credit - ?), updated_at=? "
                                  "WHERE user_id=?", (pay["granted"], _now(), pay["user_id"]))
        await self.db.commit()
        return pay

    async def free_pass_users(self) -> list[User]:
        cur = await self.db.execute("SELECT * FROM users WHERE free_pass=1 ORDER BY user_id")
        return [self._user(r) for r in await cur.fetchall()]

    async def payments_summary(self) -> tuple[int, int]:
        cur = await self.db.execute("SELECT COUNT(*), COALESCE(SUM(stars), 0) FROM payments WHERE refunded=0")
        row = await cur.fetchone()
        return (int(row[0]), int(row[1])) if row else (0, 0)

    # -- chats -----------------------------------------------------------------------------------
    @staticmethod
    def _chat(row: aiosqlite.Row) -> Chat:
        settings = dict(DEFAULT_CHAT_SETTINGS)
        with contextlib.suppress(json.JSONDecodeError):
            settings.update(json.loads(row["settings"] or "{}"))
        return Chat(chat_id=row["chat_id"], title=row["title"], type=row["type"], active=bool(row["active"]),
                    enabled=bool(row["enabled"]), bot_is_admin=bool(row["bot_is_admin"]), settings=settings)

    async def get_chat(self, chat_id: int) -> Chat | None:
        cur = await self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        row = await cur.fetchone()
        return self._chat(row) if row else None

    async def upsert_chat(self, chat_id: int, **fields: Any) -> Chat:
        allowed = {"title", "type", "active", "enabled", "bot_is_admin", "settings"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unknown chat fields: {bad}")
        await self.db.execute("INSERT OR IGNORE INTO chats(chat_id, updated_at) VALUES (?, ?)", (chat_id, _now()))
        if "settings" in fields:
            fields["settings"] = json.dumps(fields["settings"], sort_keys=True)
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            vals = [int(v) if isinstance(v, bool) else v for v in fields.values()]
            await self.db.execute(f"UPDATE chats SET {cols}, updated_at=? WHERE chat_id=?",  # noqa: S608  # nosec B608
                                  (*vals, _now(), chat_id))
        await self.db.commit()
        chat = await self.get_chat(chat_id)
        assert chat is not None
        return chat

    async def active_chats(self) -> list[Chat]:
        cur = await self.db.execute("SELECT * FROM chats WHERE active=1 ORDER BY title")
        return [self._chat(r) for r in await cur.fetchall()]

    async def migrate_chat_id(self, old: int, new: int) -> None:
        """Group upgraded to supergroup: chat id changes.

        The new id's row may already exist (its my_chat_member update can arrive before migrate_to_chat_id, and
        is created disabled with default settings): the old row's enabled flag and settings win, then the old
        row is removed. `UPDATE OR IGNORE` alone silently kept the old row and lost the configuration."""
        cur = await self.db.execute("SELECT enabled, settings, title FROM chats WHERE chat_id=?", (old,))
        old_row = await cur.fetchone()
        cur = await self.db.execute("SELECT 1 FROM chats WHERE chat_id=?", (new,))
        if old_row is not None and await cur.fetchone() is not None:
            await self.db.execute(
                "UPDATE chats SET enabled=?, settings=?, title=COALESCE(title, ?), active=1, updated_at=? "
                "WHERE chat_id=?", (old_row["enabled"], old_row["settings"], old_row["title"], _now(), new))
        for table in ("chats", "topics", "user_chat", "messages", "deliveries", "glossary"):
            await self.db.execute(f"UPDATE OR IGNORE {table} SET chat_id=? WHERE chat_id=?", (new, old))  # noqa: S608  # nosec B608
            await self.db.execute(f"DELETE FROM {table} WHERE chat_id=?", (old,))  # noqa: S608  # nosec B608
        await self.db.commit()

    async def topic_enabled(self, chat_id: int, thread_id: int | None) -> bool:
        if thread_id is None:
            return True
        cur = await self.db.execute("SELECT enabled FROM topics WHERE chat_id=? AND thread_id=?", (chat_id, thread_id))
        row = await cur.fetchone()
        return bool(row["enabled"]) if row else True

    async def set_topic_enabled(self, chat_id: int, thread_id: int, enabled: bool) -> None:
        await self.db.execute(
            "INSERT INTO topics(chat_id, thread_id, enabled) VALUES (?,?,?) "
            "ON CONFLICT(chat_id, thread_id) DO UPDATE SET enabled=excluded.enabled", (chat_id, thread_id, int(enabled)))
        await self.db.commit()

    # -- per-user per-chat -----------------------------------------------------------------------
    async def muted_users(self, chat_id: int) -> set[int]:
        cur = await self.db.execute("SELECT user_id FROM user_chat WHERE chat_id=? AND muted=1", (chat_id,))
        return {r["user_id"] for r in await cur.fetchall()}

    async def set_chat_approved(self, user_id: int, chat_id: int, approved: bool, by: int) -> None:
        """Approval by a group's owner/admin: translations (and /tr) in that group only."""
        await self.db.execute("INSERT OR IGNORE INTO users(user_id, updated_at) VALUES (?, ?)", (user_id, _now()))
        await self.db.execute(
            "INSERT INTO user_chat(user_id, chat_id, approved, approved_by) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id, chat_id) DO UPDATE SET approved=excluded.approved, approved_by=excluded.approved_by",
            (user_id, chat_id, int(approved), by if approved else None))
        await self.db.commit()

    async def mark_participant(self, user_id: int, chat_id: int) -> None:
        """Seen in this group (wrote, joined, used /tr): a reader when the group's admins approved everyone."""
        await self.db.execute("INSERT OR IGNORE INTO users(user_id, updated_at) VALUES (?, ?)", (user_id, _now()))
        await self.db.execute("INSERT INTO user_chat(user_id, chat_id, seen) VALUES (?,?,1) "
                              "ON CONFLICT(user_id, chat_id) DO UPDATE SET seen=1", (user_id, chat_id))
        await self.db.commit()

    async def seen_in(self, user_id: int, chat_id: int) -> bool:
        cur = await self.db.execute("SELECT 1 FROM user_chat WHERE user_id=? AND chat_id=? AND seen=1",
                                    (user_id, chat_id))
        return await cur.fetchone() is not None

    async def seen_anywhere(self, user_id: int) -> bool:
        cur = await self.db.execute("SELECT 1 FROM user_chat WHERE user_id=? AND seen=1 LIMIT 1", (user_id,))
        return await cur.fetchone() is not None

    async def participants(self, chat_id: int) -> list[User]:
        cur = await self.db.execute("SELECT u.* FROM users u JOIN user_chat c ON u.user_id = c.user_id "
                                    "WHERE c.chat_id=? AND c.seen=1", (chat_id,))
        return [self._user(r) for r in await cur.fetchall()]

    async def chat_approved_users(self, chat_id: int) -> list[User]:
        cur = await self.db.execute("SELECT u.* FROM users u JOIN user_chat c ON u.user_id = c.user_id "
                                    "WHERE c.chat_id=? AND c.approved=1", (chat_id,))
        return [self._user(r) for r in await cur.fetchall()]

    async def is_chat_approved(self, user_id: int, chat_id: int | None = None) -> bool:
        """Approved by the admins of `chat_id` (or of any group, when chat_id is None)."""
        if chat_id is None:
            cur = await self.db.execute("SELECT 1 FROM user_chat WHERE user_id=? AND approved=1 LIMIT 1", (user_id,))
        else:
            cur = await self.db.execute("SELECT 1 FROM user_chat WHERE user_id=? AND chat_id=? AND approved=1",
                                        (user_id, chat_id))
        return await cur.fetchone() is not None

    async def set_muted(self, user_id: int, chat_id: int, muted: bool) -> None:
        await self.db.execute(
            "INSERT INTO user_chat(user_id, chat_id, muted) VALUES (?,?,?) "
            "ON CONFLICT(user_id, chat_id) DO UPDATE SET muted=excluded.muted", (user_id, chat_id, int(muted)))
        await self.db.commit()

    # -- message claims (idempotency) ------------------------------------------------------------
    async def claim_message(self, chat_id: int, message_id: int, thread_id: int | None, sender_id: int | None,
                            content_hash: str) -> bool:
        """Atomically claim a message for processing. False if already claimed (duplicate update)."""
        cur = await self.db.execute(
            "INSERT OR IGNORE INTO messages(chat_id, message_id, thread_id, sender_id, content_hash, status, created_at) "
            "VALUES (?,?,?,?,?, 'processing', ?)", (chat_id, message_id, thread_id, sender_id, content_hash, _now()))
        await self.db.commit()
        return cur.rowcount == 1

    async def get_message(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        cur = await self.db.execute("SELECT * FROM messages WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_message(self, chat_id: int, message_id: int, **fields: Any) -> None:
        allowed = {"status", "source_lang", "content_hash"}
        if set(fields) - allowed:
            raise ValueError("bad message fields")
        cols = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE messages SET {cols} WHERE chat_id=? AND message_id=?",  # noqa: S608  # nosec B608
                              (*fields.values(), chat_id, message_id))
        await self.db.commit()

    async def save_daily_usage(self, provider: str, usage: dict[str, tuple[str, int]]) -> None:
        """Remember today's request count per model ({model: (day, used)})."""
        if not usage:
            return
        await self.db.executemany(
            "INSERT INTO provider_usage(provider, model, day, used) VALUES (?,?,?,?) "
            "ON CONFLICT(provider, model) DO UPDATE SET day=excluded.day, used=excluded.used",
            [(provider, model, day, used) for model, (day, used) in usage.items()])
        await self.db.commit()

    async def load_daily_usage(self, provider: str) -> dict[str, tuple[str, int]]:
        cur = await self.db.execute("SELECT model, day, used FROM provider_usage WHERE provider=?", (provider,))
        return {r["model"]: (r["day"], int(r["used"])) for r in await cur.fetchall()}

    async def finish_unfinished(self, chat_id: int, message_ids: list[int], status: str) -> int:
        """Give messages still marked "processing" a final status (a job that timed out or failed).
        Never overwrites a status a finished job already wrote. Returns how many were updated."""
        if not message_ids:
            return 0
        marks = ",".join("?" * len(message_ids))
        cur = await self.db.execute(
            f"UPDATE messages SET status=? WHERE chat_id=? AND status='processing' AND message_id IN ({marks})",  # noqa: S608  # nosec B608
            (status, chat_id, *message_ids))
        await self.db.commit()
        return cur.rowcount or 0

    # -- deliveries ------------------------------------------------------------------------------
    async def record_delivery(self, chat_id: int, message_id: int, recipient_id: int, *, channel: str, status: str,
                              lang: str | None, ephemeral_id: int | None = None, dm_message_id: int | None = None,
                              error: str | None = None) -> None:
        await self.db.execute(
            "INSERT INTO deliveries(chat_id, message_id, recipient_id, channel, ephemeral_id, dm_message_id, lang, status,"
            " error, created_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat_id, message_id, recipient_id) DO UPDATE SET"
            " channel=excluded.channel, ephemeral_id=COALESCE(excluded.ephemeral_id, ephemeral_id),"
            " dm_message_id=COALESCE(excluded.dm_message_id, dm_message_id), lang=excluded.lang,"
            " status=excluded.status, error=excluded.error",
            (chat_id, message_id, recipient_id, channel, ephemeral_id, dm_message_id, lang, status, error, _now()))
        await self.db.commit()

    async def ping(self) -> None:
        cur = await self.db.execute("SELECT 1")
        await cur.fetchone()

    async def messages_for_ephemeral(self, chat_id: int, ephemeral_id: int, recipient_id: int) -> list[int]:
        """Original message ids whose translation lives in this recipient's ephemeral (a burst covers several).
        Per recipient: ephemeral ids are only meaningful together with their receiver."""
        cur = await self.db.execute("SELECT DISTINCT message_id FROM deliveries WHERE chat_id=? AND ephemeral_id=? "
                                    "AND recipient_id=?", (chat_id, ephemeral_id, recipient_id))
        return [int(r["message_id"]) for r in await cur.fetchall()]

    async def ephemeral_originals(self, chat_id: int, recipient_id: int, ephemeral_id: int) -> list[int]:
        """Original message ids whose translation for this reader lives in this one ephemeral message."""
        cur = await self.db.execute(
            "SELECT message_id FROM deliveries WHERE chat_id=? AND recipient_id=? AND ephemeral_id=?"
            " AND channel='ephemeral'", (chat_id, recipient_id, ephemeral_id))
        return [int(r[0]) for r in await cur.fetchall()]

    async def deliveries_for(self, chat_id: int, message_id: int) -> list[dict[str, Any]]:
        cur = await self.db.execute("SELECT * FROM deliveries WHERE chat_id=? AND message_id=?", (chat_id, message_id))
        return [dict(r) for r in await cur.fetchall()]

    async def delivery_stats(self, since_s: int = 86400) -> dict[str, int]:
        cur = await self.db.execute(
            "SELECT channel || ':' || status AS k, COUNT(*) AS n FROM deliveries WHERE created_at>=? GROUP BY k",
            (_now() - since_s,))
        return {r["k"]: r["n"] for r in await cur.fetchall()}

    # -- media OCR cache -------------------------------------------------------------------------
    async def get_media(self, file_unique_id: str, ttl_s: int) -> dict[str, Any] | None:
        cur = await self.db.execute("SELECT * FROM media_cache WHERE file_unique_id=? AND created_at>=?",
                                    (f"ocr2:{file_unique_id}", _now() - ttl_s))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["file_unique_id"] = file_unique_id
        d["translations"] = json.loads(d["translations"] or "{}")
        return d

    async def put_media(self, file_unique_id: str, *, has_text: bool, text: str | None, source_lang: str | None,
                        confidence: float, translations: dict[str, str]) -> None:
        await self.db.execute(
            "INSERT INTO media_cache(file_unique_id, has_text, text, source_lang, confidence, translations, created_at)"
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(file_unique_id) DO UPDATE SET has_text=excluded.has_text,"
            " text=excluded.text, source_lang=excluded.source_lang, confidence=excluded.confidence,"
            " translations=excluded.translations, created_at=excluded.created_at",
            (f"ocr2:{file_unique_id}", int(has_text), text, source_lang, confidence, json.dumps(translations, ensure_ascii=False),
             _now()))
        await self.db.commit()

    # -- glossary --------------------------------------------------------------------------------
    async def glossary(self, chat_id: int) -> list[tuple[str, str]]:
        cur = await self.db.execute("SELECT term, rendering FROM glossary WHERE chat_id=? ORDER BY term LIMIT 100",
                                    (chat_id,))
        return [(r["term"], r["rendering"]) for r in await cur.fetchall()]

    async def set_glossary(self, chat_id: int, term: str, rendering: str | None) -> None:
        if rendering is None:
            await self.db.execute("DELETE FROM glossary WHERE chat_id=? AND term=?", (chat_id, term))
        else:
            await self.db.execute("INSERT INTO glossary(chat_id, term, rendering) VALUES (?,?,?) ON CONFLICT(chat_id, term)"
                                  " DO UPDATE SET rendering=excluded.rendering", (chat_id, term, rendering))
        await self.db.commit()

    # -- retention -------------------------------------------------------------------------------
    async def cleanup(self, message_retention_s: int, media_ttl_s: int) -> dict[str, int]:
        cutoff = _now() - message_retention_s
        c1 = await self.db.execute("DELETE FROM messages WHERE created_at<?", (cutoff,))
        c2 = await self.db.execute("DELETE FROM deliveries WHERE created_at<?", (cutoff,))
        c3 = await self.db.execute("DELETE FROM media_cache WHERE created_at<?", (_now() - media_ttl_s,))
        await self.db.commit()
        return {"messages": c1.rowcount, "deliveries": c2.rowcount, "media": c3.rowcount}
