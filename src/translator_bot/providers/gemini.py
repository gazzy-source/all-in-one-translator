"""Google Gemini adapter (REST `generateContent`, structured JSON output, vision).

Uses raw httpx (no SDK) to keep dependencies small. Two model tiers: `fast` (flash-lite) and `quality`.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import copy
import json
import logging
import time
from typing import Any

import httpx

from translator_bot.languages import lang_name
from translator_bot.prompts import (
    TRANSLATE_MULTI_SYSTEM,
    TRANSLATE_SYSTEM,
    TRANSLATION_MULTI_SCHEMA,
    TRANSLATION_SCHEMA,
    VISION_SCHEMA,
    VISION_SYSTEM,
    translation_multi_payload,
    translation_user_payload,
    vision_user_text,
)
from translator_bot.providers.base import (
    REQUEST_PURPOSE,
    ErrorKind,
    ProviderError,
    TranslationJob,
    TranslationResult,
    VisionResult,
)
from translator_bot.resilience import DailyQuota, SlidingWindowLimiter, pacific_today, seconds_until_pacific_midnight

log = logging.getLogger(__name__)

_SAFETY = [
    {"category": c, "threshold": "BLOCK_ONLY_HIGH"}
    for c in ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH", "HARM_CATEGORY_SEXUALLY_EXPLICIT",
              "HARM_CATEGORY_DANGEROUS_CONTENT")
]
_BLOCK_FINISH = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY",
                 "IMAGE_PROHIBITED_CONTENT"}


def _parse_duration(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(s.rstrip("s"))
    except ValueError:
        return None



async def _first_success(tasks: dict[asyncio.Future[dict[str, Any]], str]) -> tuple[str, dict[str, Any]]:
    """First task to succeed wins (the other is cancelled); if all fail, the first error is raised."""
    pending = set(tasks)
    first_err: BaseException | None = None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                exc = t.exception()
                if exc is None:
                    return tasks[t], t.result()
                first_err = first_err or exc
        assert first_err is not None
        raise first_err
    finally:
        for t in pending:
            t.cancel()

class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        fast_model: str,
        quality_model: str,
        vision_model: str,
        fallback_model: str | None = None,
        reserve_model: str | None = None,
        fast_thinking: str = "MINIMAL",
        quality_thinking: str = "LOW",
        rpm: int = 10,
        rpd: int = 1000,
        store: bool = False,
        hedge_s: float = 2.5,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._key = api_key
        self.fast_model, self.quality_model, self.vision_model = fast_model, quality_model, vision_model
        self.fallback_model = fallback_model if fallback_model and fallback_model != fast_model else None
        # Separate free-tier capacity used only once both text models are out of quota or rate-limited.
        self.reserve_model = reserve_model if reserve_model and reserve_model not in {
            fast_model, quality_model, self.fallback_model} else None
        self.fast_thinking, self.quality_thinking = fast_thinking, quality_thinking
        self._base = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=5.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._store = store
        self.hedge_s = hedge_s  # 0 = off
        self.hedged = 0  # requests that also asked the other model (observability)
        self.hedges_skipped = 0  # second tries not sent because the day's quota couldn't afford them
        # How long answers normally take, per request kind: a second try is only for answers slower than usual.
        # A 4-language batch writes ~4x the output of one message, so a fixed 2.5 s sent nearly every batch twice
        # (live 2026-12-03: languages_batch first 3 / hedge 3).
        self._latency: dict[str, collections.deque[float]] = collections.defaultdict(
            lambda: collections.deque(maxlen=200))
        # requests actually sent, by "<purpose>.<sent_as>" (sent_as: first | hedge | retry | reserve)
        self.requests: collections.Counter[str] = collections.Counter()
        # the same split for the current Pacific day only, persisted so a restart can't erase a day's evidence
        self.requests_day = pacific_today()
        self.requests_today: collections.Counter[str] = collections.Counter()
        models = {fast_model, quality_model, vision_model} | {m for m in (self.fallback_model, self.reserve_model) if m}
        self._rpm = {m: SlidingWindowLimiter(rpm, 60.0) for m in models}
        self._rpd = {m: DailyQuota(rpd, day_fn=pacific_today) for m in models}  # Google resets at Pacific midnight
        # Feature support learned at runtime (some models reject thinkingConfig levels / store).
        self._no_thinking: set[str] = set()
        self._send_store = True

    # -- capability ------------------------------------------------------------------------------
    def supports(self, source: str | None, target: str) -> bool:
        return True  # broad coverage; unknown pairs are attempted

    def available(self, model: str) -> bool:
        return self._rpd[model].remaining() > 0 and self._rpm[model].wait_time() == 0

    def usage_state(self) -> dict[str, tuple[str, int]]:
        """{model: (Pacific day, requests counted)}: persisted so a restart doesn't forget today's usage."""
        for q in self._rpd.values():
            q.remaining()  # rolls a counter over to the new day first
        return {m: (q.day, q.used) for m, q in self._rpd.items()}

    def restore_usage(self, saved: dict[str, tuple[str, int]]) -> None:
        """Take over today's counts after a restart. Counts from an earlier day are ignored (quota reset)."""
        for model, (day, used) in saved.items():
            q = self._rpd.get(model)
            if q is None:
                continue
            q.remaining()  # rolls the counter over to today before comparing days
            if day == q.day:
                q.used = max(q.used, min(used, q.limit))

    def split_state(self) -> dict[str, tuple[str, int]]:
        """{"<day> <cause>": (day, requests)} for today's requests by cause and attempt (counts only)."""
        return {f"{self.requests_day} {cause}": (self.requests_day, n) for cause, n in self.requests_today.items()}

    def restore_split(self, saved: dict[str, tuple[str, int]]) -> None:
        """Continue today's split after a restart; earlier days stay in storage only."""
        if (day := pacific_today()) != self.requests_day:
            self.requests_day, self.requests_today = day, collections.Counter()
        for key, (saved_day, n) in saved.items():
            if saved_day == self.requests_day:
                cause = key.partition(" ")[2]
                self.requests_today[cause] = max(self.requests_today[cause], n)

    def quota_snapshot(self) -> dict[str, dict[str, int]]:
        return {m: {"rpd_remaining": q.remaining(), "rpd_used": q.used} for m, q in self._rpd.items()}

    # -- core request ----------------------------------------------------------------------------
    async def _generate(self, model: str, body: dict[str, Any], timeout: float, max_wait: float,
                        hedge_s: float | None = None, reserve_ok: bool = True) -> tuple[str, dict[str, Any]]:
        """Like `_generate_pair`, then the reserve model when both text models lack free capacity.

        The reserve is never hedged against or used for bad requests, so a healthy Flash tier keeps every request.
        """
        reserve = self.reserve_model if reserve_ok else None
        if reserve is None:
            return await self._generate_pair(model, body, timeout, max_wait, hedge_s)
        alt = self.fallback_model if model != self.fallback_model else self.quality_model
        if not any(self.available(m) for m in {model, alt} if m) and self.available(reserve):
            return reserve, await self._generate_one(reserve, copy.deepcopy(body), timeout, max_wait,
                                                     sent_as="reserve")
        t0 = time.monotonic()
        try:
            return await self._generate_pair(model, body, timeout, max_wait, hedge_s)
        except ProviderError as err:
            remaining = timeout - (time.monotonic() - t0)
            if err.kind not in (ErrorKind.QUOTA, ErrorKind.RATE_LIMITED) or remaining < 2.0:
                raise
            return reserve, await self._generate_one(reserve, copy.deepcopy(body), remaining,
                                                     max_wait=min(1.0, remaining / 3), sent_as="reserve")

    async def _generate_pair(self, model: str, body: dict[str, Any], timeout: float, max_wait: float,
                             hedge_s: float | None = None) -> tuple[str, dict[str, Any]]:
        """Call `model` and return (model that answered, response).

        Speed, using the other model (separate free-tier capacity) as the fallback:
        * no free RPM slot on `model` right now but one on the other: use the other at once (was: wait up to 8 s);
        * hedging: no answer after `hedge_s` -> also ask the other model, first good answer wins (benchmarks
          2026-11-22: Gemini p50 1.6 s but p90 7.4 s, p95 10.4 s - the tail is provider stalls);
        * overload / quota / timeout errors fail over to the other model while time remains.
        """
        alt: str | None = self.fallback_model if model != self.fallback_model else self.quality_model
        if alt == model:
            alt = None
        if alt is not None and not self.available(model) and self.available(alt):
            model, alt = alt, model
        hedge = self._hedge_delay(self.hedge_s if hedge_s is None else hedge_s)
        t0 = time.monotonic()
        primary = asyncio.ensure_future(self._generate_one(model, copy.deepcopy(body), timeout, max_wait))
        try:
            if alt is not None and 0 < hedge < timeout - 1.0:
                done, _ = await asyncio.wait({primary}, timeout=hedge)
                if not done and self.available(alt) and not self._hedge_affordable(alt):
                    self.hedges_skipped += 1
                elif not done and self.available(alt):
                    self.hedged += 1
                    second = asyncio.ensure_future(
                        self._generate_one(alt, copy.deepcopy(body), timeout - (time.monotonic() - t0), 0.0,
                                           sent_as="hedge"))
                    return await _first_success({primary: model, second: alt})
            try:
                return model, await primary
            except ProviderError as err:
                retry = (err.kind is ErrorKind.TRANSIENT and err.status in (500, 503)) or err.kind in (
                    ErrorKind.RATE_LIMITED, ErrorKind.QUOTA, ErrorKind.TIMEOUT)
                remaining = timeout - (time.monotonic() - t0)
                if alt is None or not retry or remaining < 2.0:
                    raise
                return alt, await self._generate_one(alt, copy.deepcopy(body), remaining,
                                                     max_wait=min(1.0, remaining / 3), sent_as="retry")
        finally:
            if not primary.done():
                primary.cancel()

    def _hedge_delay(self, base: float) -> float:
        """Wait at least `base`, and at least as long as 3 in 4 recent first answers of this kind took."""
        seen = self._latency.get(REQUEST_PURPOSE.get())
        if base <= 0 or not seen or len(seen) < 20:
            return base
        return max(base, sorted(seen)[int(len(seen) * 0.75)])

    def _hedge_affordable(self, alt: str) -> bool:
        """A second try spends quota to save seconds: only while the other model's daily quota is on pace to last
        until it resets (share left >= share of the Pacific day left). Behind pace, the request a reader may
        later need matters more than a faster answer now."""
        q = self._rpd[alt]
        left = q.remaining()
        return bool(q.limit) and left / q.limit >= seconds_until_pacific_midnight() / 86400

    async def _generate_one(self, model: str, body: dict[str, Any], timeout: float,
                            max_wait: float, sent_as: str = "first") -> dict[str, Any]:
        if self._rpd[model].remaining() <= 0:
            raise ProviderError(ErrorKind.QUOTA, self.name, f"local daily cap reached for {model}")
        if not await self._rpm[model].acquire(max_wait=max_wait):
            raise ProviderError(ErrorKind.RATE_LIMITED, self.name, f"local RPM cap for {model}",
                                retry_after=self._rpm[model].wait_time())
        self._rpd[model].consume()
        cause = f"{REQUEST_PURPOSE.get()}.{sent_as}"
        self.requests[cause] += 1
        if (day := pacific_today()) != self.requests_day:
            self.requests_day, self.requests_today = day, collections.Counter()
        self.requests_today[cause] += 1
        gen = body.setdefault("generationConfig", {})
        if model in self._no_thinking:
            gen.pop("thinkingConfig", None)
        if self._send_store:
            body["store"] = self._store
        url = f"{self._base}/models/{model}:generateContent"
        started = time.monotonic()
        for attempt in range(2):  # second attempt only after stripping an unsupported field
            try:
                resp = await self._client.post(url, json=body, timeout=timeout,
                                               headers={"x-goog-api-key": self._key})
            except httpx.TimeoutException:
                raise ProviderError(ErrorKind.TIMEOUT, self.name, f"timeout after {timeout:.1f}s") from None
            except httpx.HTTPError as exc:
                raise ProviderError(ErrorKind.TRANSIENT, self.name, type(exc).__name__) from None
            if resp.status_code == 200:
                try:
                    data: dict[str, Any] = resp.json()
                except ValueError:  # e.g. an HTML page from a proxy/gateway with status 200
                    raise ProviderError(ErrorKind.TRANSIENT, self.name, "non-JSON 200 response") from None
                if not isinstance(data, dict):
                    raise ProviderError(ErrorKind.INVALID_OUTPUT, self.name, "unexpected JSON shape")
                if sent_as == "first":
                    self._latency[REQUEST_PURPOSE.get()].append(time.monotonic() - started)
                return data
            err = self._classify(resp, model)
            if attempt == 0 and err.kind is ErrorKind.BAD_REQUEST:
                msg = str(err.extra.get("message", "")).lower()
                if "thinking" in msg and "thinkingConfig" in gen:
                    self._no_thinking.add(model)
                    gen.pop("thinkingConfig", None)
                    continue
                if "store" in msg and "store" in body:
                    self._send_store = False
                    body.pop("store", None)
                    continue
            raise err
        raise ProviderError(ErrorKind.BAD_REQUEST, self.name, "request rejected")

    def _classify(self, resp: httpx.Response, model: str) -> ProviderError:
        status = resp.status_code
        try:
            err = resp.json().get("error", {})
        except (ValueError, AttributeError):
            err = {}
        message = str(err.get("message", ""))[:300]
        gstatus = str(err.get("status", ""))
        details = err.get("details", []) or []
        retry_after: float | None = None
        per_day = False
        day_limit: int | None = None
        reason = ""
        for d in details:
            if not isinstance(d, dict):
                continue
            t = str(d.get("@type", ""))
            if t.endswith("RetryInfo"):
                retry_after = _parse_duration(d.get("retryDelay"))
            elif t.endswith("QuotaFailure"):
                for v in d.get("violations", []) or []:
                    quota_id = str(v.get("quotaId", ""))
                    if "PerDay" in quota_id or "per_day" in quota_id.lower():
                        per_day = True
                        value = str(v.get("quotaValue", ""))
                        # only a request count is a daily request limit (not e.g. a per-day token quota)
                        if "Request" in quota_id and value.isdigit() and int(value) > 0:
                            day_limit = min(int(value), day_limit or int(value))
            elif t.endswith("ErrorInfo"):
                reason = str(d.get("reason", ""))
        # message text may echo request data; keep only a safe, short summary in `detail`
        detail = f"{gstatus or status} {reason}".strip()
        extra: dict[str, object] = {"message": message}
        if status == 429:
            if per_day:
                q = self._rpd[model]
                if day_limit is not None and day_limit < q.limit:
                    # Google's real per-day limit is lower than configured (free tier reported 500 on 2026-12-05):
                    # use it so owner notices, pacing and hedge budgets reflect what is actually left.
                    log.warning("gemini daily limit lower than configured",
                                extra={"model": model, "configured": q.limit, "limit": day_limit})
                    q.limit = day_limit
                q.exhaust()
                return ProviderError(ErrorKind.QUOTA, self.name, detail, retry_after, status, extra)
            return ProviderError(ErrorKind.RATE_LIMITED, self.name, detail, retry_after or 20.0, status, extra)
        if status in (401, 403) or reason in ("API_KEY_INVALID", "API_KEY_SERVICE_BLOCKED"):
            return ProviderError(ErrorKind.AUTH, self.name, detail, None, status, extra)
        if status in (400, 404, 413, 422):
            if "location is not supported" in message.lower():
                return ProviderError(ErrorKind.AUTH, self.name, "region not supported", None, status, extra)
            return ProviderError(ErrorKind.BAD_REQUEST, self.name, detail, None, status, extra)
        if status == 504:
            return ProviderError(ErrorKind.TIMEOUT, self.name, detail, None, status, extra)
        return ProviderError(ErrorKind.TRANSIENT, self.name, detail, retry_after, status, extra)

    @staticmethod
    def _extract_json(data: dict[str, Any], provider: str) -> tuple[dict[str, Any], int, int]:
        fb = data.get("promptFeedback") or {}
        if fb.get("blockReason"):
            raise ProviderError(ErrorKind.BLOCKED, provider, f"prompt blocked: {fb.get('blockReason')}")
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError(ErrorKind.INVALID_OUTPUT, provider, "no candidates")
        cand = cands[0]
        finish = str(cand.get("finishReason", ""))
        if finish in _BLOCK_FINISH:
            raise ProviderError(ErrorKind.BLOCKED, provider, f"finish={finish}")
        parts = (cand.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        if finish == "MAX_TOKENS":
            raise ProviderError(ErrorKind.INVALID_OUTPUT, provider, "truncated (MAX_TOKENS)")
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            raise ProviderError(ErrorKind.INVALID_OUTPUT, provider, "non-JSON output") from None
        if not isinstance(obj, dict):
            raise ProviderError(ErrorKind.INVALID_OUTPUT, provider, "JSON is not an object")
        usage = data.get("usageMetadata") or {}
        out_tokens = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
        return obj, int(usage.get("promptTokenCount", 0)), out_tokens

    # -- translation -----------------------------------------------------------------------------
    async def translate(self, job: TranslationJob, *, quality: bool, timeout: float) -> TranslationResult:
        model = self.quality_model if quality else self.fast_model
        est_tokens = max(256, int(len(job.text) * 1.5))
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": TRANSLATE_SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": translation_user_payload(job)}]}],
            "safetySettings": _SAFETY,
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": TRANSLATION_SCHEMA,
                "maxOutputTokens": min(8192, est_tokens + 1536),
                "temperature": 0.2,
                "thinkingConfig": {"thinkingLevel": self.quality_thinking if quality else self.fast_thinking},
            },
        }
        t0 = time.perf_counter()
        # Wait for a free-tier RPM slot: briefly on the inline path (short timeout), longer for groups.
        used, data = await self._generate(model, body, timeout, max_wait=max(0.3, min(8.0, timeout - 4.0)))
        obj, tin, tout = self._extract_json(data, self.name)
        try:
            needs = bool(obj["needs_translation"])
            translation = str(obj.get("translation") or "").strip()
            src = str(obj.get("source_language") or "").strip().lower() or None
            conf = float(obj.get("confidence", 0.0))
        except (KeyError, TypeError, ValueError):
            raise ProviderError(ErrorKind.INVALID_OUTPUT, self.name, "schema mismatch") from None
        if src in ("und", "unknown", ""):
            src = None
        return TranslationResult(
            needs_translation=needs and bool(translation), translation=translation, source_lang=src,
            confidence=max(0.0, min(1.0, conf)), provider=self.name, model=used,
            latency_ms=(time.perf_counter() - t0) * 1000, input_tokens=tin, output_tokens=tout,
        )

    async def translate_many(self, job: TranslationJob, targets: list[str], *, quality: bool,
                             timeout: float) -> dict[str, TranslationResult]:
        """One request translates the same message into several targets (one free-tier request instead of N).

        Returns only the targets the model answered; callers validate each result and translate the rest alone.
        """
        model = self.quality_model if quality else self.fast_model
        est_tokens = max(256, int(len(job.text) * 1.5)) * len(targets)
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": TRANSLATE_MULTI_SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": translation_multi_payload(job, targets)}]}],
            "safetySettings": _SAFETY,
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": TRANSLATION_MULTI_SCHEMA,
                "maxOutputTokens": min(8192, est_tokens + 1536),
                "temperature": 0.2,
                "thinkingConfig": {"thinkingLevel": self.quality_thinking if quality else self.fast_thinking},
            },
        }
        t0 = time.perf_counter()
        used, data = await self._generate(model, body, timeout, max_wait=max(0.3, min(8.0, timeout - 4.0)))
        obj, tin, tout = self._extract_json(data, self.name)
        try:
            src = str(obj.get("source_language") or "").strip().lower() or None
            conf = max(0.0, min(1.0, float(obj.get("confidence", 0.0))))
            entries = list(obj["translations"])
        except (KeyError, TypeError, ValueError):
            raise ProviderError(ErrorKind.INVALID_OUTPUT, self.name, "schema mismatch") from None
        if src in ("und", "unknown"):
            src = None
        wanted = {t.lower(): t for t in targets}
        latency = (time.perf_counter() - t0) * 1000
        out: dict[str, TranslationResult] = {}
        for e in entries:
            if not isinstance(e, dict):
                continue
            target = wanted.get(str(e.get("language", "")).strip().lower())
            if target is None or target in out:
                continue  # unknown or duplicated language: that target is translated on its own
            text = str(e.get("translation") or "").strip()
            out[target] = TranslationResult(
                needs_translation=bool(e.get("needs_translation")) and bool(text), translation=text,
                source_lang=src, confidence=conf, provider=self.name, model=used, latency_ms=latency,
                # usage is shared by the request; attribute it once
                input_tokens=tin if not out else 0, output_tokens=tout if not out else 0)
        return out

    # -- vision ----------------------------------------------------------------------------------
    async def read_images(self, images: list[bytes], targets: list[str], *, animated: bool,
                          caption_hint: str | None, timeout: float, audio: bytes | None = None,
                          audio_mime: str | None = None) -> VisionResult:
        """One call reads text (and speech, if audio is attached) and translates into ALL targets."""
        model = self.vision_model
        parts: list[dict[str, Any]] = [
            {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(img).decode("ascii")}}
            for img in images
        ]
        if audio:
            parts.append({"inline_data": {"mime_type": audio_mime or "audio/ogg",
                                          "data": base64.b64encode(audio).decode("ascii")}})
        parts.append({"text": vision_user_text(targets, animated=animated, frames=len(images),
                                               caption_hint=caption_hint, audio=bool(audio))})
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": VISION_SYSTEM}]},
            "contents": [{"role": "user", "parts": parts}],
            "safetySettings": _SAFETY,
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": VISION_SCHEMA,
                "maxOutputTokens": 4096 if audio else 2048,
                "temperature": 0.1,
                "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                "mediaResolution": "MEDIA_RESOLUTION_LOW",
            },
        }
        t0 = time.perf_counter()
        # vision calls are slower (images/audio): hedge later
        token = REQUEST_PURPOSE.set("media")
        try:
            used, data = await self._generate(model, body, timeout, max_wait=3.0, hedge_s=self.hedge_s * 2,
                                              reserve_ok=False)  # reserve reading of images is unmeasured
        finally:
            REQUEST_PURPOSE.reset(token)
        obj, tin, tout = self._extract_json(data, self.name)
        try:
            src = str(obj.get("source_language") or "").strip().lower() or None
            wanted = {t.lower(): t for t in targets}
            translations: dict[str, str] = {}
            for item in obj.get("translations") or []:
                lang = str(item.get("language", "")).strip()
                # model may answer "Hindi (hi)", "hi" or "Hindi"
                code = lang.lower().split("(")[-1].rstrip(")").strip() if "(" in lang else lang.lower()
                key = wanted.get(code) or next((t for t in targets if lang_name(t).lower() == lang.lower()), None)
                text = str(item.get("translation") or "").strip()
                if key and text:
                    translations[key] = text
            return VisionResult(
                has_text=bool(obj["has_text"]), text=str(obj.get("text") or "").strip(),
                source_lang=None if src in ("und", "unknown") else src,
                translations=translations,
                confidence=max(0.0, min(1.0, float(obj.get("confidence", 0.0)))),
                provider=self.name, model=used, latency_ms=(time.perf_counter() - t0) * 1000,
                input_tokens=tin, output_tokens=tout,
            )
        except (KeyError, TypeError, ValueError):
            raise ProviderError(ErrorKind.INVALID_OUTPUT, self.name, "schema mismatch") from None

    # -- ops -------------------------------------------------------------------------------------
    async def health_check(self) -> bool:
        try:
            resp = await self._client.get(f"{self._base}/models/{self.fast_model}", timeout=5.0,
                                          headers={"x-goog-api-key": self._key})
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def list_models(self) -> list[str]:
        resp = await self._client.get(f"{self._base}/models", params={"pageSize": 200}, timeout=10.0,
                                      headers={"x-goog-api-key": self._key})
        if resp.status_code != 200:
            raise self._classify(resp, self.fast_model)
        return [str(m.get("name", "")).removeprefix("models/") for m in resp.json().get("models", [])]

    async def aclose(self) -> None:
        await self._client.aclose()
