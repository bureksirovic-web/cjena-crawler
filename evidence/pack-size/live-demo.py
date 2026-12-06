"""Live demo for cjena-hr #106 — read-only, no writes, no credentials.

Runs the real service.pack_size module against rows quoted verbatim from
the live cjena database (sudo -u postgres psql -d cjena, peer auth) on
2026-12-07. Two demos:

A. product_id=530 (Duracell Basic AA K4 batteries): identity CONFIRMED
   (same product_id on every row) -> the module compares and reports a
   saving. Prices are the minimum regular_price per chain at the single
   live price_date 2026-12-06.

B. the OLD demo group (chain 5, name ilike '%KUHINJSKO POMAGALO%'):
   22 rows sharing one generic display name but spanning 31 distinct
   product_ids (measured) -> identity NOT confirmable -> the module now
   REFUSES to recommend, which is the fix for the lead's P2 finding.

Data-depth honesty (measured 2026-12-07): the live crawl holds a single
price_date (2026-12-06); multi-size groups with >=2 DISTINCT parseable
quantities under a confirmed identity are rare — 19 product_ids under
the strict filter (see report.md for the exact query). Demo A's rows
include two data-quality quirks the module reports honestly rather than
hides: chain 13 records quantity "0,096" KOM for a 4-pack row, and
chains 7/18/20 record quantity 1 for the same K4 pack.
"""

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from service.pack_size import ProductOffer, compare_pack_sizes

# --- Demo A: product_id=530, identity confirmed -------------------------
# Rows quoted from: select chain_id, name, quantity, unit, min(regular_price)
# from chain_products cp join prices p on p.chain_product_id=cp.id
# where cp.product_id=530 ... (full query in report.md). price_date
# 2026-12-06 for every row.
demo_a = [
    ProductOffer(
        name="BAT.DURACELL BASIC AA 4/1 DURAL",
        price=Decimal("6.89"),
        quantity="4",
        unit="kom",
        brand=None,
        chain="6",
        product_id=530,
        code=None,
    ),
    ProductOffer(
        name="DURACELL BASIC AA K4 DURALOCK",
        price=Decimal("6.39"),
        quantity="1,000",
        unit="kom",
        brand=None,
        chain="7",
        product_id=530,
        code=None,
    ),
    ProductOffer(
        name="RB_Duracell Baterije Basic AA 4/1",
        price=Decimal("6.39"),
        quantity="0,096",
        unit="KOM",
        brand=None,
        chain="13",
        product_id=530,
        code=None,
    ),
    ProductOffer(
        name="BATERIJE DURACELL BASIC AA K4",
        price=Decimal("6.29"),
        quantity="4,0000",
        unit="kom",
        brand=None,
        chain="14",
        product_id=530,
        code=None,
    ),
    ProductOffer(
        name="BATERIJA DURACELL BASIC AA K4 DURALOCK",
        price=Decimal("6.59"),
        quantity="1",
        unit="kom",
        brand=None,
        chain="18",
        product_id=530,
        code=None,
    ),
    ProductOffer(
        name="BATERIJSKI UL.DURACELL BASIC AA K4 DURAL",
        price=Decimal("6.99"),
        quantity="1,000",
        unit="kom",
        brand=None,
        chain="20",
        product_id=530,
        code=None,
    ),
]

result_a = compare_pack_sizes(demo_a)


def _label(offer: ProductOffer | None) -> str:
    """Render a possibly-None offer as 'name (chain)', typed safely."""
    if offer is None:
        return "None"
    chain = offer.chain if offer.chain is not None else "?"
    return f"{offer.name} (chain {chain})"


print("Demo A — product_id=530 (identity confirmed via product_id)")
print("  comparable:", result_a.comparable)
print("  family:", result_a.family)
if result_a.comparable:
    print("  best:", _label(result_a.best))
    print("  best unit price:", result_a.best_unit_price, "EUR/piece")
    print("  dearest:", _label(result_a.dearest))
    print("  dearest unit price:", result_a.dearest_unit_price, "EUR/piece")
    print(
        "  saving:",
        result_a.saving_per_unit,
        "EUR/piece =",
        result_a.saving_percent,
        "%",
    )
for evaluation in result_a.evaluations:
    print(
        "  row:",
        evaluation.offer.chain,
        evaluation.offer.quantity,
        evaluation.offer.unit,
        "->",
        evaluation.unit_price,
        "EUR/piece",
        "compared:",
        evaluation.compared,
    )

# --- Demo B: generic name, 31 distinct product_ids -> refuse ------------
# Rows quoted from: select product_id, quantity, unit from chain_products
# where chain_id=5 and name ilike '%KUHINJSKO POMAGALO%' order by id.
# The full group spans 31 distinct product_ids (measured); six rows are
# shown, all with unit "bez (1 kom.)" (occurs 7,164 times live).
demo_b = [
    ProductOffer(
        name="Kuhinjsko pomagalo",
        price=Decimal("1.99"),
        quantity="0,261",
        unit="bez (1 kom.)",
        brand=None,
        chain="5",
        product_id=15352,
        code=None,
    ),
    ProductOffer(
        name="Kuhinjsko pomagalo",
        price=Decimal("2.49"),
        quantity="0,608",
        unit="bez (1 kom.)",
        brand=None,
        chain="5",
        product_id=15372,
        code=None,
    ),
    ProductOffer(
        name="Kuhinjsko pomagalo",
        price=Decimal("1.50"),
        quantity="0,054",
        unit="bez (1 kom.)",
        brand=None,
        chain="5",
        product_id=15426,
        code=None,
    ),
]

result_b = compare_pack_sizes(demo_b)
print()
print("Demo B — generic name, 31 distinct product_ids (identity NOT confirmed)")
print("  comparable:", result_b.comparable)
print("  reason:", result_b.reason)
print("  best:", result_b.best)
print("  saving:", result_b.saving_percent)
