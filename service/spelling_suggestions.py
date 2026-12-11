"""Hunspell zero-result suggestions (#314, RC2 search relevance).

Issue #314: spelling suggestions ONLY when a search returns 0 results
("Jeste li mislili …"), never a silent rewrite. The router calls
:sfunc:`suggestions` exclusively on the empty-products path; a non-empty
result set never consults the dictionary, so suggestion latency cannot
touch the p95 of real searches.

The dictionary is the LibreOffice Croatian dictionary bundled under
``service/data/hr/`` (hr_HR.dic/.aff, GPL/LGPL/MPL tri-licence — see the
file README there). Suggestions are DATA (dictionary words), never
hardcoded UI copy: the "Jeste li mislili" label lives in the web repo,
the API only returns candidate query strings.

Degradation contract: if the ``hunspell`` binding or the dictionary files
are absent, :func:`suggestions` returns ``[]`` and the router omits the
additive ``suggestions`` key entirely — the response shape stays
byte-identical to the pre-#314 one for every other client.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Any

_log = logging.getLogger(__name__)

_DATA_DIR = "data/hr"
_MAX_CANDIDATES = 3
_MAX_PER_TOKEN = 3
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


@functools.lru_cache(maxsize=1)
def _spell() -> Any | None:
    """Lazily build the HunSpell handle; None when unavailable."""
    try:
        import hunspell  # type: ignore  # C extension, no stubs
    except ImportError:
        _log.info("hunspell binding not installed; suggestions disabled")
        return None
    try:
        from importlib import resources

        # The dictionary ships inside the package (service/data/hr/).
        dic = resources.files("service").joinpath(_DATA_DIR, "hr_HR.dic")
        aff = resources.files("service").joinpath(_DATA_DIR, "hr_HR.aff")
        if not dic.is_file() or not aff.is_file():
            _log.info("hunspell dictionary files missing; suggestions disabled")
            return None
        return hunspell.HunSpell(str(dic), str(aff))
    except Exception as exc:  # noqa: BLE001 — degradation, not failure
        _log.warning("hunspell dictionary load failed: %s", exc)
        return None


def suggestions(query: str, *, limit: int = _MAX_CANDIDATES) -> list[str]:
    """Candidate rewrites for a zero-result query; ``[]`` when unavailable.

    Each misspelled token contributes its dictionary suggestions in order;
    a candidate substitutes one token position at a time, keeping the rest
    of the query verbatim (the UI shows these under "Jeste li mislili").
    The original query is never a candidate (it returned 0 results by
    definition). Candidates are deduplicated and capped at ``limit``.
    """
    spell = _spell()
    if spell is None:
        return []
    tokens = _TOKEN_RE.findall(query)
    if not tokens:
        return []
    # For each token: its suggestions, or [] when already correct.
    per_token: list[list[str]] = []
    for token in tokens:
        if spell.spell(token):
            per_token.append([])
            continue
        per_token.append(
            [s for s in spell.suggest(token) if _TOKEN_RE.fullmatch(s)][:limit]
        )
    out: list[str] = []
    seen: set[str] = set()
    for i, options in enumerate(per_token):
        for option in options:
            variant = list(tokens)
            variant[i] = option
            candidate = " ".join(variant)
            if candidate in seen or candidate.lower() == query.lower():
                continue
            seen.add(candidate)
            out.append(candidate)
            if len(out) >= limit:
                return out
    return out
