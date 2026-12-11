#!/usr/bin/env python3
"""Offline CLASSLA lemmatisation batch for #314 (RC2 search relevance).

Lemmatises every ``chain_products.name`` with the CLASSLA Croatian
lemmatiser (standard models, CPU) and stores:

* ``public.product_name_lemmas`` — lemma list per listing (what the
  search SQL matches against);
* ``public.query_lemma_lookup`` — surface token -> lemma map (what query
  tokens resolve through at query time; built by expanding the bundled
  Croatian dictionary's morphological rules into the inflected surface
  forms that product-name tokens alone would not carry). One surface may
  carry MULTIPLE lemmas — the table's key is the (surface, lemma) pair
  (Luna review FIX round 8, PR #396; migration
  2026-12-11_name_lemma_multi.sql).

Re-runnable by design (Luna BLOCK round 2, PR #396): a listing is
re-lemmatised when it has no lemma row yet OR its stored ``name_hash``
differs from ``md5(name)`` (the product was renamed), lemma rows for
deleted listings are removed, and ``query_lemma_lookup`` is REPLACED in
one transaction so stale dictionary data cannot linger.

The searchable text is ``chain_products.name`` (search matches it via
MATCH_EXPR_SQL); ``products.display_name`` is built offline from the same
retailer listings (#889), so the lemma coverage spans the display-name
content. CLASSLA runs ONLY here — never in the request path.

Fail-closed DSN guard: the script refuses to run against the production
database ``cjena`` unless ``--allow-cjena`` is passed (the lane rules keep
agents off prod; the nightly operator job is the intended prod caller).

Usage (scratch/CI/test DB):
    CJENA_NAME_LEMMAS_DSN=postgresql://... python scripts/backfill_name_lemmas.py --dsn ...

The CLASSLA models live outside the repo (rig:
/mnt/e/cjena/opendata/wordtools/classla_resources/); point
CLASSLA_RESOURCES_DIR at them or let classla download. Requires the
optional ``lemmas`` extra: ``uv sync --extra lemmas``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import multiprocessing as mp
import os
import sys
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

# Make the repo root importable when the script is run directly
# (``python scripts/backfill_name_lemmas.py`` puts scripts/ on sys.path,
# not the repo root). Same pattern as backfill_freshness.py.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from service.listing_queries import fold_name  # noqa: E402

_RESOURCES_DIR = os.environ.get("CLASSLA_RESOURCES_DIR")


def _worker_init(resources_dir: str | None) -> None:
    """Load the CLASSLA pipeline once per worker process (CPU only)."""
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("CLASSLA_RESOURCES_DIR", resources_dir or "")
    global _NLP, _torch
    import torch  # type: ignore

    torch.set_num_threads(1)
    _torch = torch
    import classla  # type: ignore  # noqa: PLC0415 — heavy import, worker-side only

    kwargs: dict[str, Any] = {"use_gpu": False, "logging_level": "ERROR"}
    if resources_dir:
        kwargs["dir"] = resources_dir
    _NLP = classla.Pipeline(lang="hr", processors="tokenize,pos,lemma", **kwargs)


_NLP: Any = None
_torch: Any = None


def _worker_chunk(names: list[tuple[int, str]]) -> list[tuple[int, list[str], str]]:
    """Lemmatise one chunk; returns (id, folded-lemma-list, name) per name.

    The name is carried through so the upsert can store its md5 as the
    refresh hash (Luna BLOCK finding 1, PR #396). Every input row yields an
    output row — even a name that lemmatises to no lemma gets an empty
    array — so the stored hash converges and the batch is re-runnable. The
    old code skipped lemma-less names, so they were re-lemmatised on every
    run and never recorded a hash.
    """
    out: list[tuple[int, list[str], str]] = []
    for row_id, name in names:
        doc = _NLP(name)
        lemmas: list[str] = []
        seen: set[str] = set()
        for tok in doc.iter_tokens():
            for d in tok.to_dict():
                lem = d.get("lemma")
                if not lem:
                    continue
                folded = fold_name(lem.strip().lower())
                if not folded or folded in seen:
                    continue
                seen.add(folded)
                lemmas.append(folded)
        out.append((row_id, lemmas, name))
    return out


def _dsn_dbname(dsn: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return (parsed.path or "/").lstrip("/")


# --- Refresh SQL (Luna BLOCK finding 1, PR #396) ---------------------------
#
# A listing is "pending" when it has no lemma row yet OR its stored name_hash
# differs from md5(chain_products.name) — i.e. the product was renamed since
# the last run. The old query only matched ``l.chain_product_id IS NULL``, so
# renamed products kept stale lemmas and inflected searches could show the
# wrong product. The upsert stores md5(name) alongside the lemmas so the next
# run can detect the change; a row whose hash already matches is skipped.
_SELECT_PENDING_SQL = """
    SELECT cp.id, cp.name
    FROM public.chain_products cp
    LEFT JOIN public.product_name_lemmas l
           ON l.chain_product_id = cp.id
    WHERE cp.name IS NOT NULL
      AND (l.chain_product_id IS NULL
           OR l.name_hash IS DISTINCT FROM md5(cp.name))
    ORDER BY cp.id
    LIMIT $1
"""

_UPSERT_LEMMA_SQL = """
    INSERT INTO public.product_name_lemmas
        (chain_product_id, name_lemmas, name_hash)
    VALUES ($1, $2::text[], md5($3))
    ON CONFLICT (chain_product_id) DO UPDATE
        SET name_lemmas = EXCLUDED.name_lemmas,
            name_hash = EXCLUDED.name_hash
"""

# Belt-and-braces cleanup: the FK on chain_product_id has ON DELETE CASCADE,
# so orphans normally cannot exist, but a database populated before the
# constraint (or loaded with it dropped) can carry them. Deleting them keeps
# the table a faithful mirror of chain_products.
_DELETE_ORPHAN_LEMMAS_SQL = """
    DELETE FROM public.product_name_lemmas l
    WHERE NOT EXISTS (
        SELECT 1 FROM public.chain_products cp
        WHERE cp.id = l.chain_product_id
    )
"""


async def _refresh_lemma_rows(
    conn: Any,
    batch: int,
    lemmatise: Callable[
        [list[tuple[int, str]]], Awaitable[list[tuple[int, list[str], str]]]
    ],
) -> int:
    """Lemmatise pending rows in batches until none remain; return the count.

    ``lemmatise`` is an async callable mapping a list of (id, name) pairs to
    a list of (id, lemmas, name) triples (the production implementation fans
    the pairs out over the CLASSLA worker pool). Extracted from ``_run`` so
    the refresh/refresh-convergence logic is testable without CLASSLA.
    """
    total = 0
    while True:
        rows = await conn.fetch(_SELECT_PENDING_SQL, batch)
        if not rows:
            break
        pairs = [(r["id"], r["name"]) for r in rows]
        flat = await lemmatise(pairs)
        await conn.executemany(_UPSERT_LEMMA_SQL, flat)
        total += len(rows)
        if len(rows) < batch:
            break
    return total


async def _delete_orphan_lemmas(conn: Any) -> int:
    """Delete lemma rows whose listing no longer exists; return the count."""
    result = await conn.execute(_DELETE_ORPHAN_LEMMAS_SQL)
    # asyncpg returns the command tag, e.g. "DELETE 3".
    return int(result.split()[-1])


# --- Lookup rebuild SQL (Luna BLOCK finding 2, PR #396) ---------------------
#
# The old code upserted new lookup entries but never removed old ones, so
# changed dictionary data left stale surface->lemma mappings that returned
# incorrect products. The rebuild replaces the contents in ONE transaction:
# DELETE + INSERT commit together, so a crash mid-run cannot leave an empty
# or half-loaded lookup, and obsolete surfaces disappear.
_REBUILD_LOOKUP_SQL_DELETE = "DELETE FROM public.query_lemma_lookup"
_REBUILD_LOOKUP_SQL_INSERT = (
    "INSERT INTO public.query_lemma_lookup (surface, lemma) VALUES ($1, $2)"
)


async def _rebuild_lookup(conn: Any, rows: list[tuple[str, str]]) -> None:
    """Replace query_lemma_lookup contents transactionally."""
    async with conn.transaction():
        await conn.execute(_REBUILD_LOOKUP_SQL_DELETE)
        await conn.executemany(_REBUILD_LOOKUP_SQL_INSERT, rows)


async def _run(args: argparse.Namespace) -> int:
    import asyncpg  # noqa: PLC0415

    dbname = _dsn_dbname(args.dsn)
    if dbname == "cjena" and not args.allow_cjena:
        print(
            "FATAL: refusing to lemmatise production database 'cjena' "
            "without --allow-cjena (lane rule: agents stay off prod).",
            file=sys.stderr,
        )
        return 2

    conn = await asyncpg.connect(args.dsn)
    try:
        # Fail loud when the migration has not been applied.
        await conn.fetchval(
            "SELECT to_regclass('public.product_name_lemmas')"
        ) or _fail(
            "public.product_name_lemmas missing — apply "
            "service/db/migrations/2026-12-11_name_lemmas.sql first"
        )
        await conn.fetchval("SELECT to_regclass('public.query_lemma_lookup')") or (
            _fail(
                "public.query_lemma_lookup missing — apply "
                "service/db/migrations/2026-12-11_name_lemmas.sql first"
            )
        )
        # Luna BLOCK finding 1 (PR #396): the refresh hash column comes from
        # the follow-up migration; without it the batch cannot tell a renamed
        # listing from an unchanged one. Fail loud and point at the file.
        has_hash = await conn.fetchval(
            """
            SELECT count(*) FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'product_name_lemmas'
              AND column_name = 'name_hash'
            """
        )
        if not has_hash:
            _fail(
                "public.product_name_lemmas.name_hash missing — apply "
                "service/db/migrations/2026-12-11_name_lemma_refresh.sql "
                "first"
            )
        # Luna review FIX round 8 (PR #396): the lookup must carry MULTIPLE
        # lemmas per surface (the (surface, lemma) pair is the key). Without
        # the follow-up migration the table's PRIMARY KEY is ``surface``
        # alone and the second lemma of a shared surface would fail the
        # INSERT. Fail loud and point at the file, as above.
        has_multi_pk = await conn.fetchval(
            """
            SELECT count(*) > 0
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE con.contype = 'p'
              AND n.nspname = 'public'
              AND c.relname = 'query_lemma_lookup'
              AND EXISTS (
                  SELECT 1
                  FROM unnest(con.conkey) AS k(attnum)
                  JOIN pg_attribute a
                    ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                  WHERE a.attname = 'lemma'
              )
            """
        )
        if not has_multi_pk:
            _fail(
                "public.query_lemma_lookup PRIMARY KEY does not include "
                "lemma — apply "
                "service/db/migrations/2026-12-11_name_lemma_multi.sql first"
            )

        workers = max(1, args.workers)
        t0 = time.monotonic()
        # Create the worker pool ONCE. Each worker loads the CLASSLA model in
        # its initializer; recreating the pool per batch would reload the
        # model every batch and dominate the runtime (measured on the rig:
        # per-batch recreation ran ~178 names/s, a persistent pool is the
        # fix). The pool is reused across every batch and closed at the end.
        ctx = mp.get_context("fork")
        pool = ctx.Pool(workers, initializer=_worker_init, initargs=(args.resources,))
        loop = asyncio.get_running_loop()

        async def _pool_lemmatise(
            pairs: list[tuple[int, str]],
        ) -> list[tuple[int, list[str], str]]:
            chunks = [pairs[i::workers] for i in range(workers)]
            results = await loop.run_in_executor(None, pool.map, _worker_chunk, chunks)
            return [item for chunk in results for item in chunk]

        try:
            # Luna BLOCK finding 1 (PR #396): refresh rows whose name changed
            # (and lemma-less rows that never converged), not just rows with
            # no lemma yet. _refresh_lemma_rows loops until no pending row
            # remains, so the run is idempotent and re-runnable.
            total = await _refresh_lemma_rows(conn, args.batch, _pool_lemmatise)
            rate = total / max(time.monotonic() - t0, 1e-9)
            print(
                f"lemmatised {total} listings ({rate:.0f}/s)",
                file=sys.stderr,
                flush=True,
            )
        finally:
            pool.close()
            pool.join()

        # Luna BLOCK finding 1 (PR #396): drop lemma rows whose listing is
        # gone (belt-and-braces; the FK cascade normally prevents orphans).
        orphans = await _delete_orphan_lemmas(conn)
        if orphans:
            print(
                f"removed {orphans} orphan lemma rows",
                file=sys.stderr,
                flush=True,
            )

        # Query lookup: surface -> lemma, built offline from the Croatian
        # dictionary's morphological rules. The headwords are already base
        # forms, so the lookup is generated by expanding each headword's
        # affix rules into its inflected surfaces ("jogurta", "piva",
        # "kruha") that product-name tokens alone would not carry; each
        # resolves to its base lemma so a query-time lookup can expand an
        # inflected query to the base form.
        #
        # Luna BLOCK finding 2 (PR #396): the lookup is REPLACED in one
        # transaction (DELETE + INSERT commit together), so changed
        # dictionary data no longer leaves stale surface->lemma mappings and
        # a crash mid-run cannot leave an empty or half-loaded lookup. When
        # the dictionary/affix files are absent the existing lookup is kept
        # (safer degradation than wiping it to empty).
        dic_path = _dictionary_path()
        aff_path = _affix_path()
        if dic_path.is_file() and aff_path.is_file():
            lookup_rows = await loop.run_in_executor(
                None, _build_lookup_rows, args.lookup_cap
            )
            await _rebuild_lookup(conn, lookup_rows)
            lookup_count = len(lookup_rows)
        else:
            logging.getLogger(__name__).warning(
                "dictionary/affix files missing; keeping the existing query lookup"
            )
            lookup_rows = []
            lookup_count = await conn.fetchval(
                "SELECT count(*) FROM public.query_lemma_lookup"
            )
        print(
            f"done: {total} listings, {lookup_count} lookup rows "
            f"in {time.monotonic() - t0:.0f}s",
            file=sys.stderr,
        )
        return 0
    finally:
        await conn.close()


def _dictionary_path() -> Path:
    """The bundled Croatian hunspell dictionary shipped with the service."""
    root = Path(__file__).resolve().parents[1]
    return root / "service" / "data" / "hr" / "hr_HR.dic"


def _affix_path() -> Path:
    """The bundled Croatian hunspell affix file shipped with the service."""
    root = Path(__file__).resolve().parents[1]
    return root / "service" / "data" / "hr" / "hr_HR.aff"


def _parse_condition(token: str) -> Any:
    """Hunspell rule condition: None (always), a char class, a class+suffix,
    or a literal.

    ``.`` / empty -> None (unconditional); ``[abc]`` / ``[^abc]`` -> a
    (chars, negated) pair tested against the word's final character;
    ``[abc]suffix`` / ``[^abc]suffix`` -> ("class_suffix", chars, negated,
    suffix): the word must END with ``suffix`` AND the character IMMEDIATELY
    BEFORE that suffix must satisfy the class (Luna FIX round 9 on PR #396:
    a mixed token such as ``[^e]dac`` was previously read as the literal
    "[^e]dac", so the rule never fired — the bundled hr_HR.aff carries nine
    of these). Any other bare token -> ("lit", token), an ends-with literal.
    """
    token = token.strip()
    if token in ("", "."):
        return None
    if token.startswith("["):
        close = token.find("]")
        if close != -1:
            negated = token[1] == "^"
            chars = set(token[2 if negated else 1 : close])
            suffix = token[close + 1 :]
            if suffix:
                # Mixed condition: character class followed by a literal
                # suffix. The class does NOT test the word's final character
                # here — see _condition_matches for the verified semantics.
                return ("class_suffix", chars, negated, suffix)
            return (chars, negated)
    return ("lit", token)


def _parse_affix(aff_path: Path) -> tuple[dict[str, list[Any]], dict[str, str]]:
    """Parse a hunspell .aff into (rules, af_tag_map).

    ``rules`` maps an affix flag to its (kind, strip, add, condition)
    tuples; ``af_tag_map`` maps a .dic numeric tag to its AF alias name
    (``AF VO # 205`` -> ``{"205": "VO"}``). The bare ``AF <count>`` header
    line (no ``#``) carries no alias and is skipped.
    """
    rules: dict[str, list[Any]] = {}
    af_tag_map: dict[str, str] = {}
    with aff_path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("AF "):
                rest = line[3:].strip()
                if "#" in rest:
                    name, num = rest.split("#", 1)
                    af_tag_map[num.strip()] = name.strip()
                continue
            # Luna BLOCK finding 3 on PR #396: a rule line is
            # ``kind flag strip add condition [morph...]`` and may carry a
            # trailing ``# comment`` — the LAST field is then the comment
            # text, not the condition. The bundled hr_HR.aff proves it:
            # ``SFX SX ci aca vci<TAB># Križevaca`` parsed the condition as
            # "Križevaca" instead of "vci", so the rule never fired. Read
            # the condition from the FIXED field position (index 4) after
            # stripping everything from the first ``#`` onward.
            code, _, _comment = line.partition("#")
            parts = code.split()
            if parts and parts[0] in ("SFX", "PFX") and len(parts) >= 5:
                # A class header is 4 fields (kind flag cross-product count);
                # a rule is kind flag strip add condition [morph...] — the
                # condition is field index 4 regardless of any morph tail.
                cond = _parse_condition(parts[4])
                rules.setdefault(parts[1], []).append(
                    (parts[0], parts[2], parts[3], cond)
                )
    return rules, af_tag_map


def _condition_matches(cond: Any, word: str) -> bool:
    """A rule condition tests the ORIGINAL word's final character(s).

    Hunspell evaluates the condition against the word as it stands before
    the strip/add is applied (verified against the hunspell binary: a rule
    ``SFX A c a c`` turns "abc" into "aba", i.e. the condition sees the
    original ending "c", not the post-strip stem).
    """
    if cond is None:
        return True
    if not word:
        return False
    if cond[0] == "lit":
        return word.endswith(cond[1])
    if cond[0] == "class_suffix":
        # Mixed condition (Luna FIX round 9 on PR #396): the word must end
        # with the literal suffix, and the class tests the character
        # IMMEDIATELY BEFORE that suffix — NOT the word's final character
        # (verified against the hunspell binary 1.7.5: ``SFX A dac cem
        # [^e]dac`` fires on "vodac" — the char before "dac" is "o" — and
        # not on "sedac"; a word equal to the suffix does not fire).
        _, chars, negated, suffix = cond
        if not word.endswith(suffix) or len(word) <= len(suffix):
            return False
        before = word[len(word) - len(suffix) - 1]
        return (before not in chars) if negated else (before in chars)
    chars, negated = cond
    last = word[-1]
    # ``[abc]`` matches when the last char IS in the set; ``[^abc]`` when
    # it is NOT (man 5 hunspell).
    return (last not in chars) if negated else (last in chars)


def _apply_rule(kind: str, strip: str, add: str, cond: Any, word: str) -> str | None:
    """Apply one affix rule; None when it does not fire on ``word``.

    ``strip`` is a literal string (``0`` = no strip), not a character
    count. SFX strips a suffix and appends ``add``; PFX strips a prefix
    and prepends ``add``.
    """
    if kind == "SFX":
        if strip != "0":
            if not word.endswith(strip) or len(word) <= len(strip):
                return None
            stem = word[: -len(strip)]
        else:
            stem = word
        if not _condition_matches(cond, word):
            return None
        return stem + add
    if strip != "0":
        if not word.startswith(strip) or len(word) <= len(strip):
            return None
        rest = word[len(strip) :]
    else:
        rest = word
    if not _condition_matches(cond, word):
        return None
    return add + rest


def _expand_headword(word: str, flag: str, rules: dict[str, list[Any]]) -> list[str]:
    """All forms one affix flag generates from ``word`` (excluding itself)."""
    out: list[str] = []
    for kind, strip, add, cond in rules.get(flag, ()):
        form = _apply_rule(kind, strip, add, cond, word)
        if form and form != word:
            out.append(form)
    return out


def _flag_chunks(tag: str, af_tag_map: dict[str, str]) -> list[str]:
    """Resolve a .dic morphological tag to the affix flags it selects.

    A .dic tag is a numeric AF alias (``/331``); the alias name is a
    concatenation of two-character flags under ``FLAG long`` (``UU``), so
    it is split into its chunks. An unmapped tag falls back to its raw
    characters; an empty tag (no morphology) yields no flags.
    """
    if not tag:
        return []
    name = af_tag_map.get(tag)
    if not name:
        return list(tag)
    return [name[i : i + 2] for i in range(0, len(name), 2)]


def _build_lookup_rows(cap: int) -> list[tuple[str, str]]:
    """Build (folded surface, folded lemma) pairs from the dictionary's rules.

    Dictionary headwords are already base forms, so lemmatising them yields
    only identity mappings (the bug this replaces). Instead each headword's
    morphological tag is expanded through the .aff rules into its inflected
    surface forms. A generated surface is kept when the dictionary recognises
    it in EITHER its raw or its ``fold_name`` form (``spell``), and is stored
    under its ``fold_name`` key — the same diacritic space the listing lemmas
    and the query side use. Identity, non-alphabetic and EXACT DUPLICATE
    (surface, lemma) pairs are dropped; a surface may carry MULTIPLE lemmas
    (one row per pair — Luna review FIX round 8, PR #396), and the result is
    capped on TOTAL rows so the query-time load stays bounded.
    Pure Python + hunspell — no CLASSLA model needed.
    """
    dic_path = _dictionary_path()
    aff_path = _affix_path()
    if not dic_path.is_file() or not aff_path.is_file():
        logging.getLogger(__name__).warning(
            "dictionary/affix files missing; query lookup stays empty"
        )
        return []
    rules, af_tag_map = _parse_affix(aff_path)
    try:
        from hunspell import HunSpell  # type: ignore  # C extension, no stubs

        checker = HunSpell(str(dic_path), str(aff_path))
    except Exception as exc:  # noqa: BLE001 — degrade to unfiltered expansion
        logging.getLogger(__name__).warning("hunspell unavailable: %s", exc)
        checker = None

    rows: list[tuple[str, str]] = []
    # Luna review FIX round 8 (PR #396, head 31bca1c): the dedup key is the
    # (surface, lemma) PAIR, not the surface alone. One surface form can be
    # generated by several dictionary headwords (measured on the bundled
    # hr dictionary: 10,465 surfaces carry >1 lemma, e.g. "paze" -> {pag,
    # paziti}); the old surface-only key kept only the FIRST mapping, so a
    # query for the other lemma could miss valid products or match products
    # for the wrong lemma. Every distinct pair is stored; exact duplicate
    # pairs are still dropped.
    seen: set[tuple[str, str]] = set()
    with dic_path.open(encoding="utf-8") as fh:
        first = True
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if first:
                # Hunspell .dic header: the word count. Skip it.
                first = False
                if line.isdigit():
                    continue
            head, _, tag = line.partition("/")
            head = head.strip()
            lemma = fold_name(head.lower())
            if not lemma.isalpha() or len(lemma) < 2:
                continue
            for flag in _flag_chunks(tag, af_tag_map):
                for surface in _expand_headword(head.lower(), flag, rules):
                    folded = fold_name(surface)
                    # Luna BLOCK on PR #396: validate in the SAME
                    # normalization space the surface is stored and queried
                    # in. hunspell's ICONV folds accented vowels but not the
                    # Croatian diacritics (č ć š ž đ), so spell(raw) rejected
                    # surfaces whose folded key is a dictionary word (e.g.
                    # "babića" fails spell while its fold "babica" is a
                    # dictionary word) and the row never reached the lookup.
                    # Accept when the dictionary recognises the surface in
                    # EITHER space: never rejects a valid de-accented lookup,
                    # never accepts garbage (both branches require a
                    # dictionary hit). The stored key stays fold_name(surface)
                    # — the space service/lemma_lookup.py folds query tokens
                    # into. Fold-only validation would instead lose the
                    # ~323k raw-valid surfaces whose fold is not a dictionary
                    # word (e.g. "abače" -> "abace"), so raw is checked too.
                    if checker is not None and not (
                        checker.spell(surface) or checker.spell(folded)
                    ):
                        continue
                    if (
                        not folded.isalpha()
                        or len(folded) < 2
                        or folded == lemma
                        or (folded, lemma) in seen
                    ):
                        continue
                    seen.add((folded, lemma))
                    rows.append((folded, lemma))
                    # The cap bounds TOTAL rows: multiple lemmas per surface
                    # each count toward it, so the query-time load stays
                    # bounded exactly as before (measured: the pair-key
                    # dedup yields 908,702 rows vs the 1,000,000 cap).
                    if len(rows) >= cap:
                        return rows
    return rows


def _fail(msg: str) -> None:
    print(f"FATAL: {msg}", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--dsn",
        default=os.environ.get("CJENA_NAME_LEMMAS_DSN", ""),
        help="PostgreSQL DSN (env CJENA_NAME_LEMMAS_DSN); never defaults to prod",
    )
    ap.add_argument(
        "--allow-cjena",
        action="store_true",
        help="permit the production database 'cjena' as target",
    )
    ap.add_argument(
        "--workers",
        type=int,
        default=min(16, (os.cpu_count() or 2) // 2),
        help="parallel CLASSLA worker processes (CPU)",
    )
    ap.add_argument(
        "--batch",
        type=int,
        default=5000,
        help="listings per DB round-trip",
    )
    ap.add_argument(
        "--lookup-cap",
        type=int,
        default=1_000_000,
        help=(
            "max (surface, lemma) rows in the query lookup; the full "
            "spell-validated expansion of the bundled dictionary measures "
            "~909k rows (multiple lemmas per surface count toward the cap), "
            "so the default only acts as a safety valve"
        ),
    )
    ap.add_argument(
        "--resources",
        default=_RESOURCES_DIR,
        help="CLASSLA resources dir (env CLASSLA_RESOURCES_DIR)",
    )
    args = ap.parse_args()
    if not args.dsn:
        _fail("no DSN: pass --dsn or set CJENA_NAME_LEMMAS_DSN")
    try:
        import classla  # type: ignore  # noqa: F401, PLC0415
    except ImportError:
        _fail(
            "classla not installed — run: uv sync --extra lemmas "
            "(or uv pip install classla==2.2.3)"
        )
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
