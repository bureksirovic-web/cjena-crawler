"""Offline smoke test: parse all nine captures with the adapter logic.

No network: fetch_text/fetch_binary are replaced with reads of the
evidence captures. This produces the measured lower bounds for the
daily.py EXPECTED entries (stores, products, prices).
"""

import datetime
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import crawler.store.small_pharmacies as m

EVIDENCE = Path(__file__).parent
TODAY = datetime.date(2026, 12, 12)


def load(name: str) -> str:
    return (EVIDENCE / name).read_text(encoding="utf-8")


def load_bytes(name: str) -> bytes:
    return (EVIDENCE / name).read_bytes()


# (chain class, capture file, format)
CASES = [
    (m.BiofarmCrawler, "biofarm.hr.xml", "xml"),
    (m.DajkovicCrawler, "ljekarna-dajkovic.hr.csv", "csv"),
    (m.PlantakCrawler, "ljekarne-plantak.hr.xml", "xml"),
    (m.GalesicCrawler, "ljekarne.hr.galesic.csv", "csv"),
    (m.Kemig4uCrawler, "kemig4u.hr.csv", "csv"),
    (m.ElbiCrawler, "elbi-medikal.hr.xml", "xml"),
    (m.NaturaCrawler, "ljekarnanatura.hr.csv", "csv"),
    (m.GradjevinskaCrawler, "gradjevinska-apoteka.hr.xml", "xml"),
    (m.KarlovacSvarcaCrawler, "karlovackaljekarna.hr.csv", "csv"),
]

for cls, filename, fmt in CASES:
    crawler = cls()
    if fmt == "xml":
        # parse_xml_content does no fetching; the root's generated
        # attribute supplies published_date.
        content = load_bytes(filename)
        products = crawler.parse_xml_content(content)
        n_stores, n_products, n_prices = (
            1,
            len({p.product_id for p in products}),
            len(products),
        )
        sample = products[0]
        print(
            f"{cls.CHAIN}: rows={len(products)} distinct_ids={n_products} "
            f"sample_id={sample.product_id!r} sample_ean={sample.barcode!r} "
            f"price={sample.price} unit={sample.unit_price} "
            f"anchor={sample.anchor_price} avail={sample.available} "
            f"pub={sample.published_date}"
        )
    else:
        text = load(filename)
        products = crawler.parse_csv(text, delimiter=";")
        n_products = len({p.product_id for p in products})
        sample = products[0]
        print(
            f"{cls.CHAIN}: rows={len(products)} distinct_ids={n_products} "
            f"sample_id={sample.product_id!r} sample_ean={sample.barcode!r} "
            f"price={sample.price} unit={sample.unit_price} "
            f"anchor={sample.anchor_price} anchor_date={sample.anchor_price_date} "
            f"avail={sample.available} special={sample.special_price} "
            f"sale_type={sample.special_sale_type!r}"
        )
