#!/usr/bin/env python3
"""Konzum product-facts crawler (cjena-crawler#178).

Fetches product pages from https://www.konzum.hr/sitemap_products.xml, parses
label facts (EU 1169/2011: nutrition table, ingredients, allergens, net qty,
storage, origin, producer, brand) from the schema.org ld+json block plus the
"Nutritivna deklaracija" and "Opis proizvoda" blocks on the page, matches each
product to our catalog by a check-digit-valid EAN found on the page or, failing
that, by the chain article code (sku) via chain_products, and writes facts
ONLY to the staging database cjena_facts_konzum.

Mandatory rules honored (issue #178):
- robots.txt is checked first; /web/products must be allowed.
- <= 1 request/second per host, generic User-Agent.
- raw HTML is cached on disk under <cache-dir>; a cached page is never
  re-fetched within CACHE_MAX_AGE_DAYS (30) days.
- resumable: progress.jsonl plus the cache; a re-run continues, not restarts.
  A batch's progress record is written only AFTER its staging DB write
  succeeds, so a crash mid-run re-processes the batch instead of dropping its
  facts (S2-2).
- facts only: marketing descriptions, ratings and chain photos are never
  stored or re-hosted; image_url is kept as a link pointer, image_license
  stays NULL, and the "Pogledaj u trgovini" link goes to the chain page.

The live cjena DB is read-only. Its DSN is never hard-coded: set CJENA_RO_DSN,
or the rig credential /etc/cjena/ro-db-password.cred is decrypted with
systemd-creds (resolve_live_dsn). All fact writes go to cjena_facts_konzum.

Usage:
  uv run python scripts/konzum_facts.py                 # full run (resumable)
  uv run python scripts/konzum_facts.py --limit 700     # bounded sample
  uv run python scripts/konzum_facts.py --only-url URL  # single page (E2E proof)

Dependencies: asyncpg (repo venv). Everything else is stdlib.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    import asyncpg
except ImportError:  # pragma: no cover
    sys.exit("asyncpg is required; run with the repo venv (uv run python ...)")

BASE_URL = "https://www.konzum.hr"
SITEMAP_URL = f"{BASE_URL}/sitemap_products.xml"
ROBOTS_URL = f"{BASE_URL}/robots.txt"

# Generic, non-spoofed User-Agent (issue rule: "generic User-Agent").
USER_AGENT = (
    "razbojnice-facts-crawler/1.0 (product facts; 1 req/s; "
    "+https://github.com/bureksirovic-web/necesrazbojnice-crawler)"
)

REQUEST_DELAY = 1.0  # seconds; <= 1 request/second per host (issue rule)
CACHE_MAX_AGE_DAYS = 30  # never re-fetch a cached page within 30 days (issue rule)
SITEMAP_MAX_AGE_HOURS = 24
ROBOTS_MAX_AGE_DAYS = 7
SKU_MAP_MAX_AGE_DAYS = 7
FETCH_TIMEOUT = 30
FETCH_ATTEMPTS = (
    3  # per URL; transient failures are recorded, not silently retried forever
)

DEFAULT_CACHE_DIR = "/home/tomi/Research/jobs/2026-12-06-cjena-hr/pdp-cache"
STAGING_DSN = (
    "postgresql:///cjena_facts_konzum"  # our own staging DB; all writes go here
)
RO_CRED_FILE = "/etc/cjena/ro-db-password.cred"  # rig credential pattern


def resolve_live_dsn() -> str:
    """READ-ONLY live DB DSN, no credential in the repo.

    Order: CJENA_RO_DSN env var, else the rig credential file decrypted with
    systemd-creds (same pattern as scripts/backfill_freshness.py and the
    evidence/ loadtests). The role must be SELECT-only (cjena_ro).
    """
    dsn = os.environ.get("CJENA_RO_DSN", "")
    if dsn:
        return dsn
    try:
        pw = subprocess.run(
            ["sudo", "-n", "systemd-creds", "decrypt", RO_CRED_FILE],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        sys.exit(
            "ERROR: live DB DSN unavailable. Set CJENA_RO_DSN or make the "
            f"rig credential {RO_CRED_FILE} decryptable (systemd-creds). "
            f"Detail: {exc}"
        )
    return f"postgresql://cjena_ro:{pw}@127.0.0.1:5432/cjena"


# EU 1169/2011 Annex II allergens, Croatian keywords (data values, not code).
ALLERGEN_VOCAB = [
    "žitarice koje sadrže gluten",
    "gluten",
    "rakovi",
    "riba",
    "jaja",
    "kikiriki",
    "soja",
    "mlijeko",
    "orašasti plodovi",
    "celjer",
    "gorušica",
    "sezam",
    "sulfiti",
]

# Nutrition declaration label (Croatian, as printed) -> canonical jsonb key.
NUTRIENT_MAP = {
    "energija (kj/kcal)": "energy",  # special-cased: "kJ/kcal"
    "masti (g)": "fat_g",
    "od kojih zasićene masne kiseline (g)": "saturates_g",
    "ugljikohidrati (g)": "carbohydrates_g",
    "od kojih šećeri (g)": "sugars_g",
    "bjelančevine (g)": "protein_g",
    "sol (g)": "salt_g",
    "vlakna (g)": "fiber_g",
}

# "Opis proizvoda" definition-list labels (Croatian) -> field name.
DETAIL_MAP = {
    "neto količina": "net_qty",
    "sastojci / sastav": "ingredients",
    "izjava o alergenima": "allergen_statement",
    "uvjeti čuvanja": "storage",
    "zemlja podrijetla (mjesto podrijetla)": "origin",
    "zemlja podrijetla": "origin",
    "proizvođač": "producer",
    "odgovorna osoba / stavlja na tržište": "responsible_person",
}


def norm(s: str) -> str:
    """Lowercase and collapse whitespace for label matching."""
    return re.sub(r"\s+", " ", s).strip().lower()


def ean_check_digit_ok(code: str) -> bool:
    """GS1 check-digit validation for EAN-8/12/13/14."""
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        return False
    body, check = code[:-1], int(code[-1])
    # Weights run 3,1,3,1,... starting from the last body digit (right to left).
    total = 0
    for i, ch in enumerate(reversed(body)):
        total += (3 if i % 2 == 0 else 1) * int(ch)
    return (10 - total % 10) % 10 == check


def parse_decimal(value: str) -> float | None:
    """'0,08' -> 0.08; returns None when unparseable."""
    v = (
        value.strip().replace(".", "").replace(",", ".")
        if "," in value
        else value.strip()
    )
    try:
        return float(v)
    except ValueError:
        return None


class RateGate:
    """Enforces >= REQUEST_DELAY seconds between any two requests to the host."""

    def __init__(self, delay: float = REQUEST_DELAY):
        self.delay = delay
        self._last = 0.0

    def wait(self) -> None:
        elapsed = time.monotonic() - self._last
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last = time.monotonic()


# --------------------------------------------------------------------------
# Fetching with on-disk cache
# --------------------------------------------------------------------------


def cache_paths(cache_dir: Path, url: str) -> tuple[Path, Path]:
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    return cache_dir / f"{key}.html", cache_dir / f"{key}.meta.json"


def fetch_cached(
    url: str, cache_dir: Path, gate: RateGate, max_age_days: float
) -> tuple[str | None, str]:
    """Return (html, status). html is None when the page could not be fetched.

    A cached 200 response younger than max_age_days is never re-fetched.
    """
    html_path, meta_path = cache_paths(cache_dir, url)
    if html_path.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            meta = {}
        age_days = (
            dt.datetime.now(dt.timezone.utc)
            - dt.datetime.fromisoformat(
                meta.get("fetched_at", "1970-01-01T00:00:00+00:00")
            )
        ).total_seconds() / 86400
        if meta.get("status") == 200 and age_days < max_age_days:
            return html_path.read_text(encoding="utf-8", errors="replace"), "cache"
    gate.wait()
    last_err = "unknown"
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT, "Accept-Language": "hr"}
            )
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                status = resp.status
            meta_path.write_text(
                json.dumps(
                    {
                        "url": url,
                        "status": status,
                        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    }
                ),
                encoding="utf-8",
            )
            html_path.write_text(body, encoding="utf-8")
            return body, "fetched"
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if exc.code == 404:
                break  # not transient; do not retry
            if attempt < FETCH_ATTEMPTS:
                gate.wait()
                time.sleep(2.0 * attempt)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_err = str(exc)
            if attempt < FETCH_ATTEMPTS:
                gate.wait()
                time.sleep(2.0 * attempt)
    meta_path.write_text(
        json.dumps(
            {
                "url": url,
                "status": None,
                "error": last_err,
                "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    return None, last_err


def fetch_plain(
    url: str, cache_dir: Path, gate: RateGate, max_age_days: float
) -> str | None:
    html, _status = fetch_cached(url, cache_dir, gate, max_age_days)
    return html


def robots_blocks_products(robots_text: str) -> list[str]:
    """Return the Disallow rules that block our crawl targets.

    Standard robots.txt prefix semantics: a rule blocks a request path when
    the path starts with the rule string. We crawl /web/products pages, so a
    rule blocks us when it is a prefix of "/web/products" or of
    "/web/products/<slug>". This includes trailing-slash forms such as
    "Disallow: /web/products/", which blocks every product page (prefix of
    "/web/products/<slug>") even though it is not a prefix of the bare
    "/web/products" path. Rules apply only to User-agent groups that match
    "*" or our crawler token; an empty Disallow allows everything.
    """
    targets = ("/web/products", "/web/products/some-product-slug")
    ua_token = USER_AGENT.split("/")[0].lower()  # e.g. "razbojnice-facts-crawler"
    blocked: list[str] = []
    agent_matches = False  # current group applies to us?
    for line in robots_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            agent_matches = value == "*" or value.lower().startswith(ua_token)
            continue
        if key != "disallow" or not agent_matches or not value:
            continue
        if any(t.startswith(value) for t in targets):
            blocked.append(value)
    return blocked


def robots_allow_products(cache_dir: Path, gate: RateGate) -> bool:
    """Check robots.txt once; /web/products must not be disallowed."""
    text = fetch_plain(ROBOTS_URL, cache_dir, gate, ROBOTS_MAX_AGE_DAYS)
    if text is None:
        print(
            "WARNING: robots.txt unfetchable; assuming allowed (issue says /web/products is allowed)"
        )
        return True
    blocked = robots_blocks_products(text)
    if blocked:
        print(f"ERROR: robots.txt disallows /web/products: {blocked}")
        return False
    return True


def load_sitemap(cache_dir: Path, gate: RateGate) -> list[tuple[str, str | None]]:
    """Return [(url, lastmod)] product URLs from sitemap_products.xml."""
    text = fetch_plain(SITEMAP_URL, cache_dir, gate, SITEMAP_MAX_AGE_HOURS / 24)
    if text is None:
        sys.exit("ERROR: cannot fetch sitemap_products.xml")
    urls: list[tuple[str, str | None]] = []
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    root = ET.fromstring(text)
    for url_el in root.findall("sm:url", ns):
        loc = url_el.findtext("sm:loc", default="", namespaces=ns).strip()
        lastmod = url_el.findtext("sm:lastmod", default=None, namespaces=ns)
        if "/web/products/" in loc:
            urls.append((loc, lastmod.strip() if lastmod else None))
    return urls


# --------------------------------------------------------------------------
# sku -> EAN mapping from the READ-ONLY live DB (cached snapshot)
# --------------------------------------------------------------------------


async def load_sku_map(live_dsn: str, cache_dir: Path) -> dict[str, str]:
    """chain_products.code -> products.ean for chain 'konzum' (read-only)."""
    snap_path = cache_dir / "sku_map_konzum.json"
    if snap_path.exists():
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            age_days = (
                dt.datetime.now(dt.timezone.utc)
                - dt.datetime.fromisoformat(snap["built_at"])
            ).total_seconds() / 86400
            if age_days < SKU_MAP_MAX_AGE_DAYS:
                return snap["map"]
        except (json.JSONDecodeError, OSError, KeyError):
            pass
    conn = await asyncpg.connect(live_dsn)
    try:
        rows = await conn.fetch(
            """
            SELECT cp.code, p.ean
            FROM chain_products cp
            JOIN products p ON p.id = cp.product_id
            JOIN chains c ON c.id = cp.chain_id
            WHERE c.code = 'konzum' AND p.ean IS NOT NULL
            """
        )
    finally:
        await conn.close()
    mapping = {r["code"]: r["ean"] for r in rows}
    snap_path.write_text(
        json.dumps(
            {"built_at": dt.datetime.now(dt.timezone.utc).isoformat(), "map": mapping}
        ),
        encoding="utf-8",
    )
    return mapping


# --------------------------------------------------------------------------
# Page parsing
# --------------------------------------------------------------------------


def extract_ldjson_product(html: str) -> dict | None:
    for m in re.finditer(
        r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", html, re.S | re.I
    ):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for d in candidates:
            if isinstance(d, dict) and d.get("@type") == "Product":
                return d
    return None


def find_ean_on_page(html: str, ldjson: dict | None) -> str | None:
    """EAN/GTIN shown on the page: ld+json gtin fields, meta tags, or labeled text."""
    if ldjson:
        for key in ("gtin", "gtin13", "gtin14", "gtin8", "ean", "isbn"):
            v = ldjson.get(key)
            if isinstance(v, str) and ean_check_digit_ok(v.strip()):
                return v.strip()
    for m in re.finditer(
        r'<meta[^>]+(?:property|name|itemprop)="[^"]*(?:gtin|ean)[^"]*"[^>]+content="([^"]+)"',
        html,
        re.I,
    ):
        v = m.group(1).strip()
        if ean_check_digit_ok(v):
            return v
    for m in re.finditer(r"\b(?:EAN|GTIN|Barkod)\b\s*[:：]?\s*([0-9]{8,14})", html):
        v = m.group(1)
        if ean_check_digit_ok(v):
            return v
    return None


def parse_nutrition(html: str) -> dict | None:
    """Nutrition per 100 g/ml from the 'Nutritivna deklaracija' section.

    Prefers the full 'Prosječna hranjiva vrijednost' table; falls back to the
    nt-icon list. Returns None when the page shows no declaration.
    """
    if "Nutritivna deklaracija" not in html:
        return None
    # Preferred: the declaration table (thead "Prosječna hranjiva vrijednost").
    table_m = re.search(
        r"<table[^>]*>\s*<thead[^>]*>.*?Prosječna hranjiva vrijednost.*?</thead>\s*<tbody[^>]*>(.*?)</tbody>",
        html,
        re.S | re.I,
    )
    pairs: list[tuple[str, str]] = []
    if table_m:
        pairs = [
            (a.strip(), b.strip())
            for a, b in re.findall(
                r"<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>", table_m.group(1), re.S
            )
        ]
    else:
        # Fallback: icon list (nt-title / value spans).
        titles = re.findall(r'<span class="nt-title">(.*?)</span>', html, re.S)
        values = re.findall(r'<span class="value">(.*?)</span>', html, re.S)
        pairs = list(zip(titles, values))
    if not pairs:
        return None
    nutrients: dict[str, object] = {}
    raw_labels: dict[str, str] = {}
    for label, value in pairs:
        key = NUTRIENT_MAP.get(norm(re.sub(r"<[^>]+>", "", label)))
        if key is None:
            continue
        raw_labels[label.strip()] = value.strip()
        if key == "energy":
            parts = re.split(r"\s*/\s*", value)
            if len(parts) == 2:
                kj, kcal = parse_decimal(parts[0]), parse_decimal(parts[1])
                if kj is not None:
                    nutrients["energy_kJ"] = kj
                if kcal is not None:
                    nutrients["energy_kcal"] = kcal
            else:
                v = parse_decimal(value)
                if v is not None:
                    nutrients["energy_kJ"] = v
        else:
            v = parse_decimal(value)
            if v is not None:
                nutrients[key] = v
    if not nutrients:
        return None
    return {"per": "100 g/ml", "values": nutrients, "labels_as_printed": raw_labels}


def parse_detail_list(html: str) -> dict[str, str]:
    """The 'Opis proizvoda' <dt>/<dd> pairs -> {field: value}."""
    out: dict[str, str] = {}
    m = re.search(r"Opis proizvoda(.*?)(?:<section|</main|<footer)", html, re.S)
    scope = m.group(1) if m else html
    dts = re.findall(r"<dt[^>]*>(.*?)</dt>", scope, re.S)
    dds = re.findall(r"<dd[^>]*>(.*?)</dd>", scope, re.S)
    for dt_text, dd_text in zip(dts, dds):
        clean_dt = norm(re.sub(r"<[^>]+>", "", dt_text)).rstrip(":")
        field = DETAIL_MAP.get(clean_dt)
        if field:
            value = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", dd_text)).strip()
            if value:
                out[field] = value
    return out


def extract_allergens(details: dict[str, str]) -> list[str]:
    """Allergen list from the 'Izjava o alergenima' text plus ALLERGEN_VOCAB
    matches among fully-uppercase tokens in the ingredients list."""
    found: list[str] = []
    statement = details.get("allergen_statement", "")
    ingredients = details.get("ingredients", "")
    texts = [statement, ingredients]
    for text in texts:
        low = text.lower()
        for term in ALLERGEN_VOCAB:
            if term in low and term not in found:
                found.append(term)
    # Uppercase ingredient tokens that name an allergen (e.g. "MLIJEKO", "JAJA").
    for token in re.findall(r"\b[AČĆDĐEŠŽ-]{4,}\b", ingredients):
        low = token.lower()
        for term in ALLERGEN_VOCAB:
            if (term in low or low in term) and term not in found:
                found.append(term)
                break
    return found


def parse_page(html: str, url: str, lastmod: str | None) -> dict:
    """Parse one product page into a facts dict. Never raises for missing blocks."""
    ldjson = extract_ldjson_product(html)
    page_ean = find_ean_on_page(html, ldjson)
    nutrition = parse_nutrition(html)
    details = parse_detail_list(html)
    allergens = extract_allergens(details)

    fields: dict[str, object] = {}
    fields["nutrition"] = nutrition
    if details.get("net_qty"):
        fields["net_qty"] = details["net_qty"]
    if details.get("ingredients"):
        fields["ingredients"] = details["ingredients"]
    if allergens:
        fields["allergens"] = allergens
    if details.get("storage"):
        fields["storage"] = details["storage"]
    if details.get("origin"):
        fields["origin"] = details["origin"]
    # producer: explicit "Proizvođač", else the responsible person / marketor.
    producer = details.get("producer") or details.get("responsible_person")
    if producer:
        fields["producer"] = producer
    brand = None
    if ldjson and isinstance(ldjson.get("brand"), str) and ldjson["brand"].strip():
        brand = ldjson["brand"].strip()
        # ld+json brand is often ALL-CAPS supplier name; keep as printed.
    if brand:
        fields["brand"] = brand
    image_url = None
    if (
        ldjson
        and isinstance(ldjson.get("image"), str)
        and ldjson["image"].startswith("http")
    ):
        image_url = ldjson["image"]  # link pointer only; we never re-host chain photos

    has_product_block = ldjson is not None or bool(details) or nutrition is not None
    return {
        "url": url,
        "lastmod": lastmod,
        "sku": (ldjson or {}).get("sku") if ldjson else None,
        "name": (ldjson or {}).get("name") if ldjson else None,
        "page_ean": page_ean,
        "has_product_block": has_product_block,
        "fields": fields,
        "image_url": image_url,
    }


def match_ean(parsed: dict, sku_map: dict[str, str]) -> tuple[str | None, str]:
    """Return (ean, match_method). page_ean wins; else chain sku -> our EAN."""
    if parsed["page_ean"] and ean_check_digit_ok(parsed["page_ean"]):
        return parsed["page_ean"], "page_ean"
    sku = parsed.get("sku")
    if sku:
        ean = sku_map.get(str(sku))
        if ean and ean_check_digit_ok(ean):
            return ean, "chain_sku"
    return None, "unmatched"


# --------------------------------------------------------------------------
# Staging DB writes (ONLY destination for facts)
# --------------------------------------------------------------------------

PRODUCT_INFO_DDL = """
CREATE TABLE IF NOT EXISTS product_info (
    ean           text PRIMARY KEY,
    brand         text,
    net_qty       text,
    ingredients   text,
    allergens     text[],
    nutrition     jsonb,
    storage       text,
    origin        text,
    producer      text,
    image_url     text,
    image_license text,
    sources       jsonb,
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS konzum_unmatched (
    url        text PRIMARY KEY,
    sku        text,
    name       text,
    brand      text,
    facts      jsonb,
    reason     text,
    created_at timestamptz NOT NULL DEFAULT now()
);
"""

UPSERT_SQL = """
INSERT INTO product_info
    (ean, brand, net_qty, ingredients, allergens, nutrition, storage, origin,
     producer, image_url, image_license, sources, updated_at)
VALUES
    ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, NULL, $11, now())
ON CONFLICT (ean) DO UPDATE SET
    brand         = COALESCE(EXCLUDED.brand, product_info.brand),
    net_qty       = COALESCE(EXCLUDED.net_qty, product_info.net_qty),
    ingredients   = COALESCE(EXCLUDED.ingredients, product_info.ingredients),
    allergens     = COALESCE(EXCLUDED.allergens, product_info.allergens),
    nutrition     = COALESCE(EXCLUDED.nutrition, product_info.nutrition),
    storage       = COALESCE(EXCLUDED.storage, product_info.storage),
    origin        = COALESCE(EXCLUDED.origin, product_info.origin),
    producer      = COALESCE(EXCLUDED.producer, product_info.producer),
    image_url     = COALESCE(EXCLUDED.image_url, product_info.image_url),
    sources       = product_info.sources || EXCLUDED.sources,
    updated_at    = now()
"""


async def ensure_staging_schema(staging_dsn: str) -> None:
    conn = await asyncpg.connect(staging_dsn)
    try:
        await conn.execute(PRODUCT_INFO_DDL)
    finally:
        await conn.close()


async def write_facts(
    staging_dsn: str, matched: list[dict], unmatched: list[dict]
) -> None:
    conn = await asyncpg.connect(staging_dsn)
    try:
        for p in matched:
            f = p["fields"]
            sources = {
                "konzum": {
                    "url": p["url"],
                    "lastmod": p.get("lastmod"),
                    "fetched_at": p.get("fetched_at"),
                    "match_method": p.get("match_method"),
                    "fields": sorted(
                        k for k, v in f.items() if v not in (None, [], {})
                    ),
                    "note": "facts only (EU 1169/2011); image_url is a link pointer, no re-hosting",
                }
            }
            await conn.execute(
                UPSERT_SQL,
                p["ean"],
                f.get("brand"),
                f.get("net_qty"),
                f.get("ingredients"),
                f.get("allergens"),
                json.dumps(f["nutrition"], ensure_ascii=False)
                if f.get("nutrition")
                else None,
                f.get("storage"),
                f.get("origin"),
                f.get("producer"),
                p.get("image_url"),
                json.dumps(sources, ensure_ascii=False),
            )
        for p in unmatched:
            await conn.execute(
                """
                INSERT INTO konzum_unmatched (url, sku, name, brand, facts, reason)
                VALUES ($1, $2, $3, $4, $5, $6)
                ON CONFLICT (url) DO UPDATE SET
                    sku = EXCLUDED.sku, name = EXCLUDED.name, brand = EXCLUDED.brand,
                    facts = EXCLUDED.facts, reason = EXCLUDED.reason, created_at = now()
                """,
                p["url"],
                p.get("sku"),
                p.get("name"),
                (p.get("fields") or {}).get("brand"),
                json.dumps(p.get("fields") or {}, ensure_ascii=False),
                p.get(
                    "match_reason", "no valid EAN on page and sku not in chain_products"
                ),
            )
    finally:
        await conn.close()


async def flush_batch(
    cache_dir: Path,
    staging_dsn: str,
    matched: list[dict],
    unmatched: list[dict],
    progress_recs: list[dict],
) -> None:
    """Write one batch of facts to staging, THEN record its progress.

    The progress records are appended only after write_facts returns without
    raising, so a crash between parse and DB write leaves the URL unmarked in
    progress.jsonl and a re-run re-processes it (S2-2). If write_facts
    raises, no progress record is written for that batch.
    """
    await write_facts(staging_dsn, matched, unmatched)
    for rec in progress_recs:
        append_progress(cache_dir, rec)


# --------------------------------------------------------------------------
# Run loop (resumable)
# --------------------------------------------------------------------------


def load_progress(cache_dir: Path) -> dict[str, dict]:
    """url -> latest progress record from progress.jsonl."""
    progress: dict[str, dict] = {}
    path = cache_dir / "progress.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                progress[rec["url"]] = rec
            except (json.JSONDecodeError, KeyError):
                continue
    return progress


def append_progress(cache_dir: Path, rec: dict) -> None:
    with (cache_dir / "progress.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


async def run(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    gate = RateGate()

    if not robots_allow_products(cache_dir, gate):
        return 2

    sitemap = load_sitemap(cache_dir, gate)
    print(f"sitemap: {len(sitemap)} product URLs")

    progress = load_progress(cache_dir)
    done_terminal = {"ok", "no_facts", "unmatched"}
    todo: list[tuple[str, str | None]] = []
    for url, lastmod in sitemap:
        rec = progress.get(url)
        if rec and rec.get("status") in done_terminal and not args.force:
            continue
        todo.append((url, lastmod))
    if args.limit:
        todo = todo[: args.limit]
    if args.only_url:
        todo = [(u, lm) for (u, lm) in sitemap if u == args.only_url] or [
            (args.only_url, None)
        ]
    print(
        f"todo this run: {len(todo)} URLs (skipped {len(sitemap) - len(todo)} already done / out of scope)"
    )

    live_dsn = args.live_dsn or resolve_live_dsn()
    sku_map = await load_sku_map(live_dsn, cache_dir)
    print(f"sku->ean map: {len(sku_map)} Konzum article codes")

    await ensure_staging_schema(args.staging_dsn)

    stats = {
        "fetched": 0,
        "cache": 0,
        "http_error": 0,
        "no_product_block": 0,
        "no_facts": 0,
        "matched": 0,
        "unmatched": 0,
    }
    matched_rows: list[dict] = []
    unmatched_rows: list[dict] = []
    # Progress records for rows that carry facts are deferred: they are
    # appended to progress.jsonl only AFTER the staging DB write for their
    # batch succeeds (S2-2 fix). A crash between parse and write therefore
    # leaves the URL unmarked, and a re-run re-processes it (the page comes
    # from cache, so no extra request is made). Records for outcomes that
    # involve no DB write (http_error/no_product_block/no_facts) are terminal
    # and safe to append immediately. matched_progress and
    # unmatched_progress stay index-parallel with matched_rows /
    # unmatched_rows so each batch can flush exactly its own records.
    matched_progress: list[dict] = []
    unmatched_progress: list[dict] = []
    t0 = time.monotonic()
    for i, (url, lastmod) in enumerate(todo, 1):
        html, status = fetch_cached(url, cache_dir, gate, CACHE_MAX_AGE_DAYS)
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        if html is None:
            stats["http_error"] += 1
            append_progress(
                cache_dir,
                {"url": url, "status": "http_error", "error": status, "ts": now_iso},
            )
            print(f"[{i}/{len(todo)}] {url} -> http_error ({status})")
            continue
        if status == "cache":
            stats["cache"] += 1
        else:
            stats["fetched"] += 1
        parsed = parse_page(html, url, lastmod)
        parsed["fetched_at"] = now_iso
        if not parsed["has_product_block"]:
            stats["no_product_block"] += 1
            append_progress(
                cache_dir, {"url": url, "status": "no_product_block", "ts": now_iso}
            )
            print(f"[{i}/{len(todo)}] {url} -> no_product_block")
            continue
        if not parsed["fields"]:
            stats["no_facts"] += 1
            append_progress(
                cache_dir, {"url": url, "status": "no_facts", "ts": now_iso}
            )
            print(f"[{i}/{len(todo)}] {url} -> no_facts")
            continue
        ean, method = match_ean(parsed, sku_map)
        if ean:
            parsed["ean"] = ean
            parsed["match_method"] = method
            stats["matched"] += 1
            matched_rows.append(parsed)
            matched_progress.append(
                {
                    "url": url,
                    "status": "ok",
                    "ean": ean,
                    "match_method": method,
                    "fields": sorted(parsed["fields"]),
                    "ts": now_iso,
                }
            )
            print(
                f"[{i}/{len(todo)}] {url} -> ok ean={ean} ({method}) fields={sorted(parsed['fields'])}"
            )
        else:
            stats["unmatched"] += 1
            parsed["match_reason"] = (
                "no valid EAN on page and sku not in chain_products (konzum)"
            )
            unmatched_rows.append(parsed)
            unmatched_progress.append(
                {
                    "url": url,
                    "status": "unmatched",
                    "sku": parsed.get("sku"),
                    "ts": now_iso,
                }
            )
            print(f"[{i}/{len(todo)}] {url} -> unmatched sku={parsed.get('sku')}")

    # Write facts in batches so a crash mid-run still leaves committed facts.
    # flush_batch writes the batch to staging FIRST and appends its progress
    # records only AFTER the write succeeds, so a re-run never skips a URL
    # whose facts were dropped (S2-2).
    BATCH = 50
    for start in range(0, len(matched_rows), BATCH):
        await flush_batch(
            cache_dir,
            args.staging_dsn,
            matched_rows[start : start + BATCH],
            [],
            matched_progress[start : start + BATCH],
        )
    for start in range(0, len(unmatched_rows), BATCH):
        await flush_batch(
            cache_dir,
            args.staging_dsn,
            [],
            unmatched_rows[start : start + BATCH],
            unmatched_progress[start : start + BATCH],
        )

    fetched_total = stats["fetched"] + stats["cache"]
    attempted = len(todo)
    parsed_ok = stats["matched"] + stats["unmatched"]
    summary = {
        "run_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "urls_in_sitemap": len(sitemap),
        "attempted_this_run": attempted,
        "wall_seconds": round(time.monotonic() - t0, 1),
        "stats": stats,
        "parse_success_rate": round(parsed_ok / fetched_total, 4)
        if fetched_total
        else None,
        "note": "parse_success_rate = pages yielding >=1 fact field / pages successfully read (fetch+cache)",
    }
    out_path = Path(args.summary_out)
    out_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR)
    ap.add_argument(
        "--live-dsn",
        default=None,
        help="READ-ONLY live DB DSN (default: CJENA_RO_DSN env or the rig "
        "credential /etc/cjena/ro-db-password.cred; no password in the repo)",
    )
    ap.add_argument(
        "--staging-dsn", default=STAGING_DSN, help="our staging DB; all writes go here"
    )
    ap.add_argument(
        "--limit", type=int, default=None, help="max new URLs to process this run"
    )
    ap.add_argument(
        "--only-url", default=None, help="process exactly this product URL (E2E proof)"
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="reprocess URLs marked done in progress.jsonl",
    )
    ap.add_argument(
        "--summary-out",
        default="/home/tomi/Research/jobs/2026-12-06-cjena-hr/konzum-facts-run-summary.json",
    )
    args = ap.parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
