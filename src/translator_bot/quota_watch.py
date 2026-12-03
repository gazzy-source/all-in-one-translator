"""Tell bot owners before free provider quota runs out, once per quota period, instead of failing silently."""

from __future__ import annotations

import time
from collections import deque
from typing import Protocol

from translator_bot.resilience import pacific_today, seconds_until_pacific_midnight

LOW = 0.10  # warn when 10% or less is left
PACE_WINDOW_S = 3600.0  # the pace is the last hour's requests...
PACE_MIN_S = 1800.0  # ...measured over at least 30 minutes
PACE_MARGIN_S = 3600.0  # warn only when the quota would run out at least an hour before it resets


class _GeminiQuota(Protocol):
    fast_model: str
    fallback_model: str | None
    reserve_model: str | None

    def quota_snapshot(self) -> dict[str, dict[str, int]]: ...


class _DeepLUsage(Protocol):
    char_count: int | None
    local_chars: int
    char_limit: int | None


def _gemini(g: _GeminiQuota, has_deepl: bool) -> tuple[str, str] | None:
    snap = g.quota_snapshot()
    text_models = [m for m in dict.fromkeys((g.fast_model, g.fallback_model, g.reserve_model)) if m and m in snap]
    if not text_models:
        return None
    left = sum(snap[m]["rpd_remaining"] for m in text_models)
    total = left + sum(snap[m]["rpd_used"] for m in text_models)
    day = pacific_today()
    if left <= 0:
        return (f"gemini-out:{day}", "⚠️ Gemini's free daily quota is used up. Slang, romanized chat and media may "
                "go untranslated until it resets at midnight Pacific time"
                + ("; DeepL still handles standard text." if has_deepl else ". No other provider is configured.")
                + " Check /status.")
    if total and left / total <= LOW:
        return (f"gemini-low:{day}", f"⚠️ Gemini's free daily quota is almost used up ({left} of {total} requests "
                "left). It resets at midnight Pacific time. Check /status.")
    return None


def _text_usage(g: _GeminiQuota) -> tuple[int, int] | None:
    snap = g.quota_snapshot()
    text_models = [m for m in dict.fromkeys((g.fast_model, g.fallback_model, g.reserve_model)) if m and m in snap]
    if not text_models:
        return None
    left = sum(snap[m]["rpd_remaining"] for m in text_models)
    return left, left + sum(snap[m]["rpd_used"] for m in text_models)


def _duration(seconds: float) -> str:
    minutes = max(1, round(seconds / 600) * 10)  # to the nearest 10 minutes
    h, m = divmod(minutes, 60)
    return f"{h} h {m} min" if h and m else f"{h} h" if h else f"{m} min"


def _deepl(d: _DeepLUsage) -> tuple[str, str] | None:
    if not d.char_limit:
        return None
    used = (d.char_count or 0) + d.local_chars
    month = time.strftime("%Y-%m", time.gmtime())
    if used >= d.char_limit:
        return (f"deepl-out:{month}", "⚠️ DeepL's free monthly characters are used up. Standard text now depends "
                "on Gemini until DeepL's monthly reset. Check /status.")
    if (d.char_limit - used) / d.char_limit <= LOW:
        return (f"deepl-low:{month}", f"⚠️ DeepL's free monthly characters are almost used up ({used:,} of "
                f"{d.char_limit:,}). Check /status.")
    return None


class QuotaWatch:
    def __init__(self) -> None:
        self._sent: set[str] = set()
        self._samples: deque[tuple[float, str, int]] = deque()  # (monotonic, Pacific day, text requests left)

    def _pace(self, g: _GeminiQuota, now: float) -> tuple[str, str] | None:
        """Early warning: at the last hour's pace, the quota runs out well before it resets (owners can act -
        e.g. pause a busy group - instead of hearing only once translations have stopped)."""
        usage = _text_usage(g)
        if usage is None:
            return None
        left, total = usage
        day = pacific_today()
        self._samples.append((now, day, left))
        while self._samples and (now - self._samples[0][0] > PACE_WINDOW_S or self._samples[0][1] != day):
            self._samples.popleft()
        then, _, left_then = self._samples[0]
        if now - then < PACE_MIN_S or left <= 0 or not total or left / total <= LOW:
            return None  # too little history, or the out / almost-out notices already cover it
        per_s = (left_then - left) / (now - then)
        if per_s <= 0:
            return None
        runs_out, resets = left / per_s, seconds_until_pacific_midnight()
        if runs_out > resets - PACE_MARGIN_S:
            return None
        return (f"gemini-pace:{day}", f"📉 At the current pace Gemini's free daily quota runs out in about "
                f"{_duration(runs_out)} ({left:,} of {total:,} requests left, about {round(per_s * 3600):,} an "
                f"hour). It resets in {_duration(resets)}; after it runs out, slang, romanized chat and media may "
                "go untranslated. Check /status.")

    def pending(self, gemini: _GeminiQuota | None, deepl: _DeepLUsage | None, *,
                now: float | None = None) -> list[str]:
        """Notices not yet sent for the current quota period (each one at most once)."""
        out = []
        pace = self._pace(gemini, time.monotonic() if now is None else now) if gemini else None
        for found in (_gemini(gemini, deepl is not None) if gemini else None, pace,
                      _deepl(deepl) if deepl else None):
            if found and found[0] not in self._sent:
                self._sent.add(found[0])
                out.append(found[1])
        if len(self._sent) > 400:
            self._sent = set(list(self._sent)[-100:])
        return out

    def state(self) -> dict[str, tuple[str, int]]:
        """Latest period each notice kind was sent for ({"gemini-out": ("2026-12-03", 1)}), to survive restarts:
        before, every deploy after the quota ran out re-sent "Gemini's free daily quota is used up"."""
        latest: dict[str, str] = {}
        for key in self._sent:
            kind, _, period = key.partition(":")
            latest[kind] = max(latest.get(kind, period), period)
        return {kind: (period, 1) for kind, period in latest.items()}

    def restore(self, saved: dict[str, tuple[str, int]]) -> None:
        self._sent.update(f"{kind}:{period}" for kind, (period, _) in saved.items())
