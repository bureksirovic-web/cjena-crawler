import sys
sys.path.insert(0, ".")
from pathlib import Path
from crawler.store.photo_store import PhotoStore
from scripts import tommy_photos

ROOT = Path("/mnt/e/cjena/photos")
http = tommy_photos.TommySafeHttp(
    log_path=Path("evidence/tommy-308/coverage-repro30-fetch.log")
)
store = PhotoStore(root=ROOT, http=http)
try:
    pages = tommy_photos.discover_pages(http)[:30]
    print(f"limit 30 -> {len(pages)} pages", flush=True)
    trusted = tommy_photos.load_trusted_barcodes(
        http, cache_path=ROOT / "trusted_barcodes.json"
    )
    print(f"register: {len(trusted)}", flush=True)
    c = tommy_photos.crawl(http, store, pages, index=lambda r: len(r), trusted_barcodes=trusted)
    print(
        f"pages={c.pages} with_gtin={c.with_gtin} with_image={c.with_image} "
        f"sku_resolved={c.sku_resolved} stored={c.stored}",
        flush=True,
    )
    print(
        f"fetch_errors={c.fetch_errors} store_errors={c.store_errors} "
        f"index_errors={c.index_errors}",
        flush=True,
    )
    print(f"gate(pages)={tommy_photos.meets_coverage_gate(pages=c.pages, stored=c.stored)}", flush=True)
    eligible = c.with_gtin + c.sku_resolved
    print(f"gate(eligible=gtin+sku_resolved={eligible})={tommy_photos.meets_coverage_gate(pages=eligible, stored=c.stored)}", flush=True)
finally:
    store.close()
    http.close()
