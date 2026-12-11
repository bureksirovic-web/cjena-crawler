#!/usr/bin/env python3
"""Offline CLASSLA lemmatisation batch for #314 (RC2 search relevance).

Lemmatises every ``chain_products.name`` with the CLASSLA Croatian
lemmatiser (standard models, CPU) and stores:

* ``public.product_name_lemmas`` — lemma list per listing (what the
  search SQL matches against);
* ``public.query_lemma_lookup`` — surface token -> lemma map (what query
  tokens resolve through at query time; built by lemmatising the bundled
  Croatian dictionary's headwords, which carry the inflected forms that
  product-name tokens alone would not).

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

        # Query lookup: surface -> lemma, built by lemmatising the Croatian
        # dictionary offline (the same CLASSLA run). The dictionary carries
        # the inflected forms ("jogurta", "piva", "kruha") that product-name
        # tokens alone would not; each is resolved to its base lemma so a
        # query-time lookup can expand an inflected query to the base form.
        lookup_rows = await asyncio.get_running_loop().run_in_executor(
            None, _build_lookup_rows, args.resources, args.lookup_cap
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


def _dictionary_words() -> list[str]:
    """Lowercase alphabetic dictionary headwords (no morphological tags)."""
    path = _dictionary_path()
    if not path.is_file():
        return []
    words: list[str] = []
    with path.open(encoding="utf-8") as fh:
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
            # Strip any morphological annotation ("/..." suffix).
            head = line.split("/", 1)[0].strip()
            if not head:
                continue
            folded = fold_name(head.lower())
            # Keep only pure-letter tokens that could be query surface forms.
            if folded.isalpha() and len(folded) >= 2:
                words.append(head.lower())
    return words


def _first_lemma(sentence: Any) -> str | None:
    """Folded lemma of a sentence's first token that carries one."""
    for tok in sentence.tokens:
        for d in tok.to_dict():
            lem = d.get("lemma")
            if lem:
                return fold_name(lem.strip().lower())
    return None


def _build_lookup_rows(resources: str | None, cap: int) -> list[tuple[str, str]]:
    """Lemmatise dictionary words offline; return (surface, lemma) pairs.

    Only non-identity mappings are returned (an inflected surface whose
    lemma differs from it); identity mappings are redundant with the word
    itself and would only bloat the lookup. The result is capped so the
    query-time load stays small.
    """
    words = _dictionary_words()
    if not words:
        logging.getLogger(__name__).warning(
            "no dictionary words found; query lookup stays empty"
        )
        return []
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("CLASSLA_RESOURCES_DIR", resources or "")
    import torch  # type: ignore

    torch.set_num_threads(1)
    import classla  # type: ignore

    kwargs: dict[str, Any] = {"use_gpu": False, "logging_level": "ERROR"}
    if resources:
        kwargs["dir"] = resources
    nlp = classla.Pipeline(lang="hr", processors="tokenize,pos,lemma", **kwargs)

    rows: list[tuple[str, str]] = []
    seen: set[str] = set()
    # Lemmatise in newline-joined batches (the tokenizer batches sentences;
    # ~440 names/s per worker vs ~25/s per-call — the batch is the point).
    batch_size = 500
    for start in range(0, len(words), batch_size):
        batch = words[start : start + batch_size]
        doc = nlp("\n".join(batch))
        # Each dictionary word is one sentence; zip keeps the pairing. If the
        # model ever merges or splits a batch line, zip would silently shift
        # surface<->lemma pairings, so fall back to per-word lemmatisation
        # for that batch (correct, just slower). Measured 2026-12-11: 0
        # mismatched batches over the first 5000 dictionary words.
        if len(doc.sentences) != len(batch):
            for surface in batch:
                single = nlp(surface)
                lemma = _first_lemma(single.sentences[0]) if single.sentences else None
                if (
                    lemma
                    and lemma != fold_name(surface)
                    and fold_name(surface) not in seen
                ):
                    seen.add(fold_name(surface))
                    rows.append((fold_name(surface), lemma))
            if len(rows) >= cap:
                break
            continue
        for sentence, surface in zip(doc.sentences, batch):
            lemma = _first_lemma(sentence)
            if lemma and lemma != fold_name(surface) and fold_name(surface) not in seen:
                seen.add(fold_name(surface))
                rows.append((fold_name(surface), lemma))
        if len(rows) >= cap:
            break
    return rows[:cap]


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
        default=300_000,
        help="max surface->lemma rows in the query lookup",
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
