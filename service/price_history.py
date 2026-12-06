"""service/price_history.py — the pure price-history computation core.

Owner: **history-module** lane (job 2026-12-06-cjena-hr, issue
bureksirovic-web/cjena-hr#19, PHASE 1). New file; no existing module is
touched — in particular ``service/routers/v2.py`` keeps its own
``/v2/history/`` endpoint until the phase-2 wiring PR lands (that PR also
follows #89 and #17, which edit the router in other worktrees).

This lane serves **F5** (price history chart) from GOAL.md.

Requirement, verbatim (issue #19 phase-1 brief)::

    Build the PURE price-history computation module — no router wiring.
    Given a product (EAN or product_id) and a range (30d/90d/1y/all),
    compute the price series from price_spans and chain_daily: daily
    points within 90 days, weekly aggregation beyond 90 days.

Deviation from the brief, with its ruling: the brief names ``chain_daily``,
but ``cjena.chain_daily`` is RETIRED (ruling R1, issue #42, 2026-12-06):
``cjena.price_spans`` is the only durable history and ``cjena.chain_weekly``
is the weekly rollup. This module therefore computes from ``price_spans``
(town scope, expanded through ``cjena.spans_to_days``) and
``chain_weekly`` (national weekly), never ``chain_daily``.

Design — two layers, both unit-testable without a database:

1. **Pure functions** (no I/O at all): :func:`resolve_range`,
   :func:`effective_price`, :func:`is_available`, :func:`week_start_of`,
   :func:`aggregate_daily`, :func:`aggregate_weekly`,
   :func:`merge_national_daily`, :func:`chart_split`. They take rows as
   parameters and return plain data.
2. **One DB-injected coroutine**: :func:`compute_history`, which takes a
   ``db`` object exposing ``fetch``/``fetchrow`` (the :class:`HistoryDb`
   protocol — ``service.db.ro.ReadOnlyDatabase`` satisfies it structurally)
   and delegates every rule to the pure functions above. Tests exercise it
   with a fake ``db``; no connection is ever opened by this module itself.

Semantics, mirrored from the production ``/v2/history/`` endpoint
(``service/routers/v2.py``, read-only reference — NOT edited here):

* Effective price: ``LEAST(COALESCE(regular, special), COALESCE(special,
  regular))`` — the lesser of the two, each falling back to the other; no
  price when both are NULL (:func:`effective_price`).
* Availability: ``available IS DISTINCT FROM FALSE`` — only an explicit
  ``False`` excludes an observation; NULL/TRUE are payable
  (:func:`is_available`).
* Weekly bucketing: ISO week, Monday start — ``cjena.week_start_of`` is
  ``date_trunc('week', d)``, which in ISO mode is Monday (:func:`week_start_of`).
* Averages: SQL ``round(avg(x), 2)`` rounds halves away from zero; the
  Python mirror quantises with ``ROUND_HALF_UP`` (:func:`_round2`).
* Interval convention: ``cjena.spans_to_days`` is half-open
  ``[valid_from, valid_to)`` and an OPEN span (valid_to NULL) runs through
  the query's ``p_to`` — so open spans produce a row for every day from
  ``valid_from`` to the window end. Callers must not assume one row per
  folded day.

Range names (issue #19): ``30d``, ``90d``, ``1y`` (365 days), ``all``
(capped at :data:`MAX_HISTORY_DAYS`, mirroring the endpoint's 400-capped
window). Unknown names raise :class:`RangeError`.

Error contract for the phase-2 wiring: :class:`RangeError` → HTTP 400,
:class:`ProductNotFoundError` → HTTP 404, :class:`TownNotFoundError` →
HTTP 404. This module never raises HTTP concerns itself.
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol, runtime_checkable

from common.barcodes import normalize_barcode
from service.chain_names import chain_display_name

# Bounds mirrored from service/routers/v2.py (do not drift silently: the
# phase-2 wiring keeps ONE cap for the endpoint and the module).
MAX_HISTORY_DAYS = 1095  # ~3 years; beyond that the UI uses weekly-only views
DAILY_WINDOW_DAYS = 90  # daily points cover the most recent 90 days
_INT32_MAX = 2**31 - 1  # PostgreSQL integer range, for the product-id fallback

# Named ranges from the issue #19 brief -> window length in days.
RANGE_DAYS: dict[str, int] = {
    "30d": 30,
    "90d": 90,
    "1y": 365,
    "all": MAX_HISTORY_DAYS,
}


class RangeError(ValueError):
    """Unknown range name, or a window longer than MAX_HISTORY_DAYS."""


class ProductNotFoundError(ValueError):
    """No product with the given EAN / product_id exists."""


class TownNotFoundError(ValueError):
    """No town with the given slug exists."""


# --------------------------------------------------------------------------
# Pure helpers — no I/O
# --------------------------------------------------------------------------


def resolve_range(range_name: str, today: dt.date) -> tuple[dt.date, dt.date]:
    """Resolve a named range to an inclusive ``(from_date, to_date)`` window.

    ``to_date`` is ``today``; ``from_date`` is ``today - RANGE_DAYS[name]``.
    ``"all"`` resolves to the MAX_HISTORY_DAYS cap (the endpoint refuses
    longer windows, so the module refuses them too — via RANGE_DAYS, since
    "all" IS the cap). Unknown names raise :class:`RangeError`.
    """
    try:
        days = RANGE_DAYS[range_name]
    except KeyError:
        valid = ", ".join(sorted(RANGE_DAYS))
        raise RangeError(
            f"Unknown range {range_name!r}; valid ranges: {valid}"
        ) from None
    return today - dt.timedelta(days=days), today


def effective_price(
    regular_price: Decimal | None, special_price: Decimal | None
) -> Decimal | None:
    """The payable price: ``LEAST(COALESCE(regular, special), COALESCE(special,
    regular))`` — the lesser of the two prices, each falling back to the
    other; ``None`` when both are NULL. Exact Decimal comparison, no float."""
    candidates = [p for p in (regular_price, special_price) if p is not None]
    if not candidates:
        return None
    return min(candidates)


def is_available(available: bool | None) -> bool:
    """``available IS DISTINCT FROM FALSE``: only an explicit False excludes.

    NULL (unknown) and TRUE are both payable; an unavailable item's price
    cannot be paid, so it is not charted.
    """
    return available is not False


def week_start_of(day: dt.date) -> dt.date:
    """ISO week start (Monday) — the Python mirror of ``date_trunc('week',
    day)::date`` (= ``cjena.week_start_of``) in PostgreSQL's ISO mode."""
    return day - dt.timedelta(days=day.weekday())


def _round2(value: Decimal) -> Decimal:
    """SQL ``round(x, 2)`` for numerics: halves away from zero."""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _as_float(x: Decimal | int | None) -> float | None:
    return None if x is None else float(x)


# --------------------------------------------------------------------------
# Pure aggregation — rows in, series out. No DB, no SQL.
# --------------------------------------------------------------------------
# Input rows are mappings with the keys produced by the town-scope query
# below (and by ``cjena.spans_to_days``): ``day`` (date), ``chain_id``
# (int), ``store_id`` (int), ``regular_price`` / ``special_price``
# (Decimal | None), ``available`` (bool | None). The availability and
# effective-price rules are applied HERE, so the rules are part of the
# tested core, not only of a SQL string.


def aggregate_daily(rows: Any) -> list[dict[str, Any]]:
    """Daily points per ``(day, chain_id)``, sorted.

    Mirrors the endpoint's town-scope daily SQL: min / round(avg, 2) / max
    of the effective price over the AVAILABLE observations with a price,
    ``n_stores`` = distinct stores, ``n_observations`` = observations.
    Unavailable rows and rows without any price are excluded before
    aggregation (they are not payable, so they are not charted).
    """
    groups: dict[tuple[dt.date, int], list[tuple[int, Decimal]]] = {}
    for r in rows:
        if not is_available(r["available"]):
            continue
        eff = effective_price(r["regular_price"], r["special_price"])
        if eff is None:
            continue
        groups.setdefault((r["day"], r["chain_id"]), []).append((r["store_id"], eff))
    out: list[dict[str, Any]] = []
    for (day, chain_id), obs in sorted(groups.items()):
        prices = [p for _, p in obs]
        out.append(
            {
                "date": day.isoformat(),
                "chain_id": chain_id,
                "min_price": _as_float(min(prices)),
                "avg_price": _as_float(
                    _round2(Decimal(sum(prices, Decimal(0)) / len(prices)))
                ),
                "max_price": _as_float(max(prices)),
                "n_stores": len({s for s, _ in obs}),
                "n_observations": len(obs),
            }
        )
    return out


def aggregate_weekly(rows: Any) -> list[dict[str, Any]]:
    """Weekly rollup per ``(week_start, chain_id)``, sorted.

    Mirrors the endpoint's town-scope weekly SQL: the same statistics over
    ISO-week buckets, plus ``n_days`` = distinct days observed. Weekly
    averages are weighted averages over all store-day observations (a
    week's average is NOT the average of daily averages).
    """
    groups: dict[tuple[dt.date, int], list[tuple[int, dt.date, Decimal]]] = {}
    for r in rows:
        if not is_available(r["available"]):
            continue
        eff = effective_price(r["regular_price"], r["special_price"])
        if eff is None:
            continue
        key = (week_start_of(r["day"]), r["chain_id"])
        groups.setdefault(key, []).append((r["store_id"], r["day"], eff))
    out: list[dict[str, Any]] = []
    for (week_start, chain_id), obs in sorted(groups.items()):
        prices = [p for _, _, p in obs]
        out.append(
            {
                "week_start": week_start.isoformat(),
                "chain_id": chain_id,
                "min_price": _as_float(min(prices)),
                "avg_price": _as_float(
                    _round2(Decimal(sum(prices, Decimal(0)) / len(prices)))
                ),
                "max_price": _as_float(max(prices)),
                "n_stores": len({s for s, _, _ in obs}),
                "n_days": len({d for _, d, _ in obs}),
                "n_observations": len(obs),
            }
        )
    return out


def merge_national_daily(rows: Any) -> list[dict[str, Any]]:
    """Merge national ``chain_prices`` rows per ``(chain_id, price_date)``.

    Mirrors the endpoint's national-scope merge byte for byte: a chain can
    have several ``chain_products`` rows per day; the merge keeps the
    min-of-mins / max-of-maxs and re-averages the per-row averages with
    the endpoint's exact float arithmetic (each incoming row weighted 1).
    Input rows need ``chain_id``, ``price_date``, ``min_price``,
    ``max_price``, ``avg_price``. Output sorted by ``(date, chain_id)``.
    """
    merged: dict[tuple[int, dt.date], dict[str, Any]] = {}
    for r in rows:
        k = (r["chain_id"], r["price_date"])
        m = merged.get(k)
        if m is None:
            merged[k] = {
                "date": k[1].isoformat(),
                "chain_id": k[0],
                "min_price": _as_float(r["min_price"]),
                "avg_price": _as_float(r["avg_price"]),
                "max_price": _as_float(r["max_price"]),
                "_min": r["min_price"],
                "_max": r["max_price"],
                "_n": 1,
            }
        else:
            m["_min"] = min(m["_min"], r["min_price"])
            m["_max"] = max(m["_max"], r["max_price"])
            m["_n"] += 1
            m["avg_price"] = _as_float(
                (m["avg_price"] * (m["_n"] - 1) + float(r["avg_price"])) / m["_n"]
            )
    out: list[dict[str, Any]] = []
    for m in merged.values():
        m["min_price"] = _as_float(m["_min"])
        m["max_price"] = _as_float(m["_max"])
        del m["_min"], m["_max"], m["_n"]
        out.append(m)
    out.sort(key=lambda p: (p["date"], p["chain_id"]))
    return out


def chart_split(
    history: dict[str, Any], *, daily_window_days: int = DAILY_WINDOW_DAYS
) -> dict[str, Any]:
    """Apply the issue #19 split rule to a computed history: daily points
    within the most recent ``daily_window_days`` days, weekly aggregation
    beyond.

    ``daily``: points with ``date > to_date - daily_window_days`` (the most
    recent window, exactly). ``weekly``: rollup rows whose ``week_start``
    is on or before the week containing the cutoff. The ISO week that
    straddles the cutoff may therefore appear in BOTH series (its weekly
    row summarises the whole week; only its post-cutoff days are in
    ``daily``) — at most one week, and the ``cutoff`` key lets a consumer
    drop the overlap if it prefers a disjoint split.
    """
    to_date = dt.date.fromisoformat(history["to"])
    cutoff = to_date - dt.timedelta(days=daily_window_days)
    daily = [p for p in history["points"] if dt.date.fromisoformat(p["date"]) > cutoff]
    weekly = [
        w
        for w in history["weekly"]
        if dt.date.fromisoformat(w["week_start"]) <= week_start_of(cutoff)
    ]
    return {"daily": daily, "weekly": weekly, "cutoff": cutoff.isoformat()}


# --------------------------------------------------------------------------
# DB-injected computation — the only I/O in this module, and it is injected.
# --------------------------------------------------------------------------


@runtime_checkable
class HistoryDb(Protocol):
    """The read surface :func:`compute_history` needs.

    ``service.db.ro.ReadOnlyDatabase`` satisfies this structurally (it
    exposes fetch/fetchrow/fetchval and nothing that writes). Tests pass a
    fake object with the same two methods — no database is required.
    """

    async def fetch(self, query: str, *args: Any) -> list[Any]: ...

    async def fetchrow(self, query: str, *args: Any) -> Any | None: ...


def _parse_chains(chains: str | list[str] | None) -> list[str] | None:
    """Parse chain codes: the string form (comma list) and the list form are
    normalised IDENTICALLY — stripped and lowercased, empties dropped — so
    ``chains=[" lidl "]`` and ``chains="LIDL"`` query the same codes.
    Un-normalised list entries would silently match no chain
    (P2 review finding, Codex, PR #6). Empty/None -> None."""
    if chains is None:
        return None
    if isinstance(chains, str):
        entries = chains.split(",")
    else:
        entries = list(chains)
    out = [c.strip().lower() for c in entries if str(c).strip()]
    return out or None


async def compute_history(
    db: HistoryDb,
    product: str,
    *,
    range_name: str = "90d",
    town: str | None = None,
    chains: str | list[str] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Compute the price-history series for one product over one range.

    ``product`` is an EAN (normalised via ``normalize_barcode``, as the
    endpoint does) or — when no product carries that EAN and the identifier
    is all digits — a ``public.products.id``. ``town`` given → town scope
    from ``cjena.price_spans`` via ``cjena.spans_to_days``; town omitted →
    national scope from ``public.chain_prices`` + ``cjena.chain_weekly``.

    ``today`` is injectable for deterministic tests; it defaults to the
    real date. Raises :class:`RangeError`, :class:`ProductNotFoundError`
    or :class:`TownNotFoundError` — never an HTTP concern.
    """
    today = today or dt.date.today()
    from_date, to_date = resolve_range(range_name, today)

    key = normalize_barcode(product) or product
    prod = await db.fetchrow(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products WHERE ean = $1",
        key,
    )
    if prod is None and key.isdigit() and int(key) <= _INT32_MAX:
        # EAN-or-product_id: a bare numeric identifier that is not an EAN
        # is retried as a product id (documented precedence: EAN first).
        # The guard matters: public.products.id is PostgreSQL integer
        # (int32), and a real 13-digit EAN (e.g. 3850334000781) exceeds it —
        # sending it would raise a DB argument error instead of the promised
        # ProductNotFoundError (P2 review finding, Codex, PR #6).
        prod = await db.fetchrow(
            "SELECT id, ean, brand, name, quantity, unit FROM public.products WHERE id = $1",
            int(key),
        )
    if prod is None:
        raise ProductNotFoundError(f"Product with EAN/id {product!r} not found")

    chain_rows = await db.fetch("SELECT id, code FROM public.chains")
    chain_id_to_code = {r["id"]: r["code"] for r in chain_rows}

    def _code(chain_id: int) -> str:
        return chain_id_to_code.get(chain_id, "unknown")

    chain_codes = _parse_chains(chains)
    chain_ids: list[int] | None = None
    if chain_codes is not None:
        rows = await db.fetch(
            "SELECT id FROM public.chains WHERE code = ANY($1::text[])", chain_codes
        )
        chain_ids = [r["id"] for r in rows]

    scope = "town" if town is not None else "national"
    points: list[dict[str, Any]] = []
    weekly: list[dict[str, Any]] = []

    if town is not None:
        t = await db.fetchrow(
            "SELECT id, slug, name FROM cjena.towns WHERE slug = $1", town
        )
        if t is None:
            raise TownNotFoundError(f"Town {town!r} not found")
        store_rows = await db.fetch(
            "SELECT store_id FROM cjena.v_store_town WHERE town_id = $1 AND store_id IS NOT NULL",
            t["id"],
        )
        store_ids = [r["store_id"] for r in store_rows]
        cp_rows = await db.fetch(
            """
            SELECT id FROM public.chain_products
            WHERE product_id = $1 AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
            """,
            prod["id"],
            chain_ids,
        )
        cp_ids = [r["id"] for r in cp_rows]
        if store_ids and cp_ids:
            # Raw observations — the availability and effective-price rules
            # and the aggregation are the pure functions' job, so the SQL
            # only expands spans. Half-open [valid_from, valid_to); an open
            # span runs through to_date.
            obs_rows = await db.fetch(
                """
                SELECT day, chain_id, store_id, regular_price, special_price, available
                FROM cjena.spans_to_days($1::date, $2::date, NULL, $3::int[], $4::int[])
                """,
                from_date,
                to_date,
                cp_ids,
                store_ids,
            )
            points = [
                {
                    "date": p["date"],
                    "chain": _code(p["chain_id"]),
                    "chain_name": chain_display_name(_code(p["chain_id"])),
                    "min_price": p["min_price"],
                    "avg_price": p["avg_price"],
                    "max_price": p["max_price"],
                    "n_stores": p["n_stores"],
                    "n_observations": p["n_observations"],
                }
                for p in aggregate_daily(obs_rows)
            ]
            weekly = [
                {
                    "week_start": w["week_start"],
                    "chain": _code(w["chain_id"]),
                    "chain_name": chain_display_name(_code(w["chain_id"])),
                    "min_price": w["min_price"],
                    "avg_price": w["avg_price"],
                    "max_price": w["max_price"],
                    "n_stores": w["n_stores"],
                    "n_days": w["n_days"],
                    "n_observations": w["n_observations"],
                }
                for w in aggregate_weekly(obs_rows)
            ]
    else:
        # National scope: precomputed aggregates, no span expansion.
        # $4 always referenced so PG can infer its type (asyncpg sends it).
        chain_clause = "AND ($4::int[] IS NULL OR cp.chain_id = ANY($4::int[]))"
        daily_rows = await db.fetch(
            f"""
            SELECT cp.chain_id, cpr.price_date,
                   cpr.min_price, cpr.max_price, cpr.avg_price
            FROM public.chain_prices cpr
            JOIN public.chain_products cp ON cp.id = cpr.chain_product_id
            WHERE cp.product_id = $1
              AND cpr.price_date BETWEEN $2::date AND $3::date
              {chain_clause}
            ORDER BY cpr.price_date, cp.chain_id
            """,
            prod["id"],
            from_date,
            to_date,
            chain_ids,
        )
        points = [
            {
                "date": p["date"],
                "chain": _code(p["chain_id"]),
                "chain_name": chain_display_name(_code(p["chain_id"])),
                "min_price": p["min_price"],
                "avg_price": p["avg_price"],
                "max_price": p["max_price"],
            }
            for p in merge_national_daily(daily_rows)
        ]
        # The endpoint sorts by (date, chain CODE); mirror it exactly.
        points.sort(key=lambda p: (p["date"], p["chain"]))
        weekly_rows = await db.fetch(
            """
            SELECT chain_id, week_start, min_price, max_price, avg_price, n_stores, n_days
            FROM cjena.chain_weekly
            WHERE product_id = $1
              AND week_start >= cjena.week_start_of($2::date)
              AND week_start <= $3::date
              AND ($4::int[] IS NULL OR chain_id = ANY($4::int[]))
            ORDER BY week_start, chain_id
            """,
            prod["id"],
            from_date,
            to_date,
            chain_ids,
        )
        weekly = [
            {
                "week_start": r["week_start"].isoformat(),
                "chain": _code(r["chain_id"]),
                "chain_name": chain_display_name(_code(r["chain_id"])),
                "min_price": _as_float(r["min_price"]),
                "avg_price": _as_float(r["avg_price"]),
                "max_price": _as_float(r["max_price"]),
                "n_stores": r["n_stores"],
                "n_days": r["n_days"],
            }
            for r in weekly_rows
        ]

    return {
        "product": {
            "ean": prod["ean"],
            "name": prod["name"],
            "brand": prod["brand"],
            "unit": prod["unit"],
            "quantity": _as_float(prod["quantity"]),
        },
        "scope": scope,
        "town": town,
        "label": "cijene u Hrvatskoj" if scope == "national" else None,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "points": points,
        "weekly": weekly,
    }
