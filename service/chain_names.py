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
# (38 chains as of upstream c88ca36, plus the Bakmaz addition when it lands,
# plus the 21 NN 101/2026 retail-coverage adapters registered via #632).
CHAIN_DISPLAY_NAMES: dict[str, str] = {
    "auto_hrvatska": "Auto Hrvatska",
    "babycenter": "Baby Center",
    "bauhaus": "Bauhaus",
    "bigbang": "Big Bang",
    "biofarm": "Biofarm",
    "bipa": "Bipa",
    "boso": "Boso",
    "branka": "Branka",
    "brodokomerc": "Brodokomerc",
    "bure": "Bure",
    "cakovec": "Ljekarna Čakovec",
    "centar_tehnike": "Centar tehnike",
    "dajkovic": "Ljekarna Nikola Dajković",
    "deichmann": "Deichmann",
    "djelo_vodice": "Djelo Vodice",
    "dm": "dm",
    "dubrovnik": "Ljekarna Dubrovnik",
    "dukat": "Dukat",
    "dvorzak": "Ljekarne Dvoržak",
    "ekupi": "eKupi",
    "elbi_medikal": "Elbi Medikal",
    "emmezeta": "Emmezeta",
    "farmacia": "Farmacia",
    "eurospin": "Eurospin",
    "europa92": "Europa 92",
    "galesic": "Ljekarna Branka Galešić",
    "gavranovic": "Gavranović",
    "gljz": "Gradska ljekarna Zagreb",
    "gradjevinska_apoteka": "Građevinska apoteka",
    "hgspot": "HGSpot",
    "hocu_knjigu": "Hoću knjigu",
    "ina": "INA",
    "inovine": "iNovine",
    "instar": "Instar",
    "intersport": "Intersport",
    "istarske": "Istarske ljekarne",
    "ljzz": "Ljekarne Zagrebačke županije",
    "vzz": "Ljekarna Varaždinske županije",
    "ljekarna_rijeka": "Ljekarna Rijeka",
    "jadranka_trgovina": "Jadranka Trgovina",
    "jagatic": "Ljekarne Jagatić",
    "joukhadar": "Ljekarne Joukhadar",
    "jysk": "Jysk",
    "karlovac_svarca": "Karlovačka ljekarna Švarča",
    "krapina": "Ljekarna Krapinsko-zagorske županije",
    "kaufland": "Kaufland",
    "kemig4u": "Kemig4U",
    "konzum": "Konzum",
    "krizevci": "Ljekarna Križevci",
    "ktc": "KTC",
    "lepes": "Ljekarne LEPEŠ",
    "lesnina_xxxl": "Lesnina XXXL",
    "lidl": "Lidl",
    "links": "Links",
    "ljekarne_smz": "Ljekarne Sisačko-moslavačke županije",
    "ljekarne_srce": "Ljekarna Srce",
    "lorenco": "Lorenzo",
    "mandis": "Mandis Pharm Ljekarne",
    "marusic": "Ljekarna Marušić",
    "metro": "Metro",
    "mueller": "Müller",
    "natura": "Natura",
    "ntl": "NTL",
    "petcentar": "Pet Centar",
    "petrol": "Petrol",
    "pevex": "Pevex",
    "pivac": "Pivac",
    "plantak": "Ljekarna Plantak",
    "plodine": "Plodine",
    "prima_pharme": "Prima Pharme",
    "primapharme": "Ljekarne Prima Pharme",
    "ribola": "Ribola",
    "roto": "Roto",
    "salus": "Ljekarna Salus",
    "sdz": "Ljekarna Splitsko-dalmatinske županije",
    "shibenik": "Ljekarna Šibenik",
    "skolska_knjiga": "Školska knjiga",
    "skupnjak": "Ljekarne Skupnjak",
    "spar": "Spar",
    "sportvision": "Sport Vision",
    "stanic": "Diskont Stanić",
    "stridon": "Stridon",
    "studenac": "Studenac",
    "talan": "Ljekarne Talan",
    "tisak": "Tisak",
    "tokic": "Tokić",
    "tommy": "Tommy",
    "trgocentar": "Trgocentar",
    "trgovina-krk": "Trgovina Krk",
    "vasezdravlje": "Ljekarne Vaše zdravlje",
    "vrutak": "Vrutak",
    "vukovic": "Ljekarne Vuković",
    "zabac": "Žabac",
    "zadar": "Ljekarna Zadar",
    "zoocity": "ZooCity",
}


def chain_display_name(code: str) -> str:
    """Human display name for a chain code; the code itself as fallback."""
    return CHAIN_DISPLAY_NAMES.get(code, code)
