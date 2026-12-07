"""Live demo for cjena-hr #106 — read-only, no writes, no credentials.

Runs the real service.pack_size module against rows quoted verbatim from
the live cjena database (sudo -u postgres psql -d cjena, peer auth) on
2026-12-07. Three demos:

A. product_id=530 (Duracell Basic AA K4 batteries): identity CONFIRMED
   (same product_id on every row), but the rows' quantities CONFLICT —
   chain 13 records "0,096" KOM for a 4-pack row while chains 6/14
   record 4 and chains 7/18/20 record 1 (measured). The module now
   REFUSES (rule 8, quantity inconsistency) instead of recommending the
   old 97.64% "saving" driven by the 0,096 outlier (Codex P2-2 fix).
   Prices are the minimum regular_price per chain at the single live
   price_date 2026-12-06.

B. the OLD demo group (chain 5, name ilike '%KUHINJSKO POMAGALO%'):
   22 rows sharing one generic display name but spanning 31 distinct
   product_ids (measured) -> identity NOT confirmable -> the module
   REFUSES to recommend (identity rule 0).

C. product_id=5852 (Violeta paper towels, 3-pack): identity CONFIRMED
   and quantities consistent (normalised spread 5.93, within the
   factor-10 tolerance) -> the module COMPARES and recommends, showing
   the positive path still works after the P2 fixes. One row (chain 11,
   quantity "516 G" with unit "KG") is excluded by rule 3. brand is
   omitted on every demo row: the live brand column mixes manufacturer
   and distributor spellings (measured on 530/909/5852), so identity is
   carried by product_id alone.

Data-depth honesty (measured 2026-12-07): the live crawl holds a single
price_date (2026-12-06); multi-size groups with >=2 DISTINCT parseable
quantities under a confirmed identity are rare — 19 product_ids under
the strict filter (see report.md for the exact query).
"""

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from service.pack_size import ProductOffer, compare_pack_sizes

# --- Demo A: product_id=530, identity confirmed, quantities conflict ----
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


print("Demo A — product_id=530 (identity confirmed, quantities CONFLICT)")
print("  comparable:", result_a.comparable)
print("  reason:", result_a.reason)
for evaluation in result_a.evaluations:
    print(
        "  row:",
        evaluation.offer.chain,
        evaluation.offer.quantity,
        evaluation.offer.unit,
        "->",
        evaluation.unit_price,
        "EUR/piece",
        "excluded:",
        evaluation.excluded_reason,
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

# --- Demo C: product_id=5852, identity confirmed, quantities consistent --
# Rows quoted from: select chain_id, name, quantity, unit,
# (select min(p.regular_price) from prices p where p.chain_product_id =
# cp.id and p.price_date = '2026-12-06') as pmin from chain_products cp
# where cp.product_id = 5852 and cp.quantity is not null and cp.quantity
# <> '' order by cp.chain_id;  (read-only, 2026-12-07; full query in
# report.md). brand omitted — see module docstring.
demo_c = [
    ProductOffer(
        name="UBRUS VIOLE 3/1 LOVE",
        price=Decimal("3.32"),
        quantity="1 KOM",
        unit="KOM",
        brand=None,
        chain="4",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="RUČNIK PAPIRNATI LOVE 3-SLOJA 3 kom VIOLETA",
        price=Decimal("3.59"),
        quantity="3",
        unit="kom",
        brand=None,
        chain="6",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="RUČNIK PAP. 3/1 3SL. LOVE V.",
        price=Decimal("2.99"),
        quantity="3,000",
        unit="kom",
        brand=None,
        chain="7",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="RUČNIK VIOLETA LOVE 3/1 3SL",
        price=Decimal("3.65"),
        quantity="3.03 ko",
        unit="ko",
        brand=None,
        chain="9",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="3/1 TETA VIOL. RUČNIK 3SL LOVE",
        price=Decimal("2.86"),
        quantity="516 G",
        unit="KG",
        brand=None,
        chain="11",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="Violeta papirnati ručnik Love 3 sl. 3/1",
        price=Decimal("3.49"),
        quantity="0,511",
        unit="KOM",
        brand=None,
        chain="13",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="PAP.RUČ.VIOLETA LOVE 3SL.3/1",
        price=Decimal("2.89"),
        quantity="3,0000",
        unit="kom",
        brand=None,
        chain="14",
        product_id=5852,
        code=None,
    ),
    ProductOffer(
        name="TETA VIOLETA KUHINJSKI RUČNICI 3/1 3-SL LOVE",
        price=Decimal("2.89"),
        quantity="3",
        unit="kom",
        brand=None,
        chain="18",
        product_id=5852,
        code=None,
    ),
]

result_c = compare_pack_sizes(demo_c)
print()
print("Demo C — product_id=5852 (identity confirmed, quantities consistent)")
print("  comparable:", result_c.comparable)
print("  family:", result_c.family)
if result_c.comparable:
    print("  best:", _label(result_c.best))
    print("  best unit price:", result_c.best_unit_price, "EUR/piece")
    print("  dearest:", _label(result_c.dearest))
    print("  dearest unit price:", result_c.dearest_unit_price, "EUR/piece")
    print(
        "  saving:",
        result_c.saving_per_unit,
        "EUR/piece =",
        result_c.saving_percent,
        "%",
    )
for evaluation in result_c.evaluations:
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
        "excluded:",
        evaluation.excluded_reason,
    )
