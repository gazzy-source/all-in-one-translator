"""Owner reports: readable, accurate about what happened, and valid Telegram HTML."""

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from translator_bot.resilience import pacific_today, seconds_until_pacific_midnight
from translator_bot.status_report import (
    StatusInputs,
    digest_text,
    duration,
    host_pressure,
    is_busy,
    load_notice,
    render_status,
)

SNAP = {
    "uptime_s": 10877,
    "counters": {"updates.message": 247, "cache_hit": 439, "cache_miss": 441, "delivered.ephemeral": 6904,
                 "fallback": 220, "validation_fail": 15, "skip.already_target": 288,
                 "media.rejected._WorkerTimeout": 1, "delivery_fail.ephemeral.chat send limit": 2,
                 "delivery_fail.ephemeral.global send limit": 22, "provider_error.gemini.quota": 216,
                 "provider_error.gemini.timeout": 2, "prefetch.calls": 40, "prefetch.cached": 95},
    "latency_ms": {"latency.gemini": {"n": 110, "p50": 944.5, "p95": 2710.0, "max": 3694.5},
                   "delivery_ms": {"n": 512, "p50": 3712.8, "p95": 11331.1, "max": 13485.6},
                   "pipeline_text_ms": {"n": 227, "p50": 7606.8, "p95": 20498.8, "max": 34636.5},
                   "pipeline_media_ms.gif": {"n": 1, "p50": 42299.5, "p95": 42299.5, "max": 42299.5}},
}
OUT = {"gemini-3.1-flash-lite": {"rpd_remaining": 0, "rpd_used": 1000},
       "gemini-3.5-flash-lite": {"rpd_remaining": 0, "rpd_used": 1000}}
MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite")


def valid_html(text: str) -> None:
    ET.fromstring("<m>" + text + "</m>")


def test_status_explains_exhausted_quota_and_recoverable_failures() -> None:
    text = render_status(StatusInputs(SNAP, 0, OUT, MODELS, 20_160, 20, (300_204, 1_000_000), (0, 0),
                                      {"cpu": 3.0, "memory": 0.0}))
    valid_html(text)
    assert "running for 3 h 1 min" in text and "Nothing was posted publicly" in text
    assert "6,904 private translations delivered" in text and "50% (439 of 880)" in text
    assert "Gemini: ⛔ free daily quota used up · resets in 5 h 36 min" in text
    assert "300,204 of 1,000,000 characters this month (30%)" in text
    assert "24 held back by send limits (readers can catch up in /recent)" in text
    assert "40 batched requests covered 95 translations" in text and "GIFs: 1 (median 42.3 s)" in text
    assert "<b>Needs attention</b>" in text and "untranslated until it resets in 5 h 36 min" in text
    assert "quota ×" not in text  # quota/rate-limit counts are explained by the quota line, not listed as errors


def test_status_with_everything_fine_says_so() -> None:
    snap = {"uptime_s": 50, "counters": {"delivered.ephemeral": 3, "updates.message": 3}, "latency_ms": {}}
    left = {m: {"rpd_remaining": 900, "rpd_used": 100} for m in MODELS}
    text = render_status(StatusInputs(snap, 0, left, MODELS, 3_600, 0, None, (0, 0), {"cpu": 1.0}))
    valid_html(text)
    assert "Gemini: ✅ available" in text and "No failed deliveries out of 3" in text
    assert "Telegram never asked the bot to slow down" in text
    assert "✅ Nothing needs attention" in text and "Needs attention</b>" not in text


def test_status_flags_public_output_overload_and_dropped_requests() -> None:
    snap = {"uptime_s": 7200, "counters": {"queue.text.shed": 4, "delivered.ephemeral": 10,
                                           "delivery_fail.ephemeral.forbidden": 3}, "latency_ms": {}}
    text = render_status(StatusInputs(snap, 2, None, (), None, 0, (950_000, 1_000_000), None,
                                      {"cpu": 70.0, "memory": 1.0}))
    valid_html(text)
    assert "2 public message(s) were blocked" in text and "3 × reader blocked the bot" in text
    assert "4 requests skipped because the queue was full" in text and "⚠️ busy" in text
    assert "DeepL has used 95%" in text and text.count("• ") >= 4

def test_status_reports_merging_and_telegram_slowdowns() -> None:
    snap = {"uptime_s": 60, "counters": {"delivered.ephemeral": 50, "delivery.merged": 12, "delivery_retry_after": 2,
                                         "delivery_fail.ephemeral.telegram cooldown": 1}, "latency_ms": {}}
    text = render_status(StatusInputs(snap, 0))
    valid_html(text)
    assert "12 translations sent together" in text and "Telegram asked the bot to slow down 3 times" in text
    assert "lower EPHEMERAL_PER_CHAT_PER_MIN" in text


def test_digest_groups_by_chat_names_reasons_and_points_to_recent() -> None:
    text = digest_text({(-1, "ephemeral global send limit"): 22, (-1, "ephemeral chat send limit"): 2,
                        (-2, "ephemeral not_member"): 1}, {-1: "Meow <&> group", -2: "Other"}, 30)
    valid_html(text)
    assert text.startswith("⚠️ <b>25 private translations not delivered</b> (last 30 min)")
    assert "Meow &lt;&amp;&gt; group" in text and "22 × bot-wide send limit" in text
    assert text.index("Meow") < text.index("Other")  # busiest group first
    assert "/recent" in text and "reader is no longer in the group" in text
    only_left = digest_text({(-2, "ephemeral not_member"): 1}, {}, 60)
    assert "/recent" not in only_left and "1 private translation not delivered" in only_left


def test_load_notice_says_what_and_whether_anything_was_lost(tmp_path: Path) -> None:
    calm = load_notice({"cpu": 63.0, "memory": 2.0}, 0)
    valid_html(calm)
    assert "sustained load" in calm and "CPU 63% of the last 5 minutes" in calm and "Nothing was dropped" in calm
    assert "3 translation requests could not be queued" in load_notice({}, 3)
    (tmp_path / "cpu").write_text("some avg10=70.00 avg60=55.00 avg300=1.00 total=1\n", encoding="ascii")
    (tmp_path / "memory").write_text("full avg10=0.00 avg60=12.00 avg300=6.00 total=1\n", encoding="ascii")
    p = host_pressure(tmp_path)
    assert p == {"cpu": 55.0, "memory": 12.0} and is_busy(p)
    # Owner notices use the 5-minute average: a one-minute memory spike alone is not "sustained load".
    sustained = host_pressure(tmp_path, window="avg300")
    assert sustained == {"cpu": 1.0, "memory": 6.0} and not is_busy(sustained)
    assert host_pressure(tmp_path / "missing") == {}


def test_gemini_reset_countdown_and_durations() -> None:
    now = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)  # 06:00 Pacific (UTC-8)
    left = seconds_until_pacific_midnight(now)
    assert abs(left - 18 * 3600) <= 30
    assert pacific_today(datetime.fromtimestamp(now.timestamp() + left + 1, UTC)) != pacific_today(now)
    assert [duration(s) for s in (5, 600, 10_877, 200_000)] == ["5 s", "10 min", "3 h 1 min", "2 d 7 h"]


def test_status_says_how_many_messages_reached_nobody_and_why() -> None:
    snap = {"uptime_s": 600, "counters": {"updates.message": 100, "delivered.ephemeral": 300,
                                          "message.untranslated": 3, "message.timed_out": 2,
                                          "message.partly_untranslated": 1}, "latency_ms": {}}
    text = render_status(StatusInputs(snap, 0))
    valid_html(text)
    assert "Not translated for anyone: 3 × translation failed, 2 × took too long" in text
    assert "some reading languages only: 1" in text and "5% of group messages reached no reader" in text


def test_status_shows_where_gemini_requests_go() -> None:
    from translator_bot.status_report import gemini_requests_line

    line = gemini_requests_line({"group.first": 50, "reply_context.first": 30, "group.hedge": 10, "media.retry": 10})
    assert line.startswith("100 requests: group messages 60%, quoted replies 30%, media 10%")
    assert "second try on a slow answer 10%" in line and "retry on the other model 10%" in line
    assert gemini_requests_line({}) == ""
