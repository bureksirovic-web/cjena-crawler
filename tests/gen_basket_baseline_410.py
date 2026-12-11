"""Regenerate the immutable pre-change basket baseline (issue #410).

The committed baseline ``tests/fixtures/basket_baseline_410.json`` pins the
/v2/basket response for all 30 fixture EANs with the clock-derived ``as_of``
field normalised to "PINNED". It was generated at gh/main
5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27 (the pre-#410 main), where the basket
route is byte-identical to this branch (``git diff gh/main HEAD --
service/routers/v2.py`` shows only the ``search_products`` groups wiring).

Usage (from the repo root, with the venv active):

    uv run python tests/gen_basket_baseline_410.py

Prints the sha256 of the normalised response; compare against
``BASKET_PIN_SHA256`` in ``tests/test_search_groups_410.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

from service.config import settings  # noqa: E402
from service.routers import v2  # noqa: E402
from test_search_groups_410 import (  # noqa: E402
    FIXTURE_PATH,
    _basket_db,
)


def main() -> None:
    settings.v2_rate_limit_per_min = 100_000
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    # setattr with a string name (same pattern as monkeypatch.setattr in the
    # test) — the direct `v2._v2db = lambda: ...` form is rejected by ty.
    setattr(v2, "_v2db", lambda: _basket_db(data))
    out = asyncio.run(
        v2.basket(
            town="djakovo",
            eans=",".join(pr["ean"] for pr in data["products"]),
            chains=None,
        )
    )
    out["as_of"] = "PINNED"
    digest = hashlib.sha256(
        json.dumps(out, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    print(digest)


if __name__ == "__main__":
    main()
