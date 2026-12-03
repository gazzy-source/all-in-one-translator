"""Owner-facing reports: /status, the delivery-failure digest and the server-load notice.

Pure formatting over metric snapshots, so every number shown is testable and the wording stays in one place.
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# Delivery failure reasons in owner language, and whether the translation stays readable in /recent.
REASONS: dict[str, tuple[str, bool]] = {
    "global send limit": ("bot-wide send limit (all groups together)", True),
    "chat send limit": ("this group's send limit", True),
    "reader send limit": ("one reader's send limit", True),
    "telegram cooldown": ("Telegram asked the bot to slow down", True),
    "retry_after": ("Telegram asked the bot to slow down", True),
    "not_member": ("reader is no longer in the group", False),
    "forbidden": ("reader blocked the bot", False),
    "parse_error": ("formatting rejected by Telegram", False),
    "reply_not_found": ("original message was deleted", False),
    "ephemeral_not_allowed": ("private in-group messages unavailable (bot admin rights?)", False),
    "retries exhausted": ("Telegram kept failing", False),
}


MEDIA_KINDS = {"caption": "Captioned media", "image": "Images", "sticker": "Stickers",
               "animated_sticker": "Animated stickers", "video_sticker": "Video stickers", "gif": "GIFs",
               "video": "Videos", "voice": "Voice messages"}


def reason_text(reason: str) -> tuple[str, bool]:
    key = reason.removeprefix("ephemeral ").split(":")[0]
    if key.startswith("api"):
        return "network or Telegram error", False
    if key.startswith("bad_request"):
        return "rejected by Telegram", False
    return REASONS.get(key, (key.replace("_", " "), False))


def duration(seconds: float) -> str:
    s = int(seconds)
    if s < 90:
        return f"{s} s"
    m = s // 60
    if m < 90:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min" if m else f"{h} h"
    return f"{h // 24} d {h % 24} h"


def secs(ms: float) -> str:
    return f"{ms / 1000:.1f} s" if ms < 60_000 else duration(ms / 1000)


def timing(p: Mapping[str, float] | None) -> str | None:
    if not p or not p.get("n"):
        return None
    return f"median {secs(p['p50'])} (95% within {secs(p['p95'])})"


def pct(part: float, whole: float) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "–"


# -- delivery-failure digest -----------------------------------------------------------------------

def digest_text(counts: Mapping[tuple[int, str], int], titles: Mapping[int, str], minutes: int) -> str:
    by_chat: dict[int, list[tuple[str, int, bool]]] = {}
    for (chat_id, reason), n in counts.items():
        text, recoverable = reason_text(reason)
        by_chat.setdefault(chat_id, []).append((text, n, recoverable))
    total = sum(counts.values())
    lines = [f"⚠️ <b>{total:,} private translation{'s' if total != 1 else ''} not delivered</b> "
             f"(last {duration(minutes * 60)})"]
    any_recoverable = False
    for chat_id, rows in sorted(by_chat.items(), key=lambda kv: -sum(n for _, n, _ in kv[1])):
        lines.append(f"\n<b>{html.escape(titles.get(chat_id, str(chat_id)))}</b>")
        for text, n, recoverable in sorted(rows, key=lambda r: -r[1]):
            any_recoverable |= recoverable
            lines.append(f"• {n:,} × {html.escape(text, quote=False)}")
    if any_recoverable:
        lines.append("\nTranslations held back by a send limit stay readable for 15 minutes: readers can open "
                     "/recent in the bot's private chat. Send limits protect the bot from Telegram bans; "
                     "frequent notices mean a group is very busy.")
    return "\n".join(lines)


CAUSES = {"group": "group messages", "reply_context": "quoted replies", "languages_batch": "batched languages",
          "media": "media", "ocr": "text in media", "inline": "inline", "private": "private chat", "other": "other"}
EXTRA = {"hedge": "second try on a slow answer", "retry": "retry on the other model", "reserve": "reserve model"}


def gemini_requests_line(requests: Mapping[str, int]) -> str:
    """Where Gemini's daily requests go, largest first (counts only)."""
    total = sum(requests.values())
    if not total:
        return ""
    by_cause: dict[str, int] = {}
    extra: dict[str, int] = {}
    for key, n in requests.items():
        cause, _, sent_as = key.rpartition(".")
        by_cause[cause] = by_cause.get(cause, 0) + n
        if sent_as != "first":
            extra[sent_as] = extra.get(sent_as, 0) + n
    parts = ", ".join(f"{CAUSES.get(c, c)} {pct(n, total)}" for c, n in sorted(by_cause.items(), key=lambda x: -x[1]))
    line = f"{total:,} requests: {parts}"
    if extra:
        line += " (incl. " + ", ".join(f"{EXTRA.get(k, k)} {pct(v, total)}" for k, v in extra.items()) + ")"
    return line


# -- server load ---------------------------------------------------------------------------------------

CPU_BUSY, MEMORY_BUSY = 50.0, 10.0  # % of the last minute spent waiting for CPU / fully stalled on memory


def host_pressure(pressure: Path = Path("/proc/pressure"), window: str = "avg60") -> dict[str, float]:
    """Linux PSI averaged over `window` (avg10/avg60/avg300): {"cpu": % waiting for CPU, "memory": % fully
    stalled}. Empty off Linux."""
    out: dict[str, float] = {}
    for resource, kind in (("cpu", "some"), ("memory", "full")):
        try:
            for line in (pressure / resource).read_text(encoding="ascii").splitlines():
                if line.startswith(kind + " "):
                    fields = dict(field.split("=", 1) for field in line.split()[1:])
                    out[resource] = float(fields[window])
        except (OSError, KeyError, ValueError):
            continue
    return out


def is_busy(p: Mapping[str, float]) -> bool:
    return p.get("cpu", 0.0) >= CPU_BUSY or p.get("memory", 0.0) >= MEMORY_BUSY


def load_notice(p: Mapping[str, float], dropped: int, span: str = "the last 5 minutes") -> str:
    parts = []
    if "cpu" in p:
        parts.append(f"tasks waited for the CPU {p['cpu']:.0f}% of {span}")
    if "memory" in p:
        parts.append(f"memory stalls {p['memory']:.0f}%")
    what = "; ".join(parts) or "the server reported sustained load"
    effect = (f"{dropped:,} translation request{'s' if dropped != 1 else ''} could not be queued and were skipped."
              if dropped else "Nothing was dropped; translations may arrive more slowly.")
    return (f"⏳ <b>Server under sustained load</b>\n{what[0].upper() + what[1:]}.\n{effect}\n"
            "If this repeats, check other programs on the server or reduce TEXT_WORKERS/MEDIA_WORKERS. /status")


# -- /status -------------------------------------------------------------------------------------------

@dataclass(slots=True)
class StatusInputs:
    snapshot: Mapping[str, object]
    guard_blocked: int
    gemini_quota: Mapping[str, Mapping[str, int]] | None = None  # model -> rpd_remaining / rpd_used
    gemini_text_models: tuple[str, ...] = ()
    gemini_reset_s: int | None = None
    gemini_hedged: int = 0
    deepl_chars: tuple[int, int] | None = None  # (used, limit) this month
    queues: tuple[int, int] | None = None  # (text, media) waiting now
    pressure: Mapping[str, float] | None = None
    digest_minutes: int = 30
    gemini_requests: Mapping[str, int] | None = None  # "<cause>.<first|hedge|retry|reserve>" -> requests sent


def render_status(i: StatusInputs) -> str:
    c = i.snapshot.get("counters", {})
    lat = i.snapshot.get("latency_ms", {})
    assert isinstance(c, dict) and isinstance(lat, dict)

    def n(key: str) -> int:
        return int(c.get(key, 0))

    def total(prefix: str) -> int:
        return sum(int(v) for k, v in c.items() if k.startswith(prefix))

    attention: list[str] = []
    out = [f"📊 <b>Bot status</b> · running for {duration(float(str(i.snapshot.get('uptime_s', 0))))}"]

    # Health
    out.append("✅ Nothing was posted publicly in any group" if not i.guard_blocked else
               f"🛑 {i.guard_blocked} public message(s) were blocked by the safety guard")
    if i.guard_blocked:
        attention.append("The safety guard blocked public output. Check the logs.")

    # Messages
    delivered, dm = n("delivered.ephemeral"), n("delivered.dm_fallback")
    hits, misses = n("cache_hit"), n("cache_miss")
    out += ["", "💬 <b>Messages</b>",
            f"{n('updates.message'):,} group messages · {delivered:,} private translations delivered"
            + (f" (+{dm:,} by private chat backup)" if dm else ""),
            f"Already in the reader's language: {n('skip.already_target'):,} skipped",
            f"Reused from cache: {pct(hits, hits + misses)} ({hits:,} of {hits + misses:,})"]
    missed = {"untranslated": "translation failed", "timed_out": "took too long", "error": "bot error",
              "no_result": "media with nothing readable"}
    lost = {k: n(f"message.{k}") for k in missed if n(f"message.{k}")}
    if lost:
        nobody = sum(v for k, v in lost.items() if k != "no_result")
        out.append("⚠️ Not translated for anyone: " + ", ".join(f"{v:,} × {missed[k]}" for k, v in lost.items()))
        if nobody and n("updates.message") and nobody / n("updates.message") >= 0.02:
            attention.append(f"{pct(nobody, n('updates.message'))} of group messages reached no reader "
                             f"({', '.join(missed[k] for k in lost if k != 'no_result')}).")
    if n("message.partly_untranslated"):
        out.append(f"Translated for some reading languages only: {n('message.partly_untranslated'):,}")
    if n("private.translated") or n("private.nothing"):
        out.append(f"Private chat: {n('private.translated'):,} translated · {n('private.nothing'):,} nothing to translate")

    # Translation services
    out += ["", "🌐 <b>Translation services</b>"]
    if i.gemini_quota is not None:
        models = [m for m in i.gemini_text_models if m in i.gemini_quota]
        left = sum(i.gemini_quota[m]["rpd_remaining"] for m in models)
        reset = f" · resets in {duration(i.gemini_reset_s)}" if i.gemini_reset_s is not None else ""
        calls = int((lat.get("latency.gemini") or {}).get("n", 0))
        if models and left <= 0:
            out.append(f"Gemini: ⛔ free daily quota used up{reset}")
            attention.append("Gemini's free quota is used up: slang, romanized chat and media may go "
                             f"untranslated{reset.replace(' · ', ' until it ')}. Standard text still uses DeepL.")
        else:
            out.append(f"Gemini: ✅ available{reset}")
        detail = [f"{calls:,} calls"]
        if t := timing(lat.get("latency.gemini")):
            detail.append(t)
        if i.gemini_hedged:
            detail.append(f"{i.gemini_hedged:,} slow calls retried on the backup model")
        if n("prefetch.calls"):
            detail.append(f"{n('prefetch.calls'):,} batched requests covered {n('prefetch.cached'):,} translations")
        out.append("   " + " · ".join(detail))
        if line := gemini_requests_line(i.gemini_requests or {}):
            out.append("   " + line)
    if i.deepl_chars:
        used, limit = i.deepl_chars
        line = f"DeepL: {used:,} of {limit:,} characters this month ({pct(used, limit)})"
        if t := timing(lat.get("latency.deepl")):
            line += f" · {t}"
        out.append(line)
        if limit and used / limit >= 0.9:
            attention.append(f"DeepL has used {pct(used, limit)} of its free monthly characters.")
    if n("fallback"):
        out.append(f"Switched to the other service: {n('fallback'):,} times")
    if n("validation_fail"):
        out.append(f"Translations rejected by quality checks (and retried): {n('validation_fail'):,}")
    errors = {k.split(".")[-1]: int(v) for k, v in c.items() if k.startswith("provider_error.")}
    real_errors = {k: v for k, v in errors.items() if k not in ("quota", "rate_limited")}
    if real_errors:
        out.append("Service errors: " + ", ".join(f"{k.replace('_', ' ')} × {v:,}" for k, v in sorted(real_errors.items())))

    # Delivery
    out += ["", "📨 <b>Delivery</b>"]
    failed = {k.removeprefix("delivery_fail.ephemeral."): int(v) for k, v in c.items()
              if k.startswith("delivery_fail.ephemeral.")}
    held = sum(v for k, v in failed.items() if reason_text(k)[1])
    other = sum(failed.values()) - held
    if t := timing(lat.get("delivery_ms")):
        out.append(f"Time to reach the reader: {t}")
    if n("delivery.merged"):
        out.append(f"{n('delivery.merged'):,} translations sent together with another one for the same reader "
                   "(busy moments: fewer messages, same content)")
    if held:
        out.append(f"⚠️ {held:,} held back by send limits (readers can catch up in /recent)")
    slowdowns = n("delivery_retry_after") + failed.get("retry_after", 0) + failed.get("telegram cooldown", 0)
    if slowdowns:
        out.append(f"⚠️ Telegram asked the bot to slow down {slowdowns:,} times")
        attention.append("Telegram rate-limited the bot. If this keeps happening, lower EPHEMERAL_PER_CHAT_PER_MIN "
                         "or GLOBAL_SENDS_PER_S.")
    elif delivered:
        out.append("✅ Telegram never asked the bot to slow down")
    if other:
        out.append("❌ " + ", ".join(f"{v:,} × {reason_text(k)[0]}" for k, v in sorted(failed.items())
                                     if not reason_text(k)[1]))
    if not failed:
        out.append(f"✅ No failed deliveries out of {delivered:,}")
    elif delivered and sum(failed.values()) / (delivered + sum(failed.values())) >= 0.02:
        attention.append(f"{pct(sum(failed.values()), delivered + sum(failed.values()))} of private deliveries "
                         "failed. A very busy group is using up the bot's send budget, which keeps it under "
                         "Telegram's limits.")

    # Speed
    out += ["", "⏱ <b>Speed</b>"]
    if t := timing(lat.get("pipeline_text_ms")):
        out.append(f"Message → translation ready: {t}")
    if t := timing(lat.get("reader_wait_ms")):
        out.append(f"Message → reader sees it: {t}")
    qw = lat.get("queue_wait_ms.text") or {}
    if qw.get("n"):
        out.append(f"Waiting in queue: median {secs(qw['p50'])}, longest {secs(qw['max'])}")
    if i.queues is not None:
        out.append(f"Waiting now: {i.queues[0]} text · {i.queues[1]} media")
    shed = n("queue.text.shed") + n("queue.media.shed")
    if shed:
        out.append(f"⚠️ {shed:,} requests skipped because the queue was full")
        attention.append("Translation queues overflowed. The server may be too busy for the current traffic.")

    # Media
    media_lines = []
    for k in sorted(k for k in lat if k.startswith("pipeline_media_ms.")):
        p = lat[k]
        kind = k.split(".", 1)[1]
        media_lines.append(f"{MEDIA_KINDS.get(kind, kind.replace('_', ' '))}: {p['n']:,} "
                           f"(median {secs(p['p50'])})")
    skipped = total("media.rejected") + total("media.too_long") + total("media.error") + total("media.vision_error")
    if media_lines or skipped or n("media.vision") or n("media.no_text"):
        out += ["", "🖼 <b>Media</b>"]
        out += media_lines
        if n("media.no_text"):
            out.append(f"No text or speech found: {n('media.no_text'):,}")
        if skipped:
            out.append(f"Skipped (too long, timed out or failed): {skipped:,}")

    # Server
    if i.pressure:
        p = i.pressure
        state = "⚠️ busy" if is_busy(p) else "✅ normal"
        bits = []
        if "cpu" in p:
            bits.append(f"waiting for CPU {p['cpu']:.0f}%")
        if "memory" in p:
            bits.append(f"memory stalls {p['memory']:.0f}%")
        out += ["", f"🖥 <b>Server</b>: {state} ({', '.join(bits)}, last minute)"]
        if is_busy(p):
            attention.append("The server is overloaded right now. Translations may be slow.")

    sold = {k[9:]: int(v) for k, v in c.items() if k.startswith("payments.")}
    if sold:
        out += ["", "⭐ <b>Stars sales</b>: " + ", ".join(f"{k} × {v}" for k, v in sorted(sold.items()))]

    out += ["", "<b>Needs attention</b>"] + [f"• {a}" for a in attention] if attention else ["", "✅ Nothing needs attention"]
    out.append("\n<i>Counts are since the last restart.</i>")
    return "\n".join(out)
