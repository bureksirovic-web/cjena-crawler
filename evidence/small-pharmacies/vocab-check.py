"""Scratch: verify the pharmacy keyword vocabulary matches 0 of the 292
Građevinska apoteka names (audit claim in gradjevinska-sku-audit.txt)."""

import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = ET.parse(Path(__file__).parent / "gradjevinska-apoteka.hr.xml").getroot()
NAMES = [(e.findtext("naziv") or "").strip() for e in ROOT.findall("proizvod")]


def fold(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    ).lower()


FOLDED = [fold(n) for n in NAMES]

# Broad candidate pharmacy/OTC vocabulary; test each against the 292 names.
CANDIDATES = [
    "apoteka",
    "ljekarna",
    "tablet",
    "kapsul",
    "sirup",
    "vitamin",
    "antisept",
    "analgetik",
    "antibiotik",
    "paracetamol",
    "ibruprofen",
    "injekcij",
    "ortoped",
    "hirurg",
    "medic",
    "zdrav",
    "fitoterapij",
    "homeopatij",
    "sapun",
    "dezinfek",
    "sanitar",
    "gel",
    "krema",
    "mast",
    "ulje",
    "mask",
    "spanje",
    "zubn",
    "past",
    "bandaz",
    "oblustav",
    "prevez",
    "tampon",
    "vatika",
    "steril",
    "terap",
    "balneolog",
    "rehabilit",
    "invalid",
    "ortop",
    "krem",
    "losjon",
    "balzam",
    "esencijal",
    "aromaterapij",
    "hierofarm",
    "homeopat",
    "kupka",
    "tus",
    "sabun",
    "dezinficij",
    "higijen",
    "kozmetik",
    "dermat",
    "triholog",
    "podolog",
    "optici",
    "naocle",
    "leca",
    "sluznin",
    "grlo",
    "kasalj",
    "temperature",
    "bol",
    "upala",
    "infekcij",
    "gljivice",
    "ekcem",
    "akne",
]

print("matches per candidate keyword:")
any_match = False
for kw in CANDIDATES:
    hits = [n for n, f in zip(NAMES, FOLDED) if kw in f]
    if hits:
        any_match = True
        print(f"  {kw!r}: {len(hits)} hits -> {hits[:4]}")
if not any_match:
    print("  (no candidate matches any of the 292 names)")
print("done")
