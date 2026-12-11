#!/usr/bin/env python3
"""Offline CLASSLA lemmatisation batch for #314 (RC2 search relevance).

Lemmatises every ``chain_products.name`` with the CLASSLA Croatian
lemmatiser (standard models, CPU) and stores:

* ``public.product_name_lemmas`` — lemma list per listing (what the
  search SQL matches against);
* ``public.query_lemma_lookup`` — surface token -> lemma map (what query
  tokens resolve through at query time; built by expanding the bundled
  Croatian dictionary's morphological rules into the inflected surface
  forms that product-name tokens alone would not carry).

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


def _worker_chunk(names: list[tuple[int, str]]) -> list[tuple[int, list[str]]]:
    """Lemmatise one chunk; returns (id, folded-lemma-list) per name."""
    out: list[tuple[int, list[str]]] = []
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
        if lemmas:
            out.append((row_id, lemmas))
    return out


def _dsn_dbname(dsn: str) -> str:
    parsed = urllib.parse.urlparse(dsn)
    return (parsed.path or "/").lstrip("/")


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

        workers = max(1, args.workers)
        t0 = time.monotonic()
        total = 0
        # Create the worker pool ONCE. Each worker loads the CLASSLA model in
        # its initializer; recreating the pool per batch would reload the
        # model every batch and dominate the runtime (measured on the rig:
        # per-batch recreation ran ~178 names/s, a persistent pool is the
        # fix). The pool is reused across every batch and closed at the end.
        ctx = mp.get_context("fork")
        pool = ctx.Pool(workers, initializer=_worker_init, initargs=(args.resources,))
        loop = asyncio.get_running_loop()
        try:
            while True:
                rows = await conn.fetch(
                    """
                    SELECT cp.id, cp.name
                    FROM public.chain_products cp
                    LEFT JOIN public.product_name_lemmas l
                           ON l.chain_product_id = cp.id
                    WHERE l.chain_product_id IS NULL
                      AND cp.name IS NOT NULL
                    ORDER BY cp.id
                    LIMIT $1
                    """,
                    args.batch,
                )
                if not rows:
                    break
                chunks = [
                    [(r["id"], r["name"]) for r in rows[i::workers]]
                    for i in range(workers)
                ]
                results = await loop.run_in_executor(
                    None, pool.map, _worker_chunk, chunks
                )
                flat = [item for chunk in results for item in chunk]
                await conn.executemany(
                    """
                    INSERT INTO public.product_name_lemmas
                        (chain_product_id, name_lemmas)
                    VALUES ($1, $2::text[])
                    ON CONFLICT (chain_product_id) DO UPDATE
                        SET name_lemmas = EXCLUDED.name_lemmas
                    """,
                    flat,
                )
                total += len(rows)
                rate = total / max(time.monotonic() - t0, 1e-9)
                print(
                    f"lemmatised {total} listings ({rate:.0f}/s)",
                    file=sys.stderr,
                    flush=True,
                )
                if len(rows) < args.batch:
                    break
        finally:
            pool.close()
            pool.join()

        # Query lookup: surface -> lemma, built offline from the Croatian
        # dictionary's morphological rules. The headwords are already base
        # forms, so the lookup is generated by expanding each headword's
        # affix rules into its inflected surfaces ("jogurta", "piva",
        # "kruha") that product-name tokens alone would not carry; each
        # resolves to its base lemma so a query-time lookup can expand an
        # inflected query to the base form.
        lookup_rows = await asyncio.get_running_loop().run_in_executor(
            None, _build_lookup_rows, args.lookup_cap
        )
        await conn.executemany(
            """
            INSERT INTO public.query_lemma_lookup (surface, lemma)
            VALUES ($1, $2)
            ON CONFLICT (surface) DO UPDATE SET lemma = EXCLUDED.lemma
            """,
            lookup_rows,
        )
        print(
            f"done: {total} listings, {len(lookup_rows)} lookup rows "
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
    """Hunspell rule condition: None (always), a char class, or a literal.

    ``.`` / empty -> None (unconditional); ``[abc]`` / ``[^abc]`` -> a
    (chars, negated) pair tested against the word's final character; any
    other bare token -> ("lit", token), an ends-with literal.
    """
    token = token.strip()
    if token in ("", "."):
        return None
    if token.startswith("[") and token.endswith("]"):
        negated = token[1] == "^"
        return (set(token[2 if negated else 1 : -1]), negated)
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
    and the query side use. Identity, non-alphabetic and duplicate surfaces
    are dropped; the result is capped so the query-time load stays bounded.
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
    seen: set[str] = set()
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
                        or folded in seen
                    ):
                        continue
                    seen.add(folded)
                    rows.append((folded, lemma))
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
            "max surface->lemma rows in the query lookup; the full "
            "spell-validated expansion of the bundled dictionary measures "
            "~762k rows, so the default only acts as a safety valve"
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
