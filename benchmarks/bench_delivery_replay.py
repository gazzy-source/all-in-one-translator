"""Replay real busy-group load through the real TelegramTransport + Deliverer and measure what readers get.

Input: anonymised windows exported from production (no IDs or text):
    [{"window": "...", "msgs": [[arrival_s, sender_index, [reader_index, ...]], ...]}, ...]

Model: messages arrive at their recorded second; four text workers (the production lane) each take a message,
spend --translate seconds translating it, then hand it to the deliverer exactly as the pipeline does. Production
send budgets are kept (360/group/min, 60/reader/min, 25/s); time is compressed by --speed.

Measured per (message, reader), inside the simulated Telegram at the moment the translation reaches the reader:
arrival -> visible latency. A translation that never reaches its reader (held back) counts as --held-as seconds
in the percentiles, so "fewer held back but slower" cannot look like a win.

    python benchmarks/bench_delivery_replay.py windows.json --speed 5
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from translator_bot.delivery import Deliverer, Delivery, TelegramTransport, drain_deliveries
from translator_bot.metrics import Metrics
from translator_bot.recipients import Recipient
from translator_bot.resilience import KeyedLimiter
from translator_bot.storage import Storage

CHAT = -100
_TAG = re.compile(r"⟦(\d+)⟧")


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(len(s) * p))], 1) if s else 0.0


async def replay(msgs: list[list[Any]], *, speed: float, latency: float, workers: int, translate_s: float,
                 held_as: float) -> dict[str, Any]:
    start = time.monotonic()
    arrival = {i: float(m[0]) for i, m in enumerate(msgs)}
    seen: dict[tuple[int, int], float] = {}  # (message, reader) -> latency in real seconds
    calls = 0

    def stamp(kw: dict[str, Any]) -> None:
        params = kw.get("ephemeral_message_parameters")
        reader = int(params.receiver_user_id if params is not None else kw["receiver_user_id"])
        now = (time.monotonic() - start) * speed
        for tag in _TAG.findall(kw.get("text", "")):
            seen.setdefault((int(tag), reader), now - arrival[int(tag)])

    async def send(**kw: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(latency / speed)
        stamp(kw)
        m = AsyncMock()
        m.ephemeral_message_id = calls
        return m

    async def edit(**kw: Any) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(latency / speed)
        stamp(kw)

    bot = AsyncMock()
    bot.send_message.side_effect = send
    bot.edit_ephemeral_message_text.side_effect = edit
    tr = TelegramTransport(bot, global_per_s=int(25 * speed))
    tr._per_chat = KeyedLimiter(360, 60.0 / speed)
    tr._per_reader = KeyedLimiter(60, 60.0 / speed)
    tr.max_wait_s = tr.max_wait_s / speed
    storage = Storage(":memory:")
    await storage.open()
    metrics = Metrics()
    dl = Deliverer(tr, storage, metrics)
    for attr in ("max_wait_s", "max_hold_s"):  # outbox bounds, when present, scale with time too
        if hasattr(dl, attr):
            setattr(dl, attr, getattr(dl, attr) / speed)
    slots = asyncio.Semaphore(workers)
    queue_peak = 0
    waiting = 0

    async def one(i: int, at: float, sender: int, readers: list[int]) -> None:
        nonlocal queue_peak, waiting
        await asyncio.sleep(max(0.0, start + at / speed - time.monotonic()))
        waiting += 1
        queue_peak = max(queue_peak, waiting)
        async with slots:
            waiting -= 1
            await asyncio.sleep(translate_s / speed)
            prev = i - 1 if i and msgs[i - 1][1] == sender else None
            d = Delivery(CHAT, "Group", None, [i + 1], f"S{sender}", "fa", "en", f"⟦{i}⟧ message",
                         sender_id=sender + 1, append_after=prev + 1 if prev is not None else None)
            await dl.deliver(d, [Recipient(1000 + r, "en", False, False, False) for r in readers])

    await asyncio.gather(*(one(i, float(at), int(s), rs) for i, (at, s, rs) in enumerate(msgs)))
    await drain_deliveries(120.0 / speed)
    await asyncio.sleep(0)
    wanted = {(i, 1000 + r) for i, (_, _, rs) in enumerate(msgs) for r in rs}
    got = [seen[k] for k in wanted if k in seen]
    held = len(wanted) - len(got)
    worst = got + [held_as] * held
    c = metrics.counters
    await storage.close()
    return {"translations": len(wanted), "held_back": held, "api_calls": calls,
            "p50_s": pct(worst, 0.5), "p95_s": pct(worst, 0.95), "p50_delivered_s": pct(got, 0.5),
            "max_delivered_s": round(max(got), 1) if got else 0.0, "queue_peak": queue_peak,
            "fail_reasons": {k.removeprefix("delivery_fail.ephemeral."): v for k, v in c.items()
                             if k.startswith("delivery_fail.ephemeral.")}}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("windows", type=Path)
    ap.add_argument("--speed", type=float, default=5.0)
    ap.add_argument("--latency", type=float, default=0.15, help="simulated Telegram send time, seconds")
    ap.add_argument("--translate", type=float, default=1.0, help="simulated translation time per message, s")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--held-as", type=float, default=900.0, help="seconds a held-back translation counts as")
    ap.add_argument("--repeat", type=int, default=1, help="runs per window (compressed timing is noisy)")
    ap.add_argument("--only", default="", help="run only windows whose name contains this text")
    a = ap.parse_args()
    for w in json.loads(a.windows.read_text(encoding="utf-8")):
        if a.only not in w.get("window", ""):
            continue
        prod = f" (production: {w['failed']} held back of {w['rows']})" if "failed" in w else ""
        print(f"{w.get('window', '?')}: {len(w['msgs'])} messages{prod}", flush=True)
        for _ in range(a.repeat):
            r = await replay(w["msgs"], speed=a.speed, latency=a.latency, workers=a.workers,
                             translate_s=a.translate, held_as=a.held_as)
            print(f"  {r}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
