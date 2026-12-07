"""Load-test harness for cjena-hr#180 — run at the documented cap.

Proves two things at the cap (80 stores x 50 items, the optimizer's
worst documented input):

A. wall-clock of the synchronous optimizer itself (the CPU cost that used
   to run inline in the async handler);
B. event-loop responsiveness: a trivial concurrent await (ticker) runs
   WHILE the plan executes when the optimizer is dispatched via
   ``asyncio.to_thread`` (the fix), versus stalling the loop completely
   when it is called directly (the pre-fix pattern). Both patterns are
   measured in the same process on the same synthetic data.

A single cap-sized optimizer run measures ~5-6 ms (reported below), which
is below one ticker interval — too small to observe a stall directly. So
each "plan" is amplified K=50 sequential optimizer calls (~0.3 s), the
same shape as the issue's "one request can stall the whole worker for
seconds" when a town exceeds the cap or requests arrive concurrently.
The per-call wall-clock at the true cap is still reported separately.

Synthetic data: 80 stores, 50 items, every store carries every item,
prices deterministic and pairwise-distinct per (item, store) — no
dedup, full pair scan, no early exit. Run:

    uv run --frozen python evidence/basket-plan-async-180/loadtest.py

Output is archived next to this script (loadtest-output.txt).
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from service.basket_opt import StorePrices, optimize_basket  # noqa: E402

N_STORES = 80
N_ITEMS = 50
K = 50  # amplification: optimizer calls per "plan" (see module docstring)


def build() -> tuple[list[StorePrices], dict[str, int]]:
    basket = {f"E{i:03d}": 1 for i in range(N_ITEMS)}
    stores = [
        StorePrices(
            store_id=str(sid),
            name=f"Store {sid}",
            chain_code="test",
            prices={f"E{i:03d}": (100 + i + sid) / 100 for i in range(N_ITEMS)},
        )
        for sid in range(1, N_STORES + 1)
    ]
    return stores, basket


async def measure(label: str, plan) -> dict:
    """Run ``plan`` (a zero-arg coroutine) while a ticker samples the loop."""
    t0 = time.monotonic()
    ticks: list[float] = []
    t_done = float("nan")

    async def ticker() -> None:
        while True:
            await asyncio.sleep(0.001)
            ticks.append(time.monotonic() - t0)
            if not t_done_is_nan():
                break

    nan_state = {"v": True}

    def t_done_is_nan() -> bool:
        return nan_state["v"]

    async def do_plan() -> None:
        nonlocal t_done
        await plan()
        t_done = time.monotonic() - t0
        nan_state["v"] = False

    await asyncio.gather(do_plan(), ticker())
    timeline = [0.0] + ticks + [t_done]
    gaps = [b - a for a, b in zip(timeline, timeline[1:])]
    return {
        "label": label,
        "wall_s": t_done,
        "ticks": len(ticks),
        "ticks_during_plan": sum(1 for t in ticks if t < t_done),
        "max_tick_gap_s": max(gaps),
    }


async def main() -> None:
    stores, basket = build()

    # Warm-up so measured runs are steady.
    optimize_basket(stores, basket)

    print(f"cap load point: {N_STORES} stores x {N_ITEMS} items")
    print(f"python {sys.version.split()[0]}; all stores carry all items; no dedup\n")

    # --- A. optimizer wall-clock at the true cap (single call) --------------
    times = []
    for _ in range(5):
        t = time.perf_counter()
        optimize_basket(stores, basket)
        times.append((time.perf_counter() - t) * 1000)
    times.sort()
    print(
        f"A. optimize_basket wall-clock at cap (5 runs, ms): "
        f"min {times[0]:.1f}  median {times[2]:.1f}  max {times[-1]:.1f}"
    )
    print(
        f"   (amplified x{K} per measured 'plan' below, ~{times[2] * K:.0f} ms of CPU)"
    )

    async def burst_direct() -> None:
        for _ in range(K):
            optimize_basket(stores, basket)  # blocks the event loop

    async def burst_threaded() -> None:
        for _ in range(K):
            await asyncio.to_thread(optimize_basket, stores, basket)

    # --- B. event-loop responsiveness ---------------------------------------
    direct = await measure(f"direct call (pre-fix pattern, x{K})", burst_direct)
    threaded = await measure(f"asyncio.to_thread (fix, x{K})", burst_threaded)

    for m in (direct, threaded):
        print(
            f"B. {m['label']}: wall {m['wall_s'] * 1000:.0f} ms | "
            f"ticker samples {m['ticks']} ({m['ticks_during_plan']} during plan) | "
            f"max loop gap {m['max_tick_gap_s'] * 1000:.1f} ms"
        )

    # Pre-fix: the loop is blocked for the whole burst — the ticker cannot
    # sample during the plan, and the largest gap spans (almost) the wall.
    assert direct["ticks_during_plan"] == 0, (
        f"pre-fix pattern did not stall the loop: {direct}"
    )
    assert direct["max_tick_gap_s"] >= 0.8 * direct["wall_s"], (
        f"pre-fix max gap {direct['max_tick_gap_s']:.3f}s << wall {direct['wall_s']:.3f}s"
    )
    # Fix: the loop keeps ticking while the plan runs in worker threads.
    assert threaded["ticks_during_plan"] >= 10, (
        f"fix did not keep the loop busy: {threaded}"
    )
    assert threaded["max_tick_gap_s"] < 0.1 * threaded["wall_s"], (
        f"fix max gap {threaded['max_tick_gap_s']:.3f}s too large vs wall {threaded['wall_s']:.3f}s"
    )
    print(
        "\nVERDICT: at the cap, a direct call stalls the event loop for the "
        "entire optimizer run (0 ticks during the plan, max gap ~= wall); "
        "asyncio.to_thread keeps the loop responsive (ticks flow during the "
        "plan, max gap < 10% of wall). Event loop responsive at the cap."
    )


if __name__ == "__main__":
    asyncio.run(main())
