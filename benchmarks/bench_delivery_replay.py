"""Replay real busy-group delivery load through the real TelegramTransport + Deliverer, old vs merged path.

Input: anonymised windows exported from production (relative arrival second and reader indexes per message, no
IDs or text), e.g. `[{"msgs": [[0, [0, 1, 2]], [3, [0, 2]], ...]}, ...]`.

Production budgets are kept (360/group/min, 60/reader/group/min, 25/s, 20 s wait); time is compressed by
--speed so a 10-minute window replays in a minute. Telegram itself is simulated with a fixed send latency.
Four concurrent deliveries model the four text workers that await delivery.

    python benchmarks/bench_delivery_replay.py windows.json --speed 10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from translator_bot.delivery import Deliverer, Delivery, TelegramTransport
from translator_bot.metrics import Metrics
from translator_bot.recipients import Recipient
from translator_bot.resilience import KeyedLimiter
from translator_bot.storage import Storage

CHAT = -100


class NoReserve:
    """The pre-merge path: the deliverer sees no `acquire`, so every translation is its own send."""

    def __init__(self, inner: TelegramTransport) -> None:
        self.inner = inner

    async def send_ephemeral(self, *a: Any, **kw: Any) -> int:
        return await self.inner.send_ephemeral(*a, **kw)

    async def edit_ephemeral(self, *a: Any, **kw: Any) -> None:
        await self.inner.edit_ephemeral(*a, **kw)

    async def send_private(self, *a: Any, **kw: Any) -> int:
        return await self.inner.send_private(*a, **kw)


async def replay(msgs: list[list[Any]], *, merge: bool, speed: float, latency: float, workers: int) -> dict[str, Any]:
    bot = AsyncMock()
    calls = 0

    async def send(**kw: Any) -> Any:
        nonlocal calls
        calls += 1
        await asyncio.sleep(latency / speed)
        m = AsyncMock()
        m.ephemeral_message_id = calls
        return m

    async def edit(**kw: Any) -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(latency / speed)

    bot.send_message.side_effect = send
    bot.edit_ephemeral_message_text.side_effect = edit
    tr = TelegramTransport(bot, global_per_s=int(25 * speed))
    tr._per_chat = KeyedLimiter(360, 60.0 / speed)
    tr._per_reader = KeyedLimiter(60, 60.0 / speed)
    tr.max_wait_s = 20.0 / speed
    storage = Storage(":memory:")
    await storage.open()
    metrics = Metrics()
    dl = Deliverer(tr if merge else NoReserve(tr), storage, metrics)  # type: ignore[arg-type]
    slots = asyncio.Semaphore(workers)
    waits: list[float] = []
    start = time.monotonic()

    async def one(i: int, at: float, readers: list[int]) -> None:
        await asyncio.sleep(max(0.0, start + at / speed - time.monotonic()))
        async with slots:
            t0 = time.monotonic()
            d = Delivery(CHAT, "Group", None, [i + 1], f"S{i % 5}", "fa", "en", f"message {i}", sender_id=i % 5)
            await dl.deliver(d, [Recipient(1000 + r, "en", False, False, False) for r in readers])
            waits.append((time.monotonic() - t0) * speed)

    await asyncio.gather(*(one(i, float(at), rs) for i, (at, rs) in enumerate(msgs)))
    c = metrics.counters
    failed = sum(v for k, v in c.items() if k.startswith("delivery_fail.ephemeral."))
    await storage.close()
    return {"translations": sum(len(rs) for _, rs in msgs), "api_calls": calls, "failed": failed,
            "merged": c.get("delivery.merged", 0),
            "reasons": {k.removeprefix("delivery_fail.ephemeral."): v for k, v in c.items()
                        if k.startswith("delivery_fail.ephemeral.")}, "max_delivery_s": round(max(waits), 1),
            "p50_delivery_s": round(sorted(waits)[len(waits) // 2], 1)}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("windows", type=Path)
    ap.add_argument("--speed", type=float, default=10.0)
    ap.add_argument("--latency", type=float, default=0.15, help="simulated Telegram send time, seconds")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--repeat", type=int, default=1, help="runs per case (compressed timing is noisy)")
    a = ap.parse_args()
    for w in json.loads(a.windows.read_text(encoding="utf-8")):
        prod = f" (production: {w['failed']} failed of {w['rows']})" if "failed" in w else ""
        print(f"window {w.get('window', '?')}: {len(w['msgs'])} messages{prod}")
        for _ in range(a.repeat):
            for merge in (False, True):
                r = await replay(w["msgs"], merge=merge, speed=a.speed, latency=a.latency, workers=a.workers)
                print(f"  {'merged' if merge else 'before'}: {r}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
