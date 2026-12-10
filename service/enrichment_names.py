"""Lazy, cached loader for the enrichment product names table (RC7-T2, #296).

Reads ``enrichment/products.csv`` (columns ``barcode,brand,name,unit,quantity``)
at most once per process and exposes it keyed by :func:`global_ean_key`, so
callers can ask "what brand/name does the enrichment file carry for this EAN?"
without a database round trip. This is the epic #268 tier-(b) in-process
enrichment table; cr#297 (display_name emission) builds on this loader.

Contract (ticket #296):

* LAZY — nothing is read at import time; the file is read on the first call
  that needs the table;
* CACHED — one read per process per file; later calls return the same object
  and do not re-read, even if the file changed on disk afterwards;
* MISSING-FILE SAFE — an absent (or unreadable) file yields an empty table,
  never an exception, so callers degrade to current behaviour;
* HEADER-VALID — a file missing any required column (``barcode``, ``brand``,
  ``name``) is malformed and also yields an empty table (Luna FIX on #347).

Keying: rows are keyed by ``global_ean_key(barcode)`` — the shared,
globally-scoped barcode key (leading zeros stripped; restricted-circulation,
all-zero and non-numeric codes carry no global key and are skipped).
Duplicate keys: the LAST row wins (the file is operator-curated; a later
correction overrides an earlier row).

Values are stored as written in the CSV, stripped of surrounding whitespace;
an empty brand stays an empty string (callers decide what "no brand" means).
"""

from __future__ import annotations

import csv
import logging
import threading
from pathlib import Path

from common.barcodes import global_ean_key

logger = logging.getLogger(__name__)

#: Repo-root default location of the enrichment file.
DEFAULT_ENRICHMENT_CSV: Path = (
    Path(__file__).resolve().parents[1] / "enrichment" / "products.csv"
)

#: Columns every row of the file must carry; a file missing any of them is
#: malformed (Luna FIX on PR #347) and degrades to an empty table.
_REQUIRED_COLUMNS = ("barcode", "brand", "name")

_lock = threading.Lock()
#: Resolved path -> table. Published tables are never mutated after insertion,
#: so lock-free reads of an already-published entry are safe.
_cache: dict[Path, dict[str, tuple[str, str]]] = {}


def _read_table(path: Path) -> dict[str, tuple[str, str]]:
    """Read the CSV into a ``key -> (brand, name)`` table.

    Any failure (missing file, unreadable file, malformed CSV — including a
    missing required column) degrades to an empty table and is logged; the
    loader never raises (ticket: missing-file safe, never an error).
    """
    table: dict[str, tuple[str, str]] = {}
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            missing = [
                column
                for column in _REQUIRED_COLUMNS
                if column not in (reader.fieldnames or [])
            ]
            if missing:
                logger.warning(
                    "enrichment names file %s is malformed: missing required "
                    "column(s) %s",
                    path,
                    ", ".join(missing),
                )
                return {}
            for row in reader:
                key = global_ean_key(row.get("barcode"))
                if key is None:
                    continue
                table[key] = (
                    (row.get("brand") or "").strip(),
                    (row.get("name") or "").strip(),
                )
    except (OSError, UnicodeError, csv.Error) as exc:
        logger.warning("enrichment names file unreadable (%s): %s", path, exc)
        return {}
    return table


def enrichment_names_table(path: Path | None = None) -> dict[str, tuple[str, str]]:
    """Return the enrichment names table ``global_ean_key -> (brand, name)``.

    The table is loaded at most once per process per file (lazy + cached).
    A missing or unreadable file yields an empty table, never an error.
    The returned mapping must be treated as read-only.
    """
    target = DEFAULT_ENRICHMENT_CSV if path is None else Path(path)
    cached = _cache.get(target)
    if cached is not None:
        return cached
    with _lock:
        # Re-check under the lock: another thread may have loaded meanwhile.
        cached = _cache.get(target)
        if cached is None:
            cached = _read_table(target)
            _cache[target] = cached
    return cached


def lookup_enrichment_name(
    ean: str | None, path: Path | None = None
) -> tuple[str, str] | None:
    """Return ``(brand, name)`` for ``ean`` from the enrichment table.

    ``None`` when the code carries no global EAN key or the table has no row
    for it (including the missing-file case, where the table is empty).
    """
    key = global_ean_key(ean)
    if key is None:
        return None
    return enrichment_names_table(path).get(key)


def reset_enrichment_names_cache() -> None:
    """Drop the process cache; the next call re-reads the file.

    Intended for tests and process-level reloads, not for the request path.
    """
    with _lock:
        _cache.clear()
