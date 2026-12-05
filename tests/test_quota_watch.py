"""Owners hear about free quota running out once per quota period, before translations go quiet."""

from types import SimpleNamespace

import pytest

from translator_bot.quota_watch import QuotaWatch


def gemini(left: int, used: int, reserve: str | None = None) -> SimpleNamespace:
    snap = {"fast": {"rpd_remaining": left, "rpd_used": used}, "alt": {"rpd_remaining": 0, "rpd_used": 1000},
            "vision": {"rpd_remaining": 1000, "rpd_used": 0}}  # vision capacity doesn't help text
    return SimpleNamespace(fast_model="fast", fallback_model="alt", reserve_model=reserve,
                           quota_snapshot=lambda: snap)


def test_gemini_low_then_out_each_reported_once() -> None:
    w = QuotaWatch()
    assert w.pending(gemini(500, 500), None) == []
    low = w.pending(gemini(150, 850), None)
    assert len(low) == 1 and "150 of 2000" in low[0]
    assert w.pending(gemini(100, 900), None) == []  # already told today
    out = w.pending(gemini(0, 1000), None)
    assert len(out) == 1 and "used up" in out[0] and w.pending(gemini(0, 1000), None) == []


def test_deepl_monthly_budget_warnings() -> None:
    w = QuotaWatch()
    d = SimpleNamespace(char_count=850_000, local_chars=0, char_limit=1_000_000)
    assert w.pending(None, d) == []
    d.char_count = 910_000
    assert "910,000 of 1,000,000" in w.pending(None, d)[0]
    d.local_chars = 95_000
    assert "used up" in w.pending(None, d)[0]
    assert w.pending(None, SimpleNamespace(char_count=None, local_chars=0, char_limit=None)) == []


def test_gemini_out_notice_does_not_promise_deepl_when_absent() -> None:
    assert "DeepL still handles" not in QuotaWatch().pending(gemini(0, 1000), None)[0]
    d = SimpleNamespace(char_count=0, local_chars=0, char_limit=1_000_000)
    assert "DeepL still handles" in QuotaWatch().pending(gemini(0, 1000), d)[0]


def test_empty_optional_model_settings_mean_not_configured(tmp_path: object) -> None:
    from pathlib import Path

    from tests.test_e2e_group import make_settings

    s = make_settings(Path(str(tmp_path)), GEMINI_RESERVE_MODEL="", GEMINI_FALLBACK_MODEL=" ")
    assert s.gemini_reserve_model is None and s.gemini_fallback_model is None
    assert make_settings(Path(str(tmp_path)), GEMINI_RESERVE_MODEL="m").gemini_reserve_model == "m"


def test_a_restart_does_not_repeat_a_notice_already_sent_this_period() -> None:
    before = QuotaWatch()
    assert len(before.pending(gemini(0, 1000), None)) == 1
    after = QuotaWatch()  # new process
    after.restore(before.state())
    assert after.pending(gemini(0, 1000), None) == []
    assert set(before.state()) == {"gemini-out"}

def test_owner_is_warned_early_when_the_pace_would_use_up_the_quota_before_it_resets(
        monkeypatch: pytest.MonkeyPatch) -> None:
    import translator_bot.quota_watch as qw

    monkeypatch.setattr(qw, "seconds_until_pacific_midnight", lambda: 10 * 3600)
    w = QuotaWatch()
    assert w.pending(gemini(1800, 200), None, now=0.0) == []  # 2,000 text requests a day (fast + alt)
    assert w.pending(gemini(1700, 300), None, now=1200.0) == []  # under 30 minutes of history: no guess yet
    [early] = w.pending(gemini(1500, 500), None, now=3600.0)  # 300 an hour: 1,500 left lasts 5 h, reset in 10 h
    assert "runs out in about 5 h" in early and "300 an hour" in early and "resets in 10 h" in early
    assert w.pending(gemini(1400, 600), None, now=3900.0) == []  # once a day


def test_no_early_warning_when_the_quota_lasts_until_the_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    import translator_bot.quota_watch as qw

    monkeypatch.setattr(qw, "seconds_until_pacific_midnight", lambda: 4 * 3600)
    w = QuotaWatch()
    w.pending(gemini(1800, 200), None, now=0.0)
    assert w.pending(gemini(1500, 500), None, now=3600.0) == []  # 5 h of quota, resets in 4 h


async def test_low_notice_fires_on_learned_daily_limit() -> None:
    """With GEMINI_RPD=1000 but Google's real limit 500, the 90% notice must fire at 450, not at 900."""
    import httpx

    from translator_bot.providers.base import ProviderError, TranslationJob
    from translator_bot.providers.gemini import GeminiProvider

    body = {"error": {"status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaId": "GenerateContentInputTokensPerModelPerDay-FreeTier", "quotaValue": "250000"},
            {"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue": "500"}]}]}}
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(429, json=body)))
    g = GeminiProvider("k", fast_model="fast-m", quality_model="fast-m", vision_model="vis-m", client=client, rpd=1000)
    with pytest.raises(ProviderError):
        await g.translate(TranslationJob("hola", "en"), quality=False, timeout=5)
    q = g._rpd["fast-m"]
    assert q.limit == 500  # the token quota's 250000 is not a request count
    q.day, q.used = q.day_fn(), 450  # the next day, 90% of the real limit spent
    notices = QuotaWatch().pending(g, None)
    assert len(notices) == 1 and "50 of 500" in notices[0]
