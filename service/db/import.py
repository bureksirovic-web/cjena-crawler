#!/usr/bin/env python3
import argparse
import asyncio
import logging
import sys
import zipfile
from csv import DictReader
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any, Dict, List

from common.barcodes import (
    is_all_zero_barcode,
    is_known_sample_ean,
    is_restricted,
    normalize_barcode,
)
from common.test_articles import is_bipa_test_article
from service.config import settings
from service.db.models import Chain, ChainProduct, Price, Store
from service.db.stats import compute_stats

logger = logging.getLogger("importer")

db = settings.get_db()

# products.ean is VARCHAR(50)
MAX_BARCODE_LENGTH = 50

# Longest valid GS1 GTIN (GTIN-14). Issue #718: an all-digit string outside
# 8..MAX_GTIN_LENGTH digits is NOT a valid GTIN shape, so it must not resolve
# through the global cross-chain product map (see clean_barcode).
MAX_GTIN_LENGTH = 14

# cjena-hr#845 (S2, data): chains whose all-zero barcodes are chain sample
# slots, not real products. Measured in the live catalog (2026-12-08):
# trgocentar 3201830 "BOCA ŽABA 0,20" and djelo_vodice 016258 "KNJIGA RAZNA"
# both carry an all-zero barcode as a sample slot, and the bare EAN
# 0000000000000 resolves to a real product page. These two chains are scoped
# because lesnina_xxxl, bure and plodine publish all-zero barcodes for REAL
# products (lesnina's own fixture pins "all-zeros kept as published"), so a
# global all-zero drop would delete real catalog rows. The crawler-side
# adapters already drop these rows on fresh crawls; this importer filter also
# cleans archives crawled before that filter existed (the re-import path).
ALL_ZERO_SAMPLE_CHAINS = frozenset({"trgocentar", "djelo_vodice"})

# ---------------------------------------------------------------------------
# Issue #129: the import path must record the freshness/gate row.
# ---------------------------------------------------------------------------
# GET /v2/freshness/ (service/routers/v2.py, Demand 6) answers "what is the
# newest price date I can trust for this chain?" exclusively from
# ``cjena.fold_runs`` with ``verdict='folded'`` (the publication gate; the
# ``v_chain_freshness`` view was withdrawn by schema-reconcile §0b). The
# coverage/f11 overnight loads (#119 #122 #124) ran this importer and never
# wrote a ``fold_runs`` row, so 33 of 36 chains had millions of rows in
# ``public.prices`` but ``latest_price_date: null`` — the UI could not show
# "podaci od DD.MM." for them. Only the chains folded through ``cjena_etl``
# (boso, konzum, ntl) kept a date.
#
# This importer does NOT run the issue #12 publication gate
# (``cjena_etl/checks.py`` lives in the ETL repo and is not a dependency
# here), so every row it writes carries the documented ungated label — the
# same "A1 NOT enforced" token ``cjena_etl/fold.py`` writes for
# ``allow_missing_checks=True`` runs — and /v2/freshness/ reports
# ``gate_verified: false`` for it (v2.py matches on that exact token). The
# date is real (the prices are in ``public.prices`` and served from there);
# the trust marker is honest. When the ETL later folds a (chain, date) with
# a real gate, its own upsert (FOLD_RUN_UPSERT_SQL in cjena_etl/fold.py,
# DO UPDATE on every column) replaces this row.
#
# The row is best-effort: a failure is logged and does NOT fail the chain
# import (the prices are already committed by ``process_prices``);
# ``scripts/backfill_freshness.py`` heals existing gaps.

#: The ungated gate label this importer writes. MUST contain the token
#: "A1 NOT enforced" — the exact substring service/routers/v2.py matches in
#: ``gate_reason NOT LIKE '%A1 NOT enforced%'`` to compute ``gate_verified``.
#: tests/test_freshness_import.py pins the two together.
FRESHNESS_GATE_LABEL = (
    "checks unavailable: import path does not run the publication gate "
    "(A1 NOT enforced)"
)

#: Token the endpoint matches on; kept as a named constant so the label
#: above and the tests cannot drift apart from v2.py silently.
UNGATED_TOKEN = "A1 NOT enforced"

FRESHNESS_SELECT_SQL = """
SELECT verdict, gate_reason
FROM cjena.fold_runs
WHERE chain_id = $1 AND price_date = $2
"""

# Upsert guard (mirrors _freshness_row_replaceable below, atomically):
# only rows the gate never validated — recognisable by the ungated token —
# may be replaced, and a 'folded' row is never downgraded to 'no_data'
# (prices already in the DB must not disappear from /v2/freshness/ when a
# later re-import finds an empty file). Gated 'folded' rows (gate_reason
# NULL or advisory prose), 'blocked' and 'aborted_close_ratio' rows are the
# gate's verdicts and stand.
FRESHNESS_UPSERT_SQL = """
INSERT INTO cjena.fold_runs (chain_id, price_date, folded_at, verdict,
                             gate_reason, prices_in, n_stores)
VALUES ($1, $2, now(), $3, $4, $5, $6)
ON CONFLICT (chain_id, price_date) DO UPDATE SET
    folded_at   = EXCLUDED.folded_at,
    verdict     = EXCLUDED.verdict,
    gate_reason = EXCLUDED.gate_reason,
    prices_in   = EXCLUDED.prices_in,
    n_stores    = EXCLUDED.n_stores
WHERE cjena.fold_runs.gate_reason LIKE '%A1 NOT enforced%'
  AND (EXCLUDED.verdict = 'folded'
       OR cjena.fold_runs.verdict <> 'folded')
"""

#: Issue #168 (cjena-hr, S2 Speed): the O(1) freshness summary the
#: /v2/freshness/ endpoint reads instead of recomputing ``max(price_date)``
#: per chain over the 45.7M-row ``public.prices`` (measured ~4.9 s; the
#: endpoint now does a PK lookup). One row per chain; ``latest_price`` is
#: the newest price date the chain has published. Kept current here with a
#: monotone GREATEST upsert (an import can only ever ADVANCE a chain's
#: newest date — prices are append-only per date) and seeded/repaired by
#: scripts/backfill_freshness.py. Migration:
#: service/db/migrations/2026-12-08_chain_latest_price.sql.
CHAIN_LATEST_PRICE_UPSERT_SQL = """
INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
VALUES ($1, $2)
ON CONFLICT (chain_id) DO UPDATE SET
    latest_price = GREATEST(cjena.chain_latest_price.latest_price,
                            EXCLUDED.latest_price)
"""


def _freshness_row_replaceable(
    existing_verdict: str,
    existing_gate_reason: str | None,
    incoming_verdict: str,
) -> bool:
    """May the importer's row replace an EXISTING ``fold_runs`` row?

    Replaceable = a row the gate never validated: it carries the ungated
    token (written by this importer or by the backfill script). Anything
    else — a gated 'folded' row (``gate_reason`` NULL or advisory prose),
    'blocked', 'aborted_close_ratio' — is the gate's verdict and the
    importer's weaker information must not overwrite it (issue #61 made
    ``gate_verified`` a trust claim; downgrading it would be dishonest).

    Additionally an existing ungated 'folded' row is never downgraded to
    'no_data': the prices are already committed, and a later re-import that
    finds an empty file must not erase the date from /v2/freshness/.

    Callers handle "no existing row" themselves (always replaceable).
    """
    if existing_gate_reason is None or UNGATED_TOKEN not in existing_gate_reason:
        return False
    if existing_verdict == "folded" and incoming_verdict != "folded":
        return False
    return True


async def record_freshness(
    chain_id: int,
    price_date: date,
    n_prices: int,
    n_stores: int,
) -> bool:
    """Write the freshness/gate row for a just-imported (chain, date).

    Issue #129: every chain load must leave a ``cjena.fold_runs`` row so
    /v2/freshness/ can answer "podaci od DD.MM." for it. ``verdict`` is
    'folded' when the import published price rows for the date and
    'no_data' when it published none (a quiet day is lawful, NN 132/2026 —
    it renders as the ordinary staleness badge, never as an alarm, and the
    endpoint ignores non-'folded' rows). ``gate_reason`` carries the
    ungated label, so ``gate_verified`` is honestly false until the ETL
    folds the day with the real gate.

    Best-effort: any failure is logged and returned as ``False``; it never
    fails the chain import (the prices are already committed). Existing
    gate-validated rows are left untouched (see
    :func:`_freshness_row_replaceable`).

    Returns:
        True when the row situation is correct (written, refreshed, or a
        gate-validated row deliberately left standing), False when the
        write could not be attempted.
    """
    verdict = "folded" if n_prices > 0 else "no_data"
    atomic = getattr(db, "_atomic", None)
    if atomic is None:
        logger.warning(
            "Database %r does not support transactional writes; skipping "
            "the freshness row for chain %s %s — /v2/freshness/ will not "
            "show this date until a fold or scripts/backfill_freshness.py "
            "records it",
            type(db).__name__,
            chain_id,
            price_date,
        )
        return False
    try:
        async with atomic() as conn:
            existing = await conn.fetchrow(FRESHNESS_SELECT_SQL, chain_id, price_date)
            if existing is not None and not _freshness_row_replaceable(
                existing["verdict"], existing["gate_reason"], verdict
            ):
                logger.debug(
                    "Chain %s %s: existing fold_runs row (verdict=%s) is a "
                    "gate verdict; leaving it untouched",
                    chain_id,
                    price_date,
                    existing["verdict"],
                )
                return True
            await conn.execute(
                FRESHNESS_UPSERT_SQL,
                chain_id,
                price_date,
                verdict,
                FRESHNESS_GATE_LABEL,
                n_prices,
                n_stores,
            )
        return True
    except Exception:
        logger.warning(
            "Could not write the freshness row for chain %s %s; "
            "/v2/freshness/ will not show this date until a fold or "
            "scripts/backfill_freshness.py records it",
            chain_id,
            price_date,
            exc_info=True,
        )
        return False


async def update_chain_latest_price(chain_id: int, price_date: date) -> bool:
    """Advance the O(1) freshness summary for a just-imported (chain, date).

    Issue #168 (cjena-hr, S2 Speed): ``/v2/freshness/`` used to recompute
    ``max(price_date)`` per chain with a parallel sequential scan of
    ``public.prices`` (45.7M rows, measured ~4.9 s). It now reads
    ``cjena.chain_latest_price`` (one PK lookup) when that table is present
    and non-empty. This function keeps the summary current at the same
    point in the import flow as :func:`record_freshness`: every chain load
    advances the chain's newest published date.

    The write is a monotone GREATEST upsert — an import can only ever move
    a chain's newest date FORWARD (prices are appended per date), so a
    re-import of an older file never regresses the summary. It is O(1) (a
    single-row upsert), unlike a per-chain ``max()`` recompute, which is a
    full ``public.prices`` scan (~2.2 s measured) and far too slow to run
    per import.

    Best-effort, exactly like :func:`record_freshness`: any failure is
    logged and returned as ``False``; it never fails the chain import (the
    prices are already committed). A missed update leaves the summary one
    import behind until the next import or ``scripts/backfill_freshness.py``
    reseeds it — the endpoint stays correct, just marginally staler for one
    cycle.

    Returns:
        True when the summary row was written or advanced, False when the
        write could not be attempted.
    """
    atomic = getattr(db, "_atomic", None)
    if atomic is None:
        logger.warning(
            "Database %r does not support transactional writes; skipping "
            "the freshness summary for chain %s %s — /v2/freshness/ will "
            "not show this date until scripts/backfill_freshness.py "
            "records it",
            type(db).__name__,
            chain_id,
            price_date,
        )
        return False
    try:
        async with atomic() as conn:
            await conn.execute(CHAIN_LATEST_PRICE_UPSERT_SQL, chain_id, price_date)
        return True
    except Exception:
        logger.warning(
            "Could not update the freshness summary for chain %s %s; "
            "/v2/freshness/ will not show this date until the next import "
            "or scripts/backfill_freshness.py records it",
            chain_id,
            price_date,
            exc_info=True,
        )
        return False


@dataclass(frozen=True)
class PriceImportSummary:
    """What one :func:`process_prices` call published (issue #129).

    ``declared`` counts the price rows the file declared for this
    (chain, date) that the importer accepted (known products, valid
    barcodes); it is the ``prices_in`` value of the freshness row and
    stays stable across re-imports of the same file. ``inserted`` counts
    the rows that actually landed: ``add_many_prices`` is a guarded ON
    CONFLICT DO UPDATE (issue #686) whose ``IS DISTINCT FROM`` WHERE guard
    excludes unchanged rows, so the count is inserted + updated rows. A
    re-import of unchanged data still inserts nothing while the
    publication itself is unchanged. ``stores`` counts the distinct
    stores among the declared rows (the ``n_stores`` column).
    """

    inserted: int
    declared: int
    stores: int


async def read_csv(file_path: Path) -> List[Dict[str, str]]:
    """
    Read a CSV file and return a list of dictionaries.

    Args:
        file_path: Path to the CSV file.

    Returns:
        List of dictionaries where each dictionary represents a row in the CSV.
    """
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            reader = DictReader(f)
            return [row for row in reader]
    except Exception as e:
        logger.error(f"Error reading {file_path}: {e}")
        return []


async def process_stores(stores_path: Path, chain_id: int) -> dict[str, int]:
    """
    Process stores CSV and import to database.

    Args:
        stores_path: Path to the stores CSV file.
        chain_id: ID of the chain to which these stores belong.

    Returns:
        A dictionary mapping store codes to their database IDs.
    """
    logger.debug(f"Importing stores from {stores_path}")

    stores_data = await read_csv(stores_path)
    store_map = {}

    for store_row in stores_data:
        # issue #82: coordinates are optional per row. The 2026-12-06 crawl
        # archive carries no lat/lon columns at all (absent -> None); the
        # enrichment CSV carries them for 2,619 of 2,635 rows.
        lat_raw = (store_row.get("lat") or "").strip()
        lon_raw = (store_row.get("lon") or "").strip()
        store = Store(
            chain_id=chain_id,
            code=store_row["store_id"],
            type=store_row.get("type"),
            address=store_row.get("address"),
            city=store_row.get("city"),
            zipcode=store_row.get("zipcode"),
            lat=float(lat_raw) if lat_raw else None,
            lon=float(lon_raw) if lon_raw else None,
        )

        store_id = await db.add_store(store)
        store_map[store.code] = store_id

    logger.debug(f"Processed {len(stores_data)} stores")
    return store_map


def _norm(value: Any) -> str | None:
    """Normalize a metadata value the way the importer stores it (issue #43)."""
    return (value or "").strip() or None


def _metadata_differs(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """True when incoming metadata differs from the stored row (issue #43).

    Compares exactly the fields ``add_many_chain_products`` writes. Stored
    values are already normalized on the way in; incoming raw values get the
    same normalization, so plain ``!=`` is correct. ``name`` is stored raw
    (the importer does not strip it), so it compares raw-vs-raw.
    """
    return (
        stored["name"] != incoming["name"]
        or _norm(stored["brand"]) != _norm(incoming["brand"])
        or _norm(stored["category"]) != _norm(incoming["category"])
        or _norm(stored["unit"]) != _norm(incoming["unit"])
        or _norm(stored["quantity"]) != _norm(incoming["quantity"])
    )


def product_map_key(barcode: str, chain_code: str) -> str:
    """Key under which ``barcode`` resolves to a global product id (issue #35).

    The ``barcodes`` map (and ``products.ean``, which is UNIQUE) is the GLOBAL
    cross-chain product map: one key = one product shared by every chain.
    That is correct for genuine GS1/EAN codes — the same GTIN at two retailers
    IS the same product — but NOT for restricted-circulation codes (GS1 RCN:
    in-store/region codes, detected by :func:`common.barcodes.is_restricted`).
    Two retailers reusing the same internal digits for different goods must
    stay two products, so restricted codes get a chain-scoped key using the
    same ``chain:code`` synthetic convention the importer already uses for
    codes without an EAN: ``f"{chain_code}:{barcode}"``. The raw digits are
    preserved verbatim (``normalize_barcode`` leaves restricted codes
    untouched, and the scope prefix only wraps them); genuine codes are
    returned unchanged and keep their global resolution.

    Chain-scoped keys are chain-local by construction, so the same restricted
    code at two chains yields two different keys — and therefore two
    different ``products`` rows via ``db.add_ean`` (UNIQUE on ``ean``).

    Degenerate barcodes (not a valid GTIN shape, not empty, not ``:``-scoped)
    never arrive here bare: ``clean_barcode`` chain-scopes them upstream
    (issue #718), so the same raw string at two chains stays two products
    there as well.

    Args:
        barcode: The canonicalized barcode from ``clean_barcode``.
        chain_code: Code of the chain the barcode belongs to.

    Returns:
        The key to use in the ``barcodes`` map and as the ``db.add_ean``
        value for this barcode.
    """
    if is_restricted(barcode):
        return f"{chain_code}:{barcode}"
    return barcode


async def process_products(
    products_path: Path,
    chain_id: int,
    chain_code: str,
    barcodes: dict[str, int],
) -> Dict[str, int]:
    """
    Process products CSV and import to database.

    As a side effect, this function will also add any newly
    created EAN codes to the provided `barcodes` dictionary.

    Args:
        products_path: Path to the products CSV file.
        chain_id: ID of the chain to which these products belong.
        chain_code: Code of the retail chain.
        barcodes: Dictionary mapping EAN codes to global product IDs. Keyed
            by :func:`product_map_key` (issue #35): plain EANs globally,
            chain-scoped ``chain:code`` keys for restricted-circulation
            codes, which must never merge across chains.

    Returns:
        A dictionary mapping product codes to their database IDs for the chain.
    """
    logger.debug(f"Processing products from {products_path}")

    products_data = await read_csv(products_path)
    chain_product_map = await db.get_chain_product_map(chain_id)

    # Ideally the CSV would already have valid barcodes, but some older
    # archives contain invalid ones so we need to clean them up.
    def clean_barcode(data: dict[str, Any]) -> dict:
        barcode = data.get("barcode", "").strip()

        # Issue #717: an over-length raw barcode must reach the caller's
        # MAX_BARCODE_LENGTH check AS-IS so the row is skipped and logged
        # (products.ean is VARCHAR(50)). Issue #718's chain-scoping must not
        # rewrite it into a short synthetic key (``chain:product_id`` or
        # ``chain:raw``), or an over-length row would silently survive the
        # drop it used to get — e.g. a 51-digit barcode is outside the
        # valid-GTIN shape (8..14 digits) and would fall through to the
        # product_id fallback, bypassing the overflow skip entirely.
        if len(barcode) > MAX_BARCODE_LENGTH:
            return data

        if ":" in barcode:
            return data

        if 8 <= len(barcode) <= MAX_GTIN_LENGTH and barcode.isdigit():
            # Canonicalize real EANs (strip leading zeros) so zero-padded and
            # bare variants of the same GTIN map to one global product.
            data["barcode"] = normalize_barcode(barcode)
            return data

        product_id = data.get("product_id", "")
        if not product_id:
            if barcode:
                # Issue #718: degenerate raw barcode — not ":"-scoped and not
                # a valid GTIN shape (fewer than 8 digits, more than GTIN-14
                # digits, or non-numeric) — with no product_id to fall back
                # on. Pre-fix this row was returned UNCHANGED: the raw string
                # ("N/A", "0000", a name fragment, ...) survived as the
                # barcode, flowed through product_map_key unscoped
                # (is_restricted is False for such strings) and reached
                # db.add_ean as a GLOBAL cross-chain key, so the same raw
                # string at two chains merged into one product. Chain-scope
                # it instead (the same synthetic chain:code convention
                # restricted codes get, #35): the same raw string at two
                # chains stays two products. Chosen over dropping the row:
                # non-destructive — the row and its prices still import,
                # just confined to this chain — and the warning keeps the
                # loss of global identity visible (cjena-hr#717 logging
                # pattern).
                logger.warning(
                    f"Product has degenerate barcode {barcode!r} and no "
                    f"product_id; chain-scoping to {chain_code}:{barcode} "
                    f"to prevent a cross-chain merge"
                )
                data["barcode"] = f"{chain_code}:{barcode}"
                return data
            logger.warning(f"Product has no barcode: {data}")
            return data

        # Construct a chain-specific barcode
        data["barcode"] = f"{chain_code}:{product_id}"
        return data

    existing = await db.get_chain_products(chain_id)

    # Issue #100 P2: dedupe WITHIN the file FIRST (last row per code wins),
    # BEFORE the unchanged-row filter below. The filter compares each row
    # against the STORED row; with the old order (filter first, dedupe last)
    # a stale earlier duplicate (B) passed the filter because it differs from
    # the stored row, and the dedupe then kept it — so B was written OVER the
    # stored row even though the file's own later row (A) was identical to it
    # and should have confirmed "unchanged". Deduping first makes the filter
    # see only the winning row. This also keeps ON CONFLICT DO UPDATE safe:
    # two rows of the same statement must not affect the same conflict key
    # ("cannot affect row a second time"), which the old bare DO NOTHING
    # silently tolerated (issue #65 territory).
    by_code: dict[str, dict[str, Any]] = {}
    # Issue #717: the over-length skip below used to be a bare `continue` —
    # no log line, no counter — so the row vanished from the catalog and from
    # every summary with no trace of why. The skip behavior is unchanged
    # (products.ean is VARCHAR(50)); each drop is now logged and counted so
    # an operator can see WHY rows are missing.
    skipped_barcode_overflow = 0
    # cjena-hr#845 (S2, data): known chain sample-slot EANs (see
    # common.barcodes.KNOWN_SAMPLE_EANS). The importer is the mapper
    # chokepoint every chain's archive passes through, so a blocklist here
    # covers ntl, studenac and any future chain at once — no per-adapter
    # change needed for codes whose evidence is the EAN itself.
    skipped_sample_ean = 0
    # cjena-hr#845 (S2, data): Bipa's internal POS test articles, dropped by
    # name at the chokepoint too. The crawler-side keep_row (#162) only cleans
    # FRESH crawls; an archive crawled before that filter existed still carries
    # them, and the re-import path re-reads it. The anchored pattern is
    # measured bipa-only (common.test_articles), so scoping to chain "bipa"
    # keeps other chains' real TEST-named products (antigen/ovulation/aquarium
    # tests) untouched.
    skipped_test_article = 0
    # cjena-hr#845 (S2, data): all-zero-barcode sample slots, dropped for the
    # chains measured to use them as slots (ALL_ZERO_SAMPLE_CHAINS). Same
    # re-import rationale as the test-article filter; scoped because other
    # chains publish all-zeros for real products.
    skipped_all_zero = 0
    for p in products_data:
        cp = clean_barcode(p)
        if is_known_sample_ean(cp["barcode"]):
            skipped_sample_ean += 1
            logger.warning(
                f"Chain {chain_code!r}: skipped product "
                f"{cp.get('product_id', '')!r} {cp.get('name', '')!r} - "
                f"barcode {cp['barcode']!r} is a known chain sample slot "
                f"(cjena-hr#845)."
            )
            continue
        if chain_code == "bipa" and is_bipa_test_article(cp.get("name", "")):
            skipped_test_article += 1
            logger.warning(
                f"Chain {chain_code!r}: skipped product "
                f"{cp.get('product_id', '')!r} {cp.get('name', '')!r} - "
                f"internal test article (cjena-hr#845)."
            )
            continue
        if chain_code in ALL_ZERO_SAMPLE_CHAINS and is_all_zero_barcode(cp["barcode"]):
            skipped_all_zero += 1
            logger.warning(
                f"Chain {chain_code!r}: skipped product "
                f"{cp.get('product_id', '')!r} {cp.get('name', '')!r} - "
                f"barcode {cp['barcode']!r} is an all-zero sample slot "
                f"(cjena-hr#845)."
            )
            continue
        if len(cp["barcode"]) > MAX_BARCODE_LENGTH:
            skipped_barcode_overflow += 1
            logger.warning(
                f"Chain {chain_code!r}: skipped product "
                f"{cp.get('product_id', '')!r} - barcode length "
                f"{len(cp['barcode'])} exceeds MAX_BARCODE_LENGTH "
                f"({MAX_BARCODE_LENGTH})."
            )
            continue
        by_code[cp["product_id"]] = cp  # last row per code wins

    # Issue #43: hand the database NEW-OR-CHANGED rows, not only new ones.
    # The old filter (``product_id not in chain_product_map``) dropped every
    # row whose code already existed, so a corrected name/brand/unit/quantity
    # in a re-imported archive was silently discarded before the database ever
    # saw it. add_many_chain_products now does a guarded DO UPDATE, so changed
    # rows land and unchanged rows are no-ops.
    to_write: list[dict[str, Any]] = []
    for cp in by_code.values():
        code = cp["product_id"]  # the CSV "product_id" column is the chain code
        cur = existing.get(code)
        if cur is None:
            to_write.append(cp)
            continue

        # Issue #35: restricted-circulation codes resolve chain-scoped, so
        # the stored row is compared against the chain's own product, never
        # against another chain's global merge of the same digits.
        incoming_product_id = barcodes.get(product_map_key(cp["barcode"], chain_code))
        if incoming_product_id is None or incoming_product_id != cur["product_id"]:
            # The barcode changed (or is new): this code now points at a
            # different global product, so the row must be updated.
            to_write.append(cp)
            continue

        if _metadata_differs(cur, cp):
            to_write.append(cp)

    if not to_write:
        return chain_product_map

    logger.debug(
        f"Found {len(to_write)} new-or-changed products out of {len(products_data)} total"
    )

    n_new_barcodes = 0
    for product in to_write:
        # Issue #35: the map key (and the products.ean value) is chain-scoped
        # for restricted-circulation codes, so the same internal digits at two
        # chains create two products rows instead of merging into one.
        key = product_map_key(product["barcode"], chain_code)
        if key in barcodes:
            continue

        global_product_id = await db.add_ean(key)
        barcodes[key] = global_product_id
        n_new_barcodes += 1

    if n_new_barcodes:
        logger.debug(f"Added {n_new_barcodes} new barcodes to global products")

    products_to_create = []
    for product in to_write:
        barcode = product["barcode"]
        code = product["product_id"]
        # Same chain-scoped key as the add_ean loop above.
        global_product_id = barcodes[product_map_key(barcode, chain_code)]

        products_to_create.append(
            ChainProduct(
                chain_id=chain_id,
                product_id=global_product_id,
                code=code,
                name=product["name"],
                brand=(product["brand"] or "").strip() or None,
                category=(product["category"] or "").strip() or None,
                unit=(product["unit"] or "").strip() or None,
                quantity=(product["quantity"] or "").strip() or None,
            )
        )

    n_inserts = await db.add_many_chain_products(products_to_create)
    # Issue #717: surface the over-length skip counter in the import summary
    # so dropped rows are accounted for where to_write/shortfall is reported.
    if skipped_barcode_overflow:
        logger.warning(
            f"Chain {chain_code!r}: skipped {skipped_barcode_overflow} product "
            f"row(s) with barcode longer than MAX_BARCODE_LENGTH "
            f"({MAX_BARCODE_LENGTH}); not included in to_write or the shortfall "
            f"check below."
        )
    if skipped_sample_ean:
        logger.warning(
            f"Chain {chain_code!r}: skipped {skipped_sample_ean} product "
            f"row(s) with a known sample-slot EAN (cjena-hr#845)."
        )
    if skipped_test_article:
        logger.warning(
            f"Chain {chain_code!r}: skipped {skipped_test_article} product "
            f"row(s) that are internal test articles (cjena-hr#845)."
        )
    if skipped_all_zero:
        logger.warning(
            f"Chain {chain_code!r}: skipped {skipped_all_zero} product "
            f"row(s) with an all-zero sample-slot barcode (cjena-hr#845)."
        )
    if n_inserts != len(to_write):
        # to_write holds only new-or-changed rows (no-ops were filtered out),
        # so any shortfall is a real anomaly: rows that should have been
        # written but were not. Rows dropped before to_write (over-length
        # barcodes, sample-slot EANs, test articles, all-zero slots) never
        # entered it, so the shortfall warning names them explicitly (issue
        # #717) to keep the accounting honest.
        pre_drop_counts = [
            (note, count)
            for note, count in (
                (
                    f"barcode longer than {MAX_BARCODE_LENGTH} chars",
                    skipped_barcode_overflow,
                ),
                ("known sample-slot EAN", skipped_sample_ean),
                ("internal test article", skipped_test_article),
                ("all-zero sample-slot barcode", skipped_all_zero),
            )
            if count
        ]
        if pre_drop_counts:
            total_skipped = sum(count for _, count in pre_drop_counts)
            detail = "; ".join(f"{count} {note}" for note, count in pre_drop_counts)
            dropped_note = f" ({total_skipped} row(s) were skipped earlier: {detail}.)"
        else:
            dropped_note = ""
        logger.warning(
            f"Expected to write {len(to_write)} chain products (new or changed), "
            f"but {n_inserts} rows were inserted or updated.{dropped_note}"
        )
    logger.debug(f"Imported {len(to_write)} new-or-changed chain products")

    chain_product_map = await db.get_chain_product_map(chain_id)
    return chain_product_map


async def process_prices(
    price_date: date,
    prices_path: Path,
    chain_id: int,
    store_map: dict[str, int],
    chain_product_map: dict[str, int],
) -> PriceImportSummary:
    """
    Process prices CSV and import to database.

    Args:
        price_date: The date for which the prices are valid.
        prices_path: Path to the prices CSV file.
        chain_id: ID of the chain to which these prices belong.
        store_map: Dictionary mapping store codes to their database IDs.
        chain_product_map: Dictionary mapping product codes to their database IDs.

    Returns:
        A :class:`PriceImportSummary` with the number of prices inserted,
        the number the file declared for this (chain, date), and the number
        of distinct stores among them (issue #129 freshness row inputs).
    """
    logger.debug(f"Reading prices from {prices_path}")

    prices_data = await read_csv(prices_path)

    # Create price objects
    prices_to_create = []

    logger.debug(f"Found {len(prices_data)} price entries, preparing to import")

    def clean_price(value: str) -> Decimal | None:
        if value is None:
            return None
        value = value.strip()
        if value == "":
            return None
        dval = Decimal(value)
        if dval == 0:
            return None
        return dval

    def clean_date(value: str | None) -> date | None:
        value = (value or "").strip()
        return date.fromisoformat(value) if value else None

    for price_row in prices_data:
        store_id = store_map[price_row["store_id"]]
        product_id = chain_product_map.get(price_row["product_id"])
        if product_id is None:
            # Price for a product that wasn't added, perhaps because the
            # barcode is invalid
            logger.warning(
                f"Skipping price for unknown product {price_row['product_id']}"
            )
            continue

        prices_to_create.append(
            Price(
                chain_product_id=product_id,
                store_id=store_id,
                price_date=price_date,
                regular_price=Decimal(price_row["price"]),
                special_price=clean_price(price_row.get("special_price") or ""),
                unit_price=clean_price(price_row["unit_price"]),
                best_price_30=clean_price(price_row["best_price_30"]),
                anchor_price=clean_price(price_row["anchor_price"]),
                # Added to the archive later, so older archives don't have them
                available={"1": True, "0": False}.get(
                    (price_row.get("available") or "").strip()
                ),
                special_sale_type=(price_row.get("special_sale_type") or "").strip()
                or None,
                anchor_price_date=clean_date(price_row.get("anchor_price_date")),
                # Provenance columns added by crawler #110; older archives
                # don't carry them, so .get() keeps those imports working.
                source_file=(price_row.get("source_file") or "").strip() or None,
                source_row=(price_row.get("source_row") or "").strip() or None,
                published_date=clean_date(price_row.get("published_date")),
                source_url=(price_row.get("source_url") or "").strip() or None,
            )
        )

    logger.debug(f"Importing {len(prices_to_create)} prices")
    n_inserted = await db.add_many_prices(prices_to_create)
    return PriceImportSummary(
        inserted=n_inserted,
        declared=len(prices_to_create),
        stores=len({p.store_id for p in prices_to_create}),
    )


async def process_chain(
    price_date: date,
    chain_dir: Path,
    barcodes: dict[str, int],
) -> None:
    """
    Process a single retail chain and import its data.

    The expected directory structure and CSV columns are documented in
    `crawler/store/archive_info.txt`.

    Note: updates the `barcodes` dictionary with any new EAN codes found
    (see the `process_products` function).

    Args:
        price_date: The date for which the prices are valid.
        chain_dir: Path to the directory containing the chain's CSV files.
        barcodes: Dictionary mapping EAN codes to global product IDs.

    """
    code = chain_dir.name

    stores_path = chain_dir / "stores.csv"
    if not stores_path.exists():
        logger.warning(f"No stores.csv found for chain {code}")
        return

    products_path = chain_dir / "products.csv"
    if not products_path.exists():
        logger.warning(f"No products.csv found for chain {code}")
        return

    prices_path = chain_dir / "prices.csv"
    if not prices_path.exists():
        logger.warning(f"No prices.csv found for chain {code}")
        return

    logger.debug(f"Processing chain: {code}")

    chain = Chain(code=code)
    chain_id = await db.add_chain(chain)

    store_map = await process_stores(stores_path, chain_id)
    chain_product_map = await process_products(products_path, chain_id, code, barcodes)

    summary = await process_prices(
        price_date,
        prices_path,
        chain_id,
        store_map,
        chain_product_map,
    )

    # Issue #129: every chain load records its freshness/gate row, so
    # /v2/freshness/ can answer "podaci od DD.MM." for this chain. Best
    # effort: record_freshness logs and swallows its own failures — the
    # prices are already committed and must not be rolled back by a
    # bookkeeping-row error.
    await record_freshness(chain_id, price_date, summary.declared, summary.stores)

    # Issue #168 (cjena-hr, S2 Speed): keep the O(1) freshness summary
    # current at the same point in the flow, so /v2/freshness/ can answer
    # from cjena.chain_latest_price (a PK lookup) instead of rescanning
    # public.prices (~4.9 s). Only advance the summary when the file
    # actually published prices for this date (declared > 0): a quiet day
    # (no rows) must not claim a date the chain never published. Best
    # effort, exactly like record_freshness above — a summary-write error
    # is logged, never rolls back the committed prices.
    if summary.declared > 0:
        await update_chain_latest_price(chain_id, price_date)

    logger.info(f"Imported {summary.inserted} new-or-changed prices for {code}")


async def import_archive(path: Path, compute_stats_flag: bool = True) -> list[str]:
    """
    Import data from all chain directories in the given zip archive.

    Returns:
        Codes of the chains that failed to import.
    """
    try:
        price_date = datetime.strptime(path.stem, "%Y-%m-%d")
    except ValueError:
        logger.error(f"`{path.stem}` is not a valid date in YYYY-MM-DD format")
        return []

    with TemporaryDirectory() as temp_dir:
        logger.debug(f"Extracting archive {path} to {temp_dir}")
        with zipfile.ZipFile(path, "r") as zip_ref:
            zip_ref.extractall(temp_dir)
        return await _import(Path(temp_dir), price_date, compute_stats_flag)


async def import_directory(path: Path, compute_stats_flag: bool = True) -> list[str]:
    """
    Import data from all chain directories in the given directory.

    Returns:
        Codes of the chains that failed to import.
    """
    if not path.is_dir():
        logger.error(f"`{path}` does not exist or is not a directory")
        return []

    try:
        price_date = datetime.strptime(path.name, "%Y-%m-%d")
    except ValueError:
        logger.error(
            f"Directory `{path.name}` is not a valid date in YYYY-MM-DD format"
        )
        return []

    return await _import(path, price_date, compute_stats_flag)


async def _import(
    path: Path, price_date: datetime, compute_stats_flag: bool = True
) -> list[str]:
    """
    Import all chain directories in `path`, then compute the stats.

    A chain that fails is logged and skipped, so that it does not stop the
    other chains and the stats.

    Returns:
        Codes of the chains that failed to import.
    """
    chain_dirs = [d.resolve() for d in path.iterdir() if d.is_dir()]
    if not chain_dirs:
        logger.warning(f"No chain directories found in {path}")
        return []

    logger.debug(f"Importing {len(chain_dirs)} chains from {path}")

    t0 = time()

    barcodes = await db.get_product_barcodes()
    failed = []
    for chain_dir in chain_dirs:
        try:
            await process_chain(price_date, chain_dir, barcodes)
        except Exception:
            logger.exception(f"Failed to import chain {chain_dir.name}")
            failed.append(chain_dir.name)

    dt = int(time() - t0)
    logger.info(f"Imported {len(chain_dirs) - len(failed)} chains in {dt} seconds")
    if failed:
        logger.error(f"Failed to import {len(failed)} chain(s): {', '.join(failed)}")

    if compute_stats_flag:
        await compute_stats(price_date)
    else:
        logger.debug(f"Skipping statistics computation for {price_date:%Y-%m-%d}")

    return failed


async def main() -> int:
    """
    Import price data from directories or zip archives.

    This script expects the directories to be named in the format YYYY-MM-DD,
    containing subdirectories for each retail chain. Each chain directory
    should contain CSV files named `stores.csv`, `products.csv`, and `prices.csv`.
    The CSV files should follow the structure documented in
    `crawler/store/archive_info.txt`.

    Zip archives should be named YYYY-MM-DD.zip and contain the same resources
    as directories described above.

    Database connection settings are loaded from the service configuration, see
    `service/config.py` for details.

    A chain that fails to import is logged and skipped; the other chains and
    the stats are still imported, and the exit status is 1.
    """
    parser = argparse.ArgumentParser(
        description=main.__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "paths",
        type=Path,
        help="One or more directories or zip archives containing price data",
        nargs="+",
    )
    parser.add_argument(
        "-s",
        "--skip-stats",
        action="store_true",
        help="Skip computing chain stats",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s:%(name)s:%(levelname)s:%(message)s",
    )

    compute_stats_flag = not args.skip_stats

    await db.connect()

    failed = []
    try:
        await db.create_tables()

        for path in args.paths:
            if path.is_dir():
                failed += await import_directory(path, compute_stats_flag)
            elif path.suffix.lower() == ".zip":
                failed += await import_archive(path, compute_stats_flag)
            else:
                logger.error(f"Path `{path}` is neither a directory nor a zip archive.")
    finally:
        await db.close()

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
