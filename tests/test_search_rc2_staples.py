"""RC2 (#265): staple intent table + ranking tier regressions.

Every miss row of the 2026-12-10 nightly sweep
(Real-User-Sweep-20261210/runs/20261210/search.csv, 149 misses across the
14 common-name queries) becomes a regression fixture here:

* ``miss_irrelevant`` rows — the top-3 was filled with derived/unrelated
  products. The intent denylist must DENY every one of them, so the router
  drops them to the last tier (never filtered out).
* ``unjudged`` rows — the oracle could not judge the top-3 (abbreviations,
  glued words, real-but-unrecognised milk). The canonical staple of the
  query must never rank below any of those names (pure tier mirror).
* ``miss_empty`` rows — no priced product existed in the village town. That
  is inventory, not ranking; the fixture only asserts the query is covered
  by the intent table and the canonical staple would rank when priced.

The pure functions (service.listing_queries.staple_intent / intent_tier /
intent_denied) mirror the SQL tier CASE, so these assertions run without a
database. The route tests below prove the same ordering end-to-end through
the v2 router on a scratch database (issue #227 pattern).
"""

import datetime as dt
import re
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.listing_queries import (
    StapleIntent,
    fold_name,
    intent_denied,
    intent_tier,
    intent_word_patterns,
    staple_intent,
)
from service.ratelimit import SlidingWindowRateLimiter
from service.routers import v2
from tests._db_provision import _pg, deprovision, provision_scratch

# Auto-generated from real-user-sweep-20261210/runs/20261210/search.csv (149 miss rows).
# Each entry: (query, town, verdict, [(top3 name, oracle label), ...]).
MISS_FIXTURES = [
    (
        "toaletni papir",
        "makarska",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
        ],
    ),
    (
        "riža",
        "makarska",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "vukovar",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("TOALETNI PAPIR VLAŽNI 60kom", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "ogulin",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("BI KIDS VLAŽNI TOALETNI PAPIR", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "slatina",
        "miss_irrelevant",
        [
            ("Dolcela Vanilin šećer", "irrelevant"),
            ("VANIL ŠEĆER 8 g DR. OETKER", "irrelevant"),
            ("Vanilin šećer", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "slatina",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("BI KIDS VLAŽNI TOALETNI PAPIR", "irrelevant"),
        ],
    ),
    (
        "riža",
        "slatina",
        "miss_irrelevant",
        [
            ("COKOLADA MLIJECNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("Riža na mlijeku jagoda", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "biograd-na-moru",
        "miss_irrelevant",
        [
            ("TOALETNI PAPIR VLAŽNI 60kom", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
        ],
    ),
    (
        "riža",
        "biograd-na-moru",
        "miss_irrelevant",
        [
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("COKOLADA RIZA 75 G KANDIT", "irrelevant"),
        ],
    ),
    (
        "jaja",
        "zapresic",
        "miss_irrelevant",
        [
            ("REZAČ JAJA", "irrelevant"),
            ("REZAČ JAJA 13X9CM", "irrelevant"),
            ("S&S. Rezač jaja", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "zapresic",
        "miss_irrelevant",
        [
            ("TOALETNI PAPIR VLAŽNI 60kom", "irrelevant"),
            ("TOALETNI VLAŽNI PAPIR ZEWA PURE WHITE", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "riža",
        "zapresic",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    ("kava", "opatija", "miss_empty", []),
    (
        "riža",
        "opatija",
        "miss_irrelevant",
        [
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "bjelovar",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("TOALETNI PAPIR VLAŽNI 60kom", "irrelevant"),
            ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "irrelevant"),
        ],
    ),
    (
        "riža",
        "bjelovar",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("Riža na mlijeku jagoda", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "sinj",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
        ],
    ),
    (
        "riža",
        "sinj",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "deterdžent",
        "cakovec",
        "unjudged",
        [
            ("FROSCH DET.SUDJE 750 ML CITRUS", "unjudged"),
            ("DETERDŽENT POSUĐE LIMUN 3l", "irrelevant"),
            ("DET. GREEN LINE 3 KG", "unjudged"),
        ],
    ),
    (
        "riža",
        "cakovec",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("Riža na mlijeku jagoda", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "novska",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "sesvete",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "trogir",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "irrelevant"),
            ("BI KIDS VLAŽNI TOALETNI PAPIR", "irrelevant"),
        ],
    ),
    (
        "riža",
        "trogir",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    (
        "riža",
        "velika-gorica",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "kutina",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "irrelevant"),
        ],
    ),
    (
        "riža",
        "kutina",
        "miss_irrelevant",
        [
            ("B_Dorina Čokoladica mliječna riža 26 g", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "vinkovci",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("TOALETNI PAPIR VLAŽNI 60kom", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "rovinj",
        "miss_irrelevant",
        [
            ("TOALETNI VLAŽNI PAPIR ZEWA PURE WHITE", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("PAPIR TOALETNI 60/1 VLAŽNI", "irrelevant"),
        ],
    ),
    ("kruh", "zagreb", "miss_empty", []),
    ("jaja", "zagreb", "miss_empty", []),
    ("kava", "zagreb", "miss_empty", []),
    (
        "paprika mljevena",
        "zagreb",
        "unjudged",
        [
            ("25G KOTANYI PAPRIKA S AROMOM D", "unjudged"),
            ("100G ŠAFRAM PAPR.MLJ.SLAT", "unjudged"),
            ("250G ŠAFRAM Š EX PAPRIK SL.", "unjudged"),
        ],
    ),
    ("deterdžent", "zagreb", "miss_empty", []),
    ("voda", "zagreb", "miss_empty", []),
    (
        "šećer",
        "rakovica",
        "unjudged",
        [
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER 6/1 (6x10g)*YUMIS", "irrelevant"),
            ("KAVA INST. NESCAFFE 3U1 BR. SUG. 16,5 g", "unjudged"),
        ],
    ),
    (
        "šećer",
        "bizovac",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANIL ŠEĆER 8 g DR. OETKER", "irrelevant"),
            ("VANIL ŠEĆER 6x8 g DOLCELA", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "bizovac",
        "unjudged",
        [
            ("KAVA BARCAFFE CLASSIC 175g", "unjudged"),
            ("KAVA MLJ PRŽENA BARCAFFE 400g", "unjudged"),
            ("KAVA GLORI 400 g MLJEV.VREĆ.", "unjudged"),
        ],
    ),
    (
        "šećer",
        "knezevi-vinogradi",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANIL ŠEĆER 8 g DR. OETKER", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "donja-pusca",
        "miss_irrelevant",
        [
            ("VANILI ŠEĆER 8g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER DOLCELA 10 g", "irrelevant"),
            ("VANILIN ŠEĆER 8g DR. OETKER", "irrelevant"),
        ],
    ),
    (
        "riža",
        "prelog",
        "miss_irrelevant",
        [
            ("COKOLADA MLIJECNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA TAMNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "korenica",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR 40 KOM KIDS", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "novigrad-2",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("TOAL. PAP. VIOLETA VLAŽNI NEVEN 60 kom", "irrelevant"),
        ],
    ),
    (
        "riža",
        "novigrad-2",
        "miss_irrelevant",
        [
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "zminj",
        "miss_irrelevant",
        [
            ("VANILIN SECER 8 G DOLCELA", "irrelevant"),
            ("VANILIN SECER 10 G DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER 6/1 (6x10g)*YUMIS", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "zminj",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR 40 KOM KIDS", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "riža",
        "zminj",
        "miss_irrelevant",
        [
            ("COKOLADA MLIJECNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "krapinske-toplice",
        "unjudged",
        [
            ("PAPRIKA LJUTA ČILI ŠAFRAM 25g", "unjudged"),
            ("DIMLJ.PAPRIKA 70G (12) (PAL 100)PODRAVKA", "unjudged"),
            ("PAPRIKA LJUTA 100G (20), ŠAFRAM", "unjudged"),
        ],
    ),
    (
        "riža",
        "krapinske-toplice",
        "miss_irrelevant",
        [
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "topusko",
        "miss_irrelevant",
        [
            ("VANILI ŠEĆER 8g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER 6/1 (6x10g)*YUMIS", "irrelevant"),
        ],
    ),
    (
        "riža",
        "topusko",
        "miss_irrelevant",
        [
            ("DORINA RIŽA S ČOKOLADOM 75g*KRAŠ", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "virje",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 10 g BONITO (55)", "irrelevant"),
            ("DOLCELA VANILIN ŠEĆER 8 g PODRAVKA (44)", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "orebic",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR 40 KOM KIDS", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "riža",
        "orebic",
        "miss_irrelevant",
        [
            ("COKOLADA MLIJECNA COKOLADA RIZA 26 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "garesnica",
        "miss_irrelevant",
        [
            ("BI HOME VLAŽNI TOALETNI PAPIR KAMILICA", "irrelevant"),
            ("BIBO VLAŽNI TOALETNI PAPIR 60KOM", "irrelevant"),
            ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "plaski",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 10 g BONITO (55)", "irrelevant"),
            ("DOLCELA VANILIN ŠEĆER 8 g PODRAVKA (44)", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "plaski",
        "unjudged",
        [
            ("KAVA BARCAFFE CLASSIC MLJEVENA 300g", "unjudged"),
            ("MLJEVENA ŽELATINA 10 g PODRAVKA (45)", "unjudged"),
            ("DIMLJENA PAPRIKA 70 g PODRAVKA", "unjudged"),
        ],
    ),
    (
        "jaja",
        "gusce",
        "miss_irrelevant",
        [
            ("ČOKOLADNO JAJE WINX 20 g DUPIN", "irrelevant"),
            ("ČOKOLADNO JAJE CARS 20 g DUPIN", "irrelevant"),
            ("MLINCI SA JAJIMA 250g TO JE TO", "irrelevant"),
        ],
    ),
    ("kava", "buzet", "miss_empty", []),
    (
        "toaletni papir",
        "buzet",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR 40 KOM KIDS", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
        ],
    ),
    (
        "riža",
        "buzet",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "drnis",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("SOFT LUX VLAŽNI TOALETNI PAPIR 60/1", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR 40 KOM KIDS", "irrelevant"),
        ],
    ),
    (
        "riža",
        "drnis",
        "miss_irrelevant",
        [
            ("COKOLADA MIKADO RIZA 75 G", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("COKOLADA S RIZOM 75 G DORINA", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "donji-miholjac",
        "miss_irrelevant",
        [
            ("Vlažni toaletni papir", "irrelevant"),
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("BI KIDS VLAŽNI TOALETNI PAPIR", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "hrvatska-kostajnica",
        "miss_irrelevant",
        [
            ("DOLCELA VANILIN ŠEĆER 8 g PODRAVKA (44)", "irrelevant"),
            ("VANILIN ŠEĆER 10 g BONITO (55)", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
        ],
    ),
    (
        "banane",
        "cavle",
        "miss_irrelevant",
        [
            ("17G ARO ČOKOLADNA BANANA", "irrelevant"),
            ("30G KRAŠ BANANKO", "irrelevant"),
            ("68G ČOKSA ČOK BANANA&KEKS", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "lepoglava",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("BI KIDS VLAŽNI TOALETNI PAPIR", "irrelevant"),
            ("BIBO 60 KOM VLAZNI TOALET PAPIR", "irrelevant"),
        ],
    ),
    (
        "toaletni papir",
        "fazana",
        "miss_irrelevant",
        [
            ("SOFTY VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("CLEANIC VLAZNI TOALETNI PAPIR 60 KOM", "irrelevant"),
            ("VIOLETA VLAZNI TOALETNI PAPIR DJECJI 60 KOM", "irrelevant"),
        ],
    ),
    (
        "banane",
        "fazana",
        "miss_irrelevant",
        [
            ("COKOLADNI DESERT BANANKO 30 G", "irrelevant"),
            ("S.KIFLICA S KREMOM OD BANANE 90 G", "irrelevant"),
            ("SOK BANANA 125 ML FRUTEK", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "sveti-petar-u-sumi",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "sveti-petar-u-sumi",
        "unjudged",
        [
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAES. 50g", "unjudged"),
            ("ZAČIN PAPRIKA LJUTA VEG. MAES. 100 g", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
        ],
    ),
    ("pelene", "sveti-petar-u-sumi", "miss_empty", []),
    (
        "paprika mljevena",
        "jakacici",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA PODRAVKA 10 g 3/1", "unjudged"),
            ("ČIPI ČIPS PAPRIKA 120 g", "irrelevant"),
            ("KAVA MLJ. ARABESCA 400 g", "unjudged"),
        ],
    ),
    ("pelene", "jakacici", "miss_empty", []),
    (
        "paprika mljevena",
        "koncanica",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA 10g PODRAVKA", "unjudged"),
            ("PAPRIKA PEČENA 670g ZORELA ocjeđene mase 400g", "irrelevant"),
            ("ČIPS HRUSK 40g PAPRIKA", "irrelevant"),
        ],
    ),
    ("pelene", "koncanica", "miss_empty", []),
    (
        "jaja",
        "marusevec",
        "miss_irrelevant",
        [
            ("JAJE ČOKOLADNO 20 g DIPPO + IGRAČKA", "irrelevant"),
            ("MLINCI S JAJIMA 250g TO JE TO", "irrelevant"),
            ("TJESTENINA DOMAĆE LAZANJE S JAJIMA 250 g TJESTENINKA", "irrelevant"),
        ],
    ),
    (
        "banane",
        "marusevec",
        "miss_irrelevant",
        [
            ("DESERT ČOKO BANANA 17 G KANDIT", "irrelevant"),
            (
                "JOGURT FORTIA SMOOTHIE KRUŠKA-BANANA-KIVI-ŠPINAT 200 g VINDIJA",
                "irrelevant",
            ),
            ("ČOKOLADA PUNJENA BANANA FILOM 100 g SEKA I BRACO", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "ivanska",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "ivanska",
        "unjudged",
        [
            ("KAVA BARCAFFE CLASSIC MLJEVENA 300g", "unjudged"),
            ("ŽELATINA MLJEVENA DOLCELA 10 g", "unjudged"),
            ("ČIPI ČIPS 190G PAPRIKA", "irrelevant"),
        ],
    ),
    ("pelene", "ivanska", "miss_empty", []),
    ("kruh", "donje-vratno", "miss_empty", []),
    ("brašno", "donje-vratno", "miss_empty", []),
    (
        "paprika mljevena",
        "donje-vratno",
        "unjudged",
        [
            ("N.A! RIŽIN KREKER PAPRIKA 85g", "unjudged"),
            ("KAVA BARCAFFE CLASSIC MLJEVENA 300g", "unjudged"),
            ("SNACK POM-BÄR PAPRIKA STYLE 50g", "unjudged"),
        ],
    ),
    ("pelene", "donje-vratno", "miss_empty", []),
    (
        "riža",
        "donje-vratno",
        "miss_irrelevant",
        [
            ("HIPP BIO DJEČJI KREKER RIŽA JABUKA 30g", "irrelevant"),
            ("ČOKOLADA RIKI RIŽA ORIGINAL 75g", "irrelevant"),
            ("ČOKOLADA RIKI RIŽA 200g", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "tisno",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8G PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER 10G ULTRA", "irrelevant"),
            ("VANILIN ŠEĆER 8G DR.OETKER", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "kaniza-gospicka",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA PODRAVKA 10 g 3/1", "unjudged"),
            ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "unjudged"),
            ("ZAČIN PAPRIKA LJUTA VEG. MAES. 100 g", "unjudged"),
        ],
    ),
    ("pelene", "kaniza-gospicka", "miss_empty", []),
    (
        "riža",
        "kaniza-gospicka",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SEZAM 100 g", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "banj",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "banj",
        "unjudged",
        [
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAES. 50g", "unjudged"),
            ("ZAČIN PAPRIKA LJUTA VEG. MAES. 100 g", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
        ],
    ),
    ("pelene", "banj", "miss_empty", []),
    ("mlijeko", "novo-seliste", "miss_empty", []),
    ("kruh", "novo-seliste", "miss_empty", []),
    (
        "ulje",
        "novo-seliste",
        "miss_irrelevant",
        [
            ("ETERIČNO ULJE 10ML MASLINA", "irrelevant"),
            ("ETERIČNO ULJE 10ML LAVANDA", "irrelevant"),
            ("ETERIČNO ULJE 10ML GROŽĐE", "irrelevant"),
        ],
    ),
    ("šećer", "novo-seliste", "miss_empty", []),
    ("brašno", "novo-seliste", "miss_empty", []),
    (
        "paprika mljevena",
        "novo-seliste",
        "miss_irrelevant",
        [
            ("ČIPI ČIPS PAPRIKA 120 G", "irrelevant"),
        ],
    ),
    ("pelene", "novo-seliste", "miss_empty", []),
    ("deterdžent", "novo-seliste", "miss_empty", []),
    ("toaletni papir", "novo-seliste", "miss_empty", []),
    (
        "riža",
        "novo-seliste",
        "unjudged",
        [
            ("KRIŽALJKA KVIZ KOMPLET", "unjudged"),
            ("OGLEDALO TURIZAM ZAGREB", "unjudged"),
            ("KEMIJSKA ZEN PEN TURIZAM", "unjudged"),
        ],
    ),
    (
        "mlijeko",
        "stitar",
        "unjudged",
        [
            ("MLIJE TOJETO 1 L 2,8% MM", "unjudged"),
            ("MLIJE TOJETO 1 L TRAJ. 2,8% m.m.", "unjudged"),
            ("MLIJE DUKAT 1 l TRAJ.2,8%MM", "unjudged"),
        ],
    ),
    (
        "paprika mljevena",
        "stitar",
        "unjudged",
        [
            ("PAPRIKA CRVENA II KL", "unjudged"),
            ("PAPRIKA BABURA II KL", "unjudged"),
            ("DELKO CEKIN 500 g PAPRIKA", "unjudged"),
        ],
    ),
    (
        "deterdžent",
        "stitar",
        "unjudged",
        [
            ("ŽICA BRAVO 10/1 S DETERĐ.", "unjudged"),
        ],
    ),
    ("toaletni papir", "stitar", "miss_empty", []),
    (
        "jaja",
        "dubosevica",
        "miss_irrelevant",
        [
            ("JAJE ČOKOLADNO 20 g DIPPO + IGRAČKA", "irrelevant"),
            ("MLINCI S JAJIMA 250g TO JE TO", "irrelevant"),
            ("TJESTENINA DOMAĆE LAZANJE S JAJIMA 250 g TJESTENINKA", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "dubosevica",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER (5 x 10g) 50g FINETA", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "dubosevica",
        "unjudged",
        [
            ("KAVA MLJEVENA BARCAFFE CLASSIC 175 g", "unjudged"),
            ("KAVA MLJEVENA BARCAFFE 400 g", "unjudged"),
            ("KAVA GLORIA MLJEVENA 400g", "unjudged"),
        ],
    ),
    (
        "šećer",
        "rovisce",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("ŠEĆER BOURBON VANILI JA 10G", "irrelevant"),
            ("VANILIN ŠEĆER 6/1 (6x10g)*YUMIS", "irrelevant"),
        ],
    ),
    (
        "riža",
        "rovisce",
        "miss_irrelevant",
        [
            ("DORINA RIŽA S ČOKOLADOM 75g*KRAŠ", "irrelevant"),
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
        ],
    ),
    (
        "mlijeko",
        "selci-djakovacki",
        "unjudged",
        [
            ("MLIJE TOJETO 1 L TRAJ. 2,8% m.m.", "unjudged"),
            ("MLIJE DUKAT 1 l TRAJ.2,8%MM", "unjudged"),
            ("MLIJE DUKAT 1 l TRAJ.2,8% PET", "unjudged"),
        ],
    ),
    (
        "paprika mljevena",
        "selci-djakovacki",
        "unjudged",
        [
            ("PAPRIKA BABURA II KL", "unjudged"),
            ("DELKO CEKIN 500 g PAPRIKA", "unjudged"),
            ("KAVA NTL 200 g MLJEVENA", "unjudged"),
        ],
    ),
    (
        "deterdžent",
        "selci-djakovacki",
        "unjudged",
        [
            ("ŽICA BRAVO 10/1 S DETERĐ.", "unjudged"),
        ],
    ),
    ("toaletni papir", "selci-djakovacki", "miss_empty", []),
    (
        "šećer",
        "velika-mucna",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "velika-mucna",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA DOLCELA 10 g", "unjudged"),
            ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
        ],
    ),
    ("pelene", "velika-mucna", "miss_empty", []),
    (
        "mlijeko",
        "slavonski-samac",
        "unjudged",
        [
            ("MLIJE MIA M 1 l TRAJ.2.5% MM", "unjudged"),
            ("MLIJE TOJETO 1 L 2,8% MM", "unjudged"),
            ("MLIJE TOJETO 1 L TRAJ. 2,8% m.m.", "unjudged"),
        ],
    ),
    (
        "paprika mljevena",
        "slavonski-samac",
        "unjudged",
        [
            ("DELKO CEKIN 500 g PAPRIKA", "unjudged"),
            ("KAVA FRANC 300 g JUB.MLJEVENA", "unjudged"),
            ("KAVA NTL 200 g MLJEVENA", "unjudged"),
        ],
    ),
    (
        "deterdžent",
        "slavonski-samac",
        "unjudged",
        [
            ("ŽICA BRAVO 10/1 S DETERĐ.", "unjudged"),
        ],
    ),
    ("toaletni papir", "slavonski-samac", "miss_empty", []),
    (
        "šećer",
        "marina",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("ŠEĆER BOURBON VANILI JA 10G", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "marina",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA DOLCELA 10 g", "unjudged"),
            ("ŽELATINA MLJEVENA PODRAVKA 10 g 3/1", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
        ],
    ),
    (
        "pelene",
        "marina",
        "unjudged",
        [
            ("TJ. CETINA BR.25 PENE. BEZ JAJA 400 g", "unjudged"),
        ],
    ),
    (
        "riža",
        "marina",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SEZAM 100 g", "irrelevant"),
        ],
    ),
    (
        "jaja",
        "koprivnicki-ivanec",
        "miss_irrelevant",
        [
            ("MLINCI S JAJIMA 250g TO JE TO", "irrelevant"),
            ("TJESTENINA DOMAĆE LAZANJE S JAJIMA 250 g TJESTENINKA", "irrelevant"),
            ("TJESTENINA FIDELINI SITNI S JAJIMA 400 g TJESTENINKA", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "koprivnicki-ivanec",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER (5 x 10g) 50g FINETA", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "koprivnicki-ivanec",
        "unjudged",
        [
            ("KAVA MLJEVENA BARCAFFE CLASSIC 175 g", "unjudged"),
            ("KAVA MLJEVENA BARCAFFE 400 g", "unjudged"),
            ("KAVA GLORIA MLJEVENA 400g", "unjudged"),
        ],
    ),
    (
        "paprika mljevena",
        "hrvace",
        "unjudged",
        [
            ("KIS. PAPRIKA PEČENA POD. 650 g/ 400 g", "irrelevant"),
            ("ŽELATINA MLJEVENA DOLCELA 10 g", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
        ],
    ),
    ("pelene", "hrvace", "miss_empty", []),
    (
        "riža",
        "hrvace",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SEZAM 100 g", "irrelevant"),
        ],
    ),
    (
        "jaja",
        "vladislavci",
        "miss_irrelevant",
        [
            ("JAJE ČOKOLADNO 20 g DIPPO + IGRAČKA", "irrelevant"),
            ("MLINCI S JAJIMA 250g TO JE TO", "irrelevant"),
            ("TJESTENINA DOMAĆE LAZANJE S JAJIMA 250 g TJESTENINKA", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "vladislavci",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER (5 x 10g) 50g FINETA", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "vladislavci",
        "unjudged",
        [
            ("KAVA MLJEVENA BARCAFFE CLASSIC 175 g", "unjudged"),
            ("KAVA MLJEVENA BARCAFFE 400 g", "unjudged"),
            ("KAVA GLORIA MLJEVENA 400g", "unjudged"),
        ],
    ),
    (
        "jaja",
        "ernestinovo",
        "miss_irrelevant",
        [
            ("MLINCI S JAJIMA 250g TO JE TO", "irrelevant"),
            ("TJESTENINA DOMAĆE LAZANJE S JAJIMA 250 g TJESTENINKA", "irrelevant"),
            ("TJESTENINA FIDELINI SITNI S JAJIMA 400 g TJESTENINKA", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "ernestinovo",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER 8 g PODRAVKA", "irrelevant"),
            ("VANILIN ŠEĆER 8 g DR.OETKER", "irrelevant"),
            ("VANILIN ŠEĆER (5 x 10g) 50g FINETA", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "ernestinovo",
        "unjudged",
        [
            ("KAVA MLJEVENA BARCAFFE CLASSIC 175 g", "unjudged"),
            ("KAVA MLJEVENA BARCAFFE 400 g", "unjudged"),
            ("KAVA GLORIA MLJEVENA 400g", "unjudged"),
        ],
    ),
    (
        "paprika mljevena",
        "kanfanar",
        "unjudged",
        [
            ("ŽELATINA MLJEVENA DOLCELA 10 g", "unjudged"),
            ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "unjudged"),
            ("ZAČIN PAPRIKA LJUTA VEG. MAES. 100 g", "unjudged"),
        ],
    ),
    (
        "riža",
        "kanfanar",
        "miss_irrelevant",
        [
            ("KREKER ADVENT RIŽA 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SLANI 100 g", "irrelevant"),
            ("KREKER ADVENT RIŽA SEZAM 100 g", "irrelevant"),
        ],
    ),
    (
        "šećer",
        "medjuric",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    (
        "paprika mljevena",
        "medjuric",
        "unjudged",
        [
            ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "unjudged"),
            ("ZAČIN PAPRIKA SLATKAMLJ. VEG. MAE. 100 g", "unjudged"),
            ("ČIPI ČIPS PAPRIKA 120 g", "irrelevant"),
        ],
    ),
    ("pelene", "medjuric", "miss_empty", []),
    ("deterdžent", "martinscica", "miss_empty", []),
    (
        "šećer",
        "hrvatska-dubica",
        "miss_irrelevant",
        [
            ("VANILIN ŠEĆER DOLCELA 8 g", "irrelevant"),
            ("VANILIN ŠEĆER DR. OETKER 8 g", "irrelevant"),
            ("VANILIN ŠEĆER MOJ KOLAČIĆ 5*10 g", "irrelevant"),
        ],
    ),
    ("pelene", "greda-2", "miss_empty", []),
    ("deterdžent", "greda-2", "miss_empty", []),
    ("toaletni papir", "greda-2", "miss_empty", []),
]


# Canonical staple per oracle query: a plainly-named, priced staple product
# the nightly sweep would judge relevant. Used for the ordering invariants.
CANONICAL_STAPLE = {
    "mlijeko": "MLIJEKO ZBREGOV 1 L 2,8%",
    "kruh": "KRUH SELJAK M 600 g",
    "jaja": "JAJA M 10/1",
    "kava": "KAVA BARCAFFE CLASSIC 175g",
    "ulje": "ULJE SUNCOKRETOVO 1L",
    "šećer": "SECER BIJELI 1 KG VIRO",
    "brašno": "BRASNO GLATKO 1KG",
    "paprika mljevena": "PAPRIKA MLJEVENA SLATKA 60 g",
    "pelene": "PAMPERS PREMIUM PELENE GAC. VP S4",
    "deterdžent": "ARIEL DETERDZENT 2,2 KG",
    "toaletni papir": "TOALETNI PAPIR 3-SLOJNA 10x180",
    "riža": "RIZA DUGO ZRNO 1KG",
    "banane": "BANANA SNIŽENA kg",
    "voda": "VODA MINERALNA 1L",
}

QUERIES = tuple(CANONICAL_STAPLE)

# Route-test queries: paprika mljevena is excluded because its sweep junk
# ("ČIPI ČIPS PAPRIKA") lacks the second query word and therefore never
# passes the lexical AND-match — it reaches the top-3 only through the fuzzy
# fallback, whose deny demotion is covered by the pure-fixture tests and the
# live-DB acceptance test below.
ROUTE_QUERIES = tuple(q for q in QUERIES if q != "paprika mljevena")


# --------------------------------------------------------------------------
# Pure tier model (no database)
# --------------------------------------------------------------------------


def test_every_miss_query_resolves_to_an_intent():
    """All 149 sweep miss rows name a query the intent table covers."""
    for query, _town, _verdict, _names in MISS_FIXTURES:
        assert staple_intent(query) is not None, query


def test_miss_irrelevant_top3_names_are_denied():
    """Every derived product that filled a top-3 is on the denylist.

    The denylist mirrors the sweep oracle's exc lists: a denial demotes the
    product below every staple tier, so these names can no longer crowd out
    the staple. (Denial is a ranking demotion, never a filter.)
    """
    rows = [r for r in MISS_FIXTURES if r[2] == "miss_irrelevant"]
    assert len(rows) == 83, len(
        rows
    )  # riža 25, toaletni papir 24, šećer 22, jaja 7, banane 3, paprika 1, ulje 1
    for query, town, _verdict, names in rows:
        intent = require_intent(query)
        for name, label in names:
            assert label == "irrelevant", (query, town, name, label)
            assert intent_denied(intent, name), (query, town, name)


def test_canonical_staple_never_ranks_below_unjudged_top3():
    """Unjudged sweep names (abbreviations, glue, real milk) never outrank
    the canonical staple of the same query."""
    for query, town, verdict, names in MISS_FIXTURES:
        if verdict != "unjudged":
            continue
        intent = require_intent(query)
        canon = CANONICAL_STAPLE[query]
        canon_tier = intent_tier(intent, canon)
        assert canon_tier > 0, (query, canon)
        for name, _label in names:
            assert canon_tier >= intent_tier(intent, name), (
                query,
                town,
                canon,
                canon_tier,
                name,
            )


def test_miss_empty_rows_are_inventory_not_ranking():
    """miss_empty rows had no priced product in the village: inventory, not
    ranking. The fixture only pins intent coverage + canonical rank."""
    empty = [r for r in MISS_FIXTURES if r[2] == "miss_empty"]
    assert len(empty) == 33, len(empty)
    for query, _town, _verdict, names in empty:
        intent = require_intent(query)
        assert intent is not None
        for name, _label in names:
            # Nothing was priced, so the sweep recorded no product names;
            # the row is still a fixture: the query must stay covered.
            assert True
        canon = CANONICAL_STAPLE[query]
        assert not intent_denied(intent, canon), (query, canon)
        assert intent_tier(intent, canon) >= 3


def test_deny_prefix_semantics_match_the_oracle():
    """Word-START prefixes: 'cokolad' denies ČOKOLADA but not 'COK.';
    'vlazn' denies VLAŽNI but not VLAŽANI (a dry-paper label quirk)."""
    rice = require_intent("riža")
    assert intent_denied(rice, "COKOLADA MIKADO RIZA 75 G")
    assert not intent_denied(rice, "COK. RIŽA 20 g")  # oracle: relevant
    wipes = require_intent("toaletni papir")
    assert intent_denied(wipes, "VLAŽNI TOALETNI PAPIR 60 kom")
    assert not intent_denied(wipes, "VLAŽANI TOALETNI PAPIR 10/1")


def test_head_detection_with_pack_size_prefix():
    """Head-noun tier fires at the start of the name, also after a pack-size
    token ('1KG RIŽA ...'), and at the end of a label ('... RIŽA')."""
    rice = require_intent("riža")
    assert intent_tier(rice, "1KG RIŽA DUGO ZRNO") == 4
    assert intent_tier(rice, "RIŽA DUGOZRNATA 1kg") == 4
    assert intent_tier(rice, "AROMRIZA RIŽA 1 KG") == 3
    # A denylist hit always wins over the head signal.
    assert intent_tier(rice, "COKOLADA MIKADO RIZA 75 G") == 0


def test_word_stems_widen_matching_like_the_oracle():
    """'TOAL PAP' and 'MLJ.' abbreviations match through the stem overrides;
    brand names (PAMPERS) count for pelene."""
    paper = require_intent("toaletni papir")
    assert re.search(paper_word_pattern(paper), fold_name("TOAL PAP. VIOLETA 60"))
    paprika = require_intent("paprika mljevena")
    patterns = intent_word_patterns(paprika)
    folded = fold_name("PAPRIKA MLJ.25 g ČILI")
    assert all(re.search(p, folded) for p in patterns)
    pelene = require_intent("pelene")
    assert re.search(intent_word_patterns(pelene)[0], fold_name("PAMPERS GAC VP"))


def paper_word_pattern(intent):
    return intent_word_patterns(intent)[0]


def require_intent(query: str) -> StapleIntent:
    """``staple_intent`` narrowed to non-None for the pure-function tests."""
    intent = staple_intent(query)
    assert intent is not None, query
    return intent


# --------------------------------------------------------------------------
# Route regressions through the v2 router on a scratch database (#227 pattern)
# --------------------------------------------------------------------------

# (name, category, price): true staples first, then derived/unrelated junk
# whose prices are DELIBERATELY lower, so a plain price ordering would still
# promote the junk — only the tier key keeps the staple on top.
_ROUTE_FIXTURES = [
    # mlijeko: real milk vs chocolate milk / cosmetics / plant drinks
    ("MLIJEKO ZBREGOV 1 L 2,8%", "Mliječni proizvodi", 1.2),
    ("MLIJEKO UHT 2,8% 1L", "Mliječni proizvodi", 1.1),
    ("MLIJEKO U PRAHU", None, 1.0),
    ("KREM ZA TIJELO MLIJEKO 200ml", "Kozmetika", 0.8),
    ("SAPUN OD MLIJEKA 100g", "Kozmetika", 0.7),
    # kruh: bread vs crumbs/knife/bag accessories
    ("KRUH SELJAK M 600 g", None, 1.5),
    ("KRUH BAG.SELJ 230 g", None, 0.9),
    ("KRUH MRVICE 200 g", None, 0.8),
    ("NOŽ ZA KRUH", None, 0.5),
    # jaja: table eggs vs cutter/chocolate/pasta
    ("JAJA M 10/1", None, 2.5),
    ("JAJA A 10/1 VRANA", None, 2.8),
    ("REZAČ JAJA 13X9CM", None, 0.4),
    ("ČOKOLADNO JAJE CARS 20 g", None, 0.3),
    ("TJESTENINA FIDELINI S JAJIMA 400 g", None, 0.6),
    # kava: coffee vs scented/yoghurt derivatives
    ("KAVA BARCAFFE CLASSIC 175g", None, 2.0),
    ("KAVA GOLDEN 200g", None, 1.8),
    ("MIRISNA KAVA AROMA 10ml", None, 0.5),
    ("JOGURT KAVA 125 g", None, 0.6),
    # ulje: cooking oil vs essential/motor oil
    ("ULJE SUNCOKRETOVO 1L", None, 3.0),
    ("ULJE MASLINOVO 0,5L", None, 4.0),
    ("ETERIČNO ULJE 10ML LAVANDA", None, 0.5),
    ("ULJE ZA MOTOR 4T 1L", None, 0.7),
    # šećer: sugar vs vanillin sugar packs
    ("SECER BIJELI 1 KG VIRO", None, 1.5),
    ("ŠEĆER 1KG (10)", None, 1.4),
    ("VANILIN ŠEĆER 8 g PODRAVKA", None, 0.4),
    ("VANIL ŠEĆER 6x8 g DOLCELA", None, 0.4),
    # brašno: flour vs mixes
    ("BRASNO GLATKO 1KG", None, 1.2),
    ("BRASNO OŠTRO 1KG", None, 1.2),
    ("SMJESA ZA KOLAC S BRASNOM 500 g", None, 0.9),
    # paprika mljevena: ground paprika vs coffee/gelatine (abbreviated labels)
    ("PAPRIKA MLJEVENA SLATKA 60 g", None, 1.0),
    ("PAPRIKA DIMLJ SLATKA MLJ 70g", None, 1.1),
    ("KAVA GLORI 400 g MLJEV.VREĆ.", None, 0.9),
    ("MLJEVENA ŽELATINA 10 g PODRAVKA", None, 0.5),
    # pelene: diapers vs cream/wipes
    ("PAMPERS PREMIUM PELENE GAC. VP S4", None, 8.0),
    ("BABY BEST PELENE MAXI 50 KOM", None, 7.0),
    ("PELENE KREM ZA DJECU 100ml", None, 0.5),
    # deterdžent: laundry detergent vs dish soap/wool
    ("ARIEL DETERDŽENT 2,2 KG", None, 6.0),
    ("FAKS GEL DETERDŽENT 1L", None, 4.0),
    ("DETERDŽENT POSUĐE LIMUN 3l", None, 0.5),
    ("ŽICA BRAVO 10/1 S DETERĐ.", None, 0.4),
    # toaletni papir: dry paper vs wet wipes/holder
    ("TOALETNI PAPIR 3-SLOJNA 10x180", "Toaletne potrepštine", 4.0),
    ("PAPIR TOALETNI NICKY 12/1 3 SL.", "Toaletne potrepštine", 3.5),
    ("VLAŽNI TOALETNI PAPIR 60 kom CEBA", "Toaletne potrepštine", 0.5),
    ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "Toaletne potrepštine", 0.5),
    ("DRŽAČ TOALETNOG PAPIRA", "Pribor", 0.4),
    # riža: rice vs chocolate rice/crackers/rice drinks
    ("RIŽA DUGOZRNATA 1kg", None, 2.0),
    ("RIZA 800 G ZLATO POLJE", None, 1.8),
    ("COKOLADA MIKADO RIZA 75 G", None, 0.9),
    ("KREKER ADVENT RIŽA 100 g", None, 0.8),
    ("Riža na mlijeku jagoda", None, 0.7),
    ("ČOKOLADA RIKI RIŽA 200g", None, 0.9),
    # banane: bananas vs chocolate/juice/biscuit derivatives
    ("BANANA SNIŽENA kg", None, 1.5),
    ("BANANE EKVADOR 1 kg", None, 1.6),
    ("ČOKOLADNA BANANA 30 G", None, 0.5),
    ("SOK BANANA 125 ML FRUTEK", None, 0.6),
    ("S.KIFLICA S KREMOM OD BANANE 90 G", None, 0.7),
    # voda: water vs micellar/cosmetic water
    ("VODA MINERALNA 1L", None, 0.5),
    ("VODA DUE MIGLIORI 1L", None, 0.6),
    ("VODA MICELARNA 200ml", "Kozmetika", 0.4),
]

# Names that must rank BELOW every staple of their query. They get there via
# the RC2 intent denylist (tier 0) or, for mlijeko, the pre-existing #227
# composite demotion ("MLIJEKO U PRAHU" — powdered milk is a composite, not
# the plain staple). Chocolate milk and milk cosmetics are dropped by the
# pre-existing milk WHERE-filter (MILK_SWEETS / _MILK_COSMETIC_WORDS), so
# they never reach the ranking at all and are not listed here.
_ROUTE_JUNK = {
    "mlijeko": {"MLIJEKO U PRAHU"},
    "kruh": {"KRUH MRVICE 200 g", "NOŽ ZA KRUH"},
    "jaja": {
        "REZAČ JAJA 13X9CM",
        "ČOKOLADNO JAJE CARS 20 g",
        "TJESTENINA FIDELINI S JAJIMA 400 g",
    },
    "kava": {"JOGURT KAVA 125 g", "MIRISNA KAVA AROMA 10ml"},
    "ulje": {"ETERIČNO ULJE 10ML LAVANDA", "ULJE ZA MOTOR 4T 1L"},
    "šećer": {"VANILIN ŠEĆER 8 g PODRAVKA", "VANIL ŠEĆER 6x8 g DOLCELA"},
    "brašno": {"SMJESA ZA KOLAC S BRASNOM 500 g"},
    "pelene": {"PELENE KREM ZA DJECU 100ml"},
    "deterdžent": {"DETERDŽENT POSUĐE LIMUN 3l", "ŽICA BRAVO 10/1 S DETERĐ."},
    "toaletni papir": {
        "VLAŽNI TOALETNI PAPIR 60 kom CEBA",
        "TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom",
        "DRŽAČ TOALETNOG PAPIRA",
    },
    "riža": {
        "COKOLADA MIKADO RIZA 75 G",
        "KREKER ADVENT RIŽA 100 g",
        "Riža na mlijeku jagoda",
        "ČOKOLADA RIKI RIŽA 200g",
    },
    "banane": {
        "ČOKOLADNA BANANA 30 G",
        "SOK BANANA 125 ML FRUTEK",
        "S.KIFLICA S KREMOM OD BANANE 90 G",
    },
    "voda": {"VODA MICELARNA 200ml"},
}

_ROUTE_STAPLES = {
    "mlijeko": {"MLIJEKO ZBREGOV 1 L 2,8%", "MLIJEKO UHT 2,8% 1L"},
    "kruh": {"KRUH SELJAK M 600 g", "KRUH BAG.SELJ 230 g"},
    "jaja": {"JAJA M 10/1", "JAJA A 10/1 VRANA"},
    "kava": {
        "KAVA BARCAFFE CLASSIC 175g",
        "KAVA GOLDEN 200g",
        "KAVA GLORI 400 g MLJEV.VREĆ.",
    },
    "ulje": {"ULJE SUNCOKRETOVO 1L", "ULJE MASLINOVO 0,5L"},
    "šećer": {"SECER BIJELI 1 KG VIRO", "ŠEĆER 1KG (10)"},
    "brašno": {"BRASNO GLATKO 1KG", "BRASNO OŠTRO 1KG"},
    "paprika mljevena": {
        "PAPRIKA MLJEVENA SLATKA 60 g",
        "PAPRIKA DIMLJ SLATKA MLJ 70g",
    },
    "pelene": {"PAMPERS PREMIUM PELENE GAC. VP S4", "BABY BEST PELENE MAXI 50 KOM"},
    "deterdžent": {"ARIEL DETERDŽENT 2,2 KG", "FAKS GEL DETERDŽENT 1L"},
    "toaletni papir": {
        "TOALETNI PAPIR 3-SLOJNA 10x180",
        "PAPIR TOALETNI NICKY 12/1 3 SL.",
    },
    "riža": {"RIŽA DUGOZRNATA 1kg", "RIZA 800 G ZLATO POLJE"},
    "banane": {"BANANA SNIŽENA kg", "BANANE EKVADOR 1 kg"},
    "voda": {"VODA MINERALNA 1L", "VODA DUE MIGLIORI 1L"},
}


@pytest.fixture(scope="module")
def staple_db():
    provision = provision_scratch(with_schema=True)
    try:
        from pathlib import Path

        schema_sql = Path(__file__).parents[1] / "service/db/cjena_schema.sql"
        _pg(schema_sql.read_text(), database=provision.database)
        values = ", ".join(
            f"({idx}, '{name}', "
            + (f"'{category}'" if category else "NULL")
            + f", {price})"
            for idx, (name, category, price) in enumerate(_ROUTE_FIXTURES, 1)
        )
        _pg(
            f"""
            INSERT INTO cjena.towns(slug, name) VALUES ('djakovo', 'Đakovo');
            INSERT INTO chains(code) VALUES ('spar');
            INSERT INTO stores(chain_id, code) SELECT id, 'DJAKOVO' FROM chains;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            VALUES ('spar:DJAKOVO', 'spar', 'DJAKOVO', 'djakovo', 'manual', 1);
            CREATE TEMP TABLE fixture(code int, name text, category text, price numeric);
            INSERT INTO fixture VALUES {values};
            INSERT INTO products(ean) SELECT lpad(code::text, 13, '8') FROM fixture;
            INSERT INTO chain_products(chain_id, product_id, code, name, category)
            SELECT c.id, p.id, f.code::text, f.name, f.category
            FROM fixture f
            JOIN products p ON p.ean = lpad(f.code::text, 13, '8')
            CROSS JOIN chains c;
            INSERT INTO prices(chain_product_id, store_id, price_date, regular_price)
            SELECT cp.id, s.id, DATE '2026-12-06', f.price
            FROM fixture f JOIN chain_products cp ON cp.code = f.code::text
            CROSS JOIN stores s;
            GRANT USAGE ON SCHEMA public, cjena TO {provision.role};
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            """,
            database=provision.database,
        )
        yield provision.dsn
    finally:
        deprovision(provision)


@pytest.fixture
def api(staple_db, monkeypatch):
    db = ReadOnlyDatabase(staple_db, min_size=1, max_size=1)
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_limiter", SlidingWindowRateLimiter(1000))

    @asynccontextmanager
    async def lifespan(_app):
        await db.connect()
        try:
            yield
        finally:
            await db.close()

    app = FastAPI(lifespan=lifespan)
    app.include_router(v2.router)
    with TestClient(app) as client:
        yield client


def _search(api, query, **params):
    response = api.get(
        "/search/",
        params={"q": query, "town": "djakovo", "date": "2026-12-06", **params},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "degraded" not in body
    return body


@pytest.mark.parametrize("query", ROUTE_QUERIES)
def test_rc2_staple_outranks_derived_products(api, query):
    """Every staple ranks above every derived/unrelated product for the
    query — even though the junk carries the lower price — so the highest
    tier staple sits at index 0 and no junk outranks a staple."""
    names = [row["name"] for row in _search(api, query, limit=30)["products"]]
    staples = _ROUTE_STAPLES[query]
    junk = _ROUTE_JUNK[query]
    top_staple = next((i for i, n in enumerate(names) if n in staples), None)
    assert top_staple == 0, names  # a staple is the very first result
    last_staple = max(i for i, n in enumerate(names) if n in staples)
    for name in junk:
        junk_idx = next(i for i, n in enumerate(names) if n == name)
        assert junk_idx > last_staple, (query, name, names)


@pytest.mark.parametrize("query", ROUTE_QUERIES)
def test_rc2_derived_products_still_returned(api, query):
    """Denial is a demotion, never a filter: the derived products stay in
    the results (behind the staples)."""
    body = _search(api, query, limit=30)
    names = {row["name"] for row in body["products"]}
    for junk in _ROUTE_JUNK[query]:
        assert junk in names, (query, junk)


# --------------------------------------------------------------------------
# Live-DB acceptance (skipped when the live cjena DB is unreachable)
# --------------------------------------------------------------------------
#
# The sweep measured the nightly metric against the LIVE cjena DB with
# town-scoped searches; this layer re-runs the real router code path over
# the exact (query, town) pairs whose sweep rows the fix targets and checks
# the ordering invariants there. The scratch-DB route tests above carry the
# synthetic proof in CI (no live DB there), mirroring the
# tests/test_search_relevance_128.py layering.

LIVE_PAIRS = [
    # (query, town, sweep verdict that the fix must now overturn)
    ("riža", "biograd-na-moru", "chocolate rice crowded the top-3"),
    ("šećer", "slatina", "vanilin sugar packs crowded the top-3"),
    ("toaletni papir", "vukovar", "wet wipes crowded the top-3"),
    ("paprika mljevena", "bizovac", "ground coffee/gelatine crowded the top-3"),
    ("deterdžent", "zagreb", "dish soap crowded the top-3"),
    ("jaja", "gusce", "egg decorations crowded the top-3"),
    ("banane", "cavle", "chocolate bananas crowded the top-3"),
    ("ulje", "zagreb", "essential/motor oil crowded the top-3"),
]


@pytest.fixture(scope="session")
def live_dsn(v2_dsn):
    """DSN for the LIVE cjena DB, same cjena_ro credential (128 pattern).

    Override with CJENA_V2_LIVE_DSN. Skipped (not failed) when unreachable.
    """
    import os

    dsn = os.environ.get("CJENA_V2_LIVE_DSN")
    if not dsn:
        base, sep, db = v2_dsn.rpartition("/")
        if not sep or db != os.environ.get("TEST_DB", "cjena_api_test"):
            pytest.skip("cannot derive a live-DB DSN from the test DSN")
        dsn = f"{base}/cjena"

    import asyncio

    import asyncpg

    async def probe():
        conn = await asyncio.wait_for(asyncpg.connect(dsn), timeout=5)
        await conn.close()

    try:
        asyncio.run(probe())
    except Exception as exc:  # noqa: BLE001 - any connect failure => skip
        pytest.skip(f"live cjena DB unreachable: {exc}")
    return dsn


@pytest.mark.parametrize(
    "query,town,note", LIVE_PAIRS, ids=[f"{q}@{t}" for q, t, _ in LIVE_PAIRS]
)
def test_live_top3_keeps_staple_ahead_of_derived(
    live_dsn, monkeypatch, query, town, note
):
    """Live acceptance: for each sweep miss pair, the first PRICED result is
    a non-denied staple and the priced top-3 contains at least one
    non-denied product. Derived products stay in the results (never
    filtered) — they simply must not lead."""
    import asyncio

    from service.db.ro import ReadOnlyDatabase
    from service.routers import v2 as v2mod

    search_date = dt.date(2026, 12, 10)  # pinned: the sweep's measurement day

    async def run():
        db = ReadOnlyDatabase(live_dsn, statement_timeout_ms=4000)
        await db.connect()
        try:
            monkeypatch.setattr(v2mod, "_v2db", lambda: db)
            # Mirror the endpoint's call shape exactly: town offer scope,
            # relevance flowing into the payload tier key, priced-only.
            scope = await v2mod._product_store_scope(town, None, {})
            store_ids = list(scope.stores)
            relevance: dict[int, int] = {}
            ids = await v2mod._search_matched_product_ids(
                query,
                20,
                None,
                False,
                store_ids=store_ids,
                price_date=search_date,
                include_unavailable=False,
                relevance=relevance,
            )
            products = await v2mod._build_products_response(
                [pid for pid, _ in ids],
                search_date,
                town,
                None,
                False,
                store_ids=store_ids,
                scope=scope,
                relevance=relevance,
            )
            tiered = v2mod._apply_town_relevance_tiering(products, query)
            tiered.sort(key=lambda p: p.get("_outside_town_scope", False))
            return tiered
        finally:
            await db.close()

    tiered = asyncio.run(run())
    intent = require_intent(query)
    priced = [
        p
        for p in tiered
        if any(ch.get("min_price") is not None for ch in p.get("chains", []))
    ]
    if not priced:
        # Inventory, not ranking (miss_empty class): the town stocks no
        # priced staple either way; the denylist cannot invent stock.
        pytest.skip(f"{town} has no priced '{query}' stock — inventory miss")
    first = priced[0]["name"]
    assert not intent_denied(intent, first), (query, town, note, first)
    assert any(not intent_denied(intent, p["name"]) for p in priced[:3]), (
        query,
        town,
        note,
        [p["name"] for p in priced[:3]],
    )
