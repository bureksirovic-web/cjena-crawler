"""Cached loader for the Croatian name tables under ``service/data/hr/``.

RC7-T1a (cjena-crawler#294), part of epic #268. Reads the reviewed
reference tables the display-name pipeline needs:

* ``abbrev_hr.tsv`` — abbreviation expansions (``key <TAB> expansion
  <TAB> example``; the example column is optional);
* ``diacritics_hr.tsv`` — ASCII → diacritic restoration (``ascii <TAB>
  correct``);
* ``keep_case.tsv`` — tokens preserved verbatim in display names (one
  token per line, no header);
* ``chain_tags.tsv`` — chain-specific tags (two-column ``key <TAB>
  value`` shape). INTENTIONALLY ABSENT until a later epic part owns it:
  a missing file degrades to an empty table, never a crash.

Contract (ticket cr#294):

* MISSING-FILE SAFE — an absent file yields an empty table plus exactly
  one WARNING log line; the loader never raises for a missing file;
* STRICT on present files — duplicate keys and empty expansions/fields
  are rejected with a clear ``ValueError`` naming the offending key;
* CACHED — parsed results live in a module-level cache keyed by path +
  file size + mtime, so repeated loads do not re-read unchanged files; a
  cache hit returns the SAME object, and its mappings are read-only
  proxies (``types.MappingProxyType``): mutation raises ``TypeError``,
  so a caller cannot leak changes into later loads (Luna FIX on #361).
  Size is part of the key because a file can be rewritten while
  retaining its mtime; a same-size rewrite with a restored mtime is not
  detected — accepted trade-off, the tables are operator-curated and
  tiny.

TSV format rules: lines starting with ``#`` are comments and are
skipped; the first non-comment line may be a header row whose first
field matches the table's column name (``abbrev`` / ``ascii``) and is
skipped; blank lines are skipped. ``keep_case`` tokens are preserved
verbatim (surrounding whitespace stripped, casing untouched).

This module owns data loading ONLY — no display-name logic lives here
(:mod:`service.product_names` owns that, and this ticket must not
change it).
"""

from __future__ import annotations

import csv
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

logger = logging.getLogger(__name__)

#: Repo-root default location of the name tables.
DEFAULT_DATA_DIR: Path = Path(__file__).resolve().parents[1] / "service" / "data" / "hr"

#: Table file names the loader reads (stems; each is ``<stem>.tsv``).
#: ``chain_tags`` is intentionally absent until a later epic part owns it.
TABLE_FILES: tuple[str, ...] = (
    "abbrev_hr",
    "diacritics_hr",
    "keep_case",
    "chain_tags",
)

#: First-field value that marks the header row of a two/three-column
#: table (``None`` = the table has no header row). ``chain_tags`` has no
#: landed format yet (a later epic part owns it); ``tag`` is the
#: tentative header guard.
_HEADER_FIELDS: dict[str, str | None] = {
    "abbrev_hr": "abbrev",
    "diacritics_hr": "ascii",
    "keep_case": None,
    "chain_tags": "tag",
}

_lock = threading.Lock()
#: (directory, per-file (name, size, mtime_ns)-or-None stamps) -> tables.
#: Published entries are never mutated after insertion, so lock-free
#: reads of an already-cached entry are safe.
_cache: dict[
    tuple[Path, tuple[tuple[str, int | None, int | None], ...]], "NameTables"
] = {}


@dataclass(frozen=True)
class NameTables:
    """The parsed name tables; every mapping is a read-only proxy.

    The mapping fields are ``types.MappingProxyType`` views (Luna FIX on
    #361): mutating one raises ``TypeError``, so a caller cannot alter a
    cached table and leak the change into later loads. ``keep_case`` is
    an immutable ``frozenset``.

    ``abbrev`` maps an abbreviation token to its expansion;
    ``abbrev_examples`` records the optional example (traceability)
    column for the rows that carry one; ``diacritics`` maps an ASCII
    spelling to its diacritic form; ``keep_case`` holds the tokens
    preserved verbatim in display names; ``chain_tags`` is empty until
    a later epic part lands ``chain_tags.tsv``.
    """

    abbrev: Mapping[str, str]
    abbrev_examples: Mapping[str, str]
    diacritics: Mapping[str, str]
    keep_case: frozenset[str]
    chain_tags: Mapping[str, str]


def _read_rows(path: Path) -> list[list[str]]:
    """Non-comment, non-blank rows of a TSV file.

    ``#`` lines are comments; a line whose fields are all empty once
    stripped is blank; everything else is a data row (tab-split).
    """
    rows: list[list[str]] = []
    with path.open(encoding="utf-8-sig", newline="") as source:
        for line in source:
            # Luna FIX on #361: strip leading whitespace before the '#'
            # check, or an indented comment ("  # note") leaks in as data.
            if line.lstrip().startswith("#"):
                continue
            row = next(csv.reader([line], delimiter="\t"))
            if row and all(not field.strip() for field in row):
                continue
            rows.append(row)
    return rows


def _body_rows(path: Path, stem: str) -> list[list[str]]:
    """Rows after the optional header row.

    The header is the FIRST non-comment line and is skipped only when
    its first field matches the table's column name (``_HEADER_FIELDS``).
    """
    rows = _read_rows(path)
    header_field = _HEADER_FIELDS[stem]
    if header_field is not None and rows and rows[0][0].strip() == header_field:
        rows = rows[1:]
    return rows


def _missing_warning(path: Path) -> None:
    """The single WARNING a missing table file logs (never an exception)."""
    logger.warning("name table %s missing; using an empty table", path)


def _load_abbrev(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Abbreviation table: ``key -> expansion`` plus optional examples.

    Rejects an empty key/expansion, a duplicate key, and a row with
    fewer than 2 or more than 3 fields.
    """
    abbreviations: dict[str, str] = {}
    examples: dict[str, str] = {}
    for row in _body_rows(path, "abbrev_hr"):
        if len(row) not in (2, 3):
            raise ValueError(
                f"{path}: expected 2 or 3 fields (abbrev, expansion, "
                f"example), got {len(row)}"
            )
        key, expansion = row[0].strip(), row[1].strip()
        if not key or not expansion:
            raise ValueError(f"{path}: empty abbreviation or expansion in {row!r}")
        if key in abbreviations:
            raise ValueError(f"{path}: duplicate abbreviation {key!r}")
        abbreviations[key] = expansion
        if len(row) == 3 and row[2].strip():
            examples[key] = row[2].strip()
    return abbreviations, examples


def _load_pair_table(path: Path, stem: str) -> dict[str, str]:
    """Two-column table (``key <TAB> value``); rejects empty/duplicate keys."""
    table: dict[str, str] = {}
    for row in _body_rows(path, stem):
        if len(row) != 2:
            raise ValueError(f"{path}: expected 2 fields (key, value), got {len(row)}")
        key, value = row[0].strip(), row[1].strip()
        if not key or not value:
            raise ValueError(f"{path}: empty key or value in row {row!r}")
        if key in table:
            raise ValueError(f"{path}: duplicate key {key!r}")
        table[key] = value
    return table


def _load_keep_case(path: Path) -> frozenset[str]:
    """One token per line, preserved verbatim (whitespace stripped).

    Rejects an empty token, a duplicate token, and a line with more
    than one field.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for row in _body_rows(path, "keep_case"):
        if len(row) != 1:
            raise ValueError(
                f"{path}: expected 1 field per line (a keep_case token), got {len(row)}"
            )
        token = row[0].strip()
        if not token:
            raise ValueError(f"{path}: empty keep_case token in {row!r}")
        if token in seen:
            raise ValueError(f"{path}: duplicate keep_case token {token!r}")
        seen.add(token)
        tokens.append(token)
    return frozenset(tokens)


def _file_stamp(directory: Path, stem: str) -> tuple[str, int | None, int | None]:
    """(stem, size, mtime_ns) for the cache key; ``(stem, None, None)``
    when the file is absent.

    Luna FIX on #361: size is part of the key because a file can be
    rewritten while retaining its mtime; mtime alone would then serve a
    stale parse.
    """
    path = directory / f"{stem}.tsv"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return (stem, None, None)
    return (stem, stat.st_size, stat.st_mtime_ns)


def load_tables(data_dir: Path | None = None) -> NameTables:
    """Load all four name tables from ``data_dir`` (default: repo data dir).

    A missing file degrades to an empty table plus exactly one WARNING
    log line (never an exception); a present file with duplicate keys or
    empty expansions/fields raises ``ValueError``. Results are cached by
    path + size + mtime: an unchanged file is parsed at most once, and a cache
    hit returns the SAME :class:`NameTables` object. The returned
    mappings are read-only proxies (``types.MappingProxyType``):
    mutating one raises ``TypeError``.
    """
    directory = DEFAULT_DATA_DIR if data_dir is None else Path(data_dir).resolve()
    key = (directory, tuple(_file_stamp(directory, stem) for stem in TABLE_FILES))
    cached = _cache.get(key)
    if cached is not None:
        return cached

    abbrev_path = directory / "abbrev_hr.tsv"
    try:
        abbrev, examples = _load_abbrev(abbrev_path)
    except FileNotFoundError:
        _missing_warning(abbrev_path)
        abbrev, examples = {}, {}

    diacritics_path = directory / "diacritics_hr.tsv"
    try:
        diacritics = _load_pair_table(diacritics_path, "diacritics_hr")
    except FileNotFoundError:
        _missing_warning(diacritics_path)
        diacritics = {}

    keep_case_path = directory / "keep_case.tsv"
    try:
        keep_case = _load_keep_case(keep_case_path)
    except FileNotFoundError:
        _missing_warning(keep_case_path)
        keep_case = frozenset()

    chain_tags_path = directory / "chain_tags.tsv"
    try:
        chain_tags = _load_pair_table(chain_tags_path, "chain_tags")
    except FileNotFoundError:
        # Intentionally absent until a later epic part of #268 owns it.
        _missing_warning(chain_tags_path)
        chain_tags = {}

    # Luna FIX on #361: wrap the mappings in read-only proxies before
    # caching. ``NameTables`` is frozen, which prevents attribute
    # REBINDING but not dict mutation; a plain dict would let a caller
    # mutate the cached object and leak the change into every later
    # cache hit. ``MappingProxyType`` is a zero-copy read-only view:
    # mutation raises ``TypeError``. ``keep_case`` is already an
    # immutable ``frozenset``.
    tables = NameTables(
        abbrev=MappingProxyType(abbrev),
        abbrev_examples=MappingProxyType(examples),
        diacritics=MappingProxyType(diacritics),
        keep_case=keep_case,
        chain_tags=MappingProxyType(chain_tags),
    )
    with _lock:
        _cache[key] = tables
    return tables


def reset_cache() -> None:
    """Drop the module-level cache (test isolation hook)."""
    with _lock:
        _cache.clear()
