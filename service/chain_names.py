"""Display names for retail chains (Cjena.hr addition, v2 API).

Upstream `/v1/chains/` returns chain CODES only (`konzum`, `ntl`, ...). The
public UI needs human display names ("Konzum", "NTL", ...). This is a static,
additive map keyed by the chain code each crawler module writes
(`crawler/store/*.py`'s `CHAIN` attribute). Unknown codes fall back to the
code itself, so a new chain never breaks a response — it just shows its code
until someone adds a name here.

Not a database table on purpose: display names are presentation metadata that
must be servable even before/without a data import, and upstream PR-ability
prefers zero schema change.
"""

from __future__ import annotations

# code -> Croatian display name. Codes match crawler/store/*.py CHAIN values
# (38 chains as of upstream c88ca36) plus the Bakmaz addition when it lands.
CHAIN_DISPLAY_NAMES: dict[str, str] = {
    "bipa": "Bipa",
    "boso": "Boso",
    "branka": "Branka",
    "brodokomerc": "Brodokomerc",
    "bure": "Bure",
    "djelo_vodice": "Djelo Vodice",
    "dm": "dm",
    "dukat": "Dukat",
    "eurospin": "Eurospin",
    "gavranovic": "Gavranović",
    "ina": "INA",
    "inovine": "iNovine",
    "jadranka_trgovina": "Jadranka Trgovina",
    "kaufland": "Kaufland",
    "konzum": "Konzum",
    "ktc": "KTC",
    "lidl": "Lidl",
    "lorenco": "Lorenzo",
    "metro": "Metro",
    "mueller": "Müller",
    "ntl": "NTL",
    "petcentar": "Pet Centar",
    "petrol": "Petrol",
    "pivac": "Pivac",
    "plodine": "Plodine",
    "ribola": "Ribola",
    "roto": "Roto",
    "spar": "Spar",
    "stanic": "Diskont Stanić",
    "stridon": "Stridon",
    "studenac": "Studenac",
    "tisak": "Tisak",
    "tommy": "Tommy",
    "trgocentar": "Trgocentar",
    "trgovina-krk": "Trgovina Krk",
    "vrutak": "Vrutak",
    "zabac": "Žabac",
    "zoocity": "ZooCity",
}


def chain_display_name(code: str) -> str:
    """Human display name for a chain code; the code itself as fallback."""
    return CHAIN_DISPLAY_NAMES.get(code, code)
