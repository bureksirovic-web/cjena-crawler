"""Replay a sweep cache through the v2 aggregator into replayed.json.

Copied from the job-side replay script (/tmp/cjena-266-replay.py) with
parameterised paths and the cjena-crawler#281 (RC3-T4a) amendment:

- Paths take arguments: the sweep ``cache`` dir and the ``output`` dir, with
  defaults from the 2026-12-10 real-user sweep run.
- The replay NEVER invents a missing quote. When no independent raw-archive
  observation matches the cached row (zero or several candidates), the row is
  counted as ``unmatched`` and every quote field stays None — no fallback
  ``regular_price`` is filled in (the old script invented one at its line 64).
  Unmatched rows still replay through ``_aggregate_chains`` so the cached
  ``min_price`` drives the priced row; only retailer-quote-derived fields are
  left empty.

Usage (from the repo root)::

    uv run python tools/replay_sweep.py [CACHE_DIR] [OUTPUT_DIR]

The output dir receives ``replayed.json`` (the ``/v2/search`` response shape
``tools/unit_metric.py`` reads) and a ``quotes.pkl`` cache.
"""

from __future__ import annotations

import argparse
import collections
import csv
import io
import json
import pickle
import sys
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from service.routers.v2 import _aggregate_chains  # noqa: E402

DEFAULT_CACHE = Path(
    "/home/tomi/Research/jobs/2026-12-06-cjena-hr/"
    "real-user-sweep-20261210/runs/20261210/cache"
)
DEFAULT_OUTPUT = Path("/tmp/cjena-266-replay/cache")
DEFAULT_ARCHIVE = Path("/mnt/e/cjena/archive")

Quote = tuple[str, str, str]
QuoteKey = tuple[str, str, str, float]
Quotes = dict[QuoteKey, set[Quote]]


def price_row_for(raw_quotes: set[Quote], price: float) -> tuple[dict[str, Any], bool]:
    """One raw-archive observation for a cached row, or an unfilled placeholder.

    Returns ``(price_row, matched)``. Exactly one candidate quote means the
    row is matched and its fields come from that quote. Zero or several
    candidates mean unmatched (#281): counted unmatched, never filled — every
    retailer-quote field stays None so no invented number can enter the
    replay.
    """
    if len(raw_quotes) == 1:
        regular, special, quote = next(iter(raw_quotes))
        return (
            {
                "eff_price": price,
                "regular_price": float(regular),
                "special_price": float(special) if special else None,
                "unit_price": float(quote) if quote else None,
            },
            True,
        )
    return (
        {
            "eff_price": price,
            "regular_price": None,
            "special_price": None,
            "unit_price": None,
        },
        False,
    )


def _load_rows(
    cache: Path,
) -> dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]]:
    rows: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    for fn in sorted(p.name for p in cache.iterdir()):
        doc = json.loads((cache / fn).read_bytes()).get("data")
        if not isinstance(doc, dict):
            continue
        for prod in doc.get("products", []):
            for c in prod.get("chains", []):
                if c["min_price"] is not None:
                    rows[prod["ean"], c["chain"]] = (prod, c)
    return rows


def _collect_quotes(
    rows: dict[tuple[str, str], tuple[dict[str, Any], dict[str, Any]]],
    archive: Path,
) -> Quotes:
    wanted: collections.defaultdict[tuple[str, str], set[str]] = (
        collections.defaultdict(set)
    )
    for _, c in rows.values():
        wanted[c["price_date"], c["chain"]].add(c["code"])
    quotes: Quotes = collections.defaultdict(set)
    for day in sorted({k[0] for k in wanted if k[0]}):
        path = archive / f"{day}.zip"
        if not path.exists():
            continue
        with zipfile.ZipFile(path) as zf:
            for (price_day, chain), codes in wanted.items():
                filename = f"{chain}/prices.csv"
                if price_day != day or filename not in zf.namelist():
                    continue
                with io.TextIOWrapper(zf.open(filename), encoding="utf-8") as file:
                    for r in csv.DictReader(file):
                        if r["product_id"] not in codes or not r["price"]:
                            continue
                        effective = float(r["special_price"] or r["price"])
                        quotes.setdefault(
                            (day, chain, r["product_id"], effective), set()
                        ).add((r["price"], r["special_price"], r["unit_price"]))
    return dict(quotes)


def replay(
    cache: Path, output: Path, archive: Path, quote_cache: Path
) -> dict[str, Any]:
    """Replay one sweep cache into ``output/replayed.json``; return the stats."""
    output.mkdir(parents=True, exist_ok=True)
    rows = _load_rows(cache)
    print(
        "dates",
        collections.Counter(c["price_date"] for _, c in rows.values()),
        flush=True,
    )
    if quote_cache.exists():
        quotes: Quotes = dict(pickle.loads(quote_cache.read_bytes()))
    else:
        quotes = _collect_quotes(rows, archive)
        # crawler#302 (Luna FIX): a custom --quote-cache path may point into
        # a directory that does not exist yet; write_bytes would crash with
        # FileNotFoundError, so create the parent first (same pattern as the
        # output dir above).
        quote_cache.parent.mkdir(parents=True, exist_ok=True)
        quote_cache.write_bytes(pickle.dumps(quotes))
    products = []
    matched = 0
    for (ean, chain), (prod, c) in rows.items():
        c = dict(c)
        price = c["min_price"]
        raw_quotes = quotes.get((c["price_date"], chain, c["code"], price), set())
        price_row, is_matched = price_row_for(raw_quotes, price)
        matched += is_matched
        listing = {
            "id": 1,
            "chain_id": 1,
            "code": c["code"],
            "name": c["name"],
            "quantity": c.get("quantity"),
            "unit": c.get("raw_unit"),
            "brand": c.get("brand"),
            "category": c.get("category"),
        }
        observation: dict[str, Any] = {
            key: Decimal(str(value)) if value is not None else None
            for key, value in price_row.items()
        }
        observation.update(
            chain_product_id=1,
            store_id=1,
            price_date=date.fromisoformat(c["price_date"]),
        )
        c = _aggregate_chains(
            [listing], [observation], {1: chain}, product_name=prod["name"]
        )[chain][0]
        products.append(
            dict(ean=ean, name=prod["name"], unit=prod.get("unit"), chains=[c])
        )
    print(
        f"matched independent raw archive observations {matched} / {len(rows)}",
        flush=True,
    )
    stats = {
        "rows": len(rows),
        "matched": matched,
        "unmatched": len(rows) - matched,
    }
    (output / "replayed.json").write_text(
        json.dumps({"data": {"products": products}}), encoding="utf-8"
    )
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Replay a sweep cache through the v2 aggregator (#281)."
    )
    ap.add_argument("cache", nargs="?", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("output", nargs="?", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    ap.add_argument(
        "--quote-cache",
        type=Path,
        default=None,
        help="pickle cache of raw quotes (default: OUTPUT/quotes.pkl)",
    )
    args = ap.parse_args(argv)
    quote_cache = args.quote_cache or args.output / "quotes.pkl"
    replay(args.cache, args.output, args.archive, quote_cache)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
