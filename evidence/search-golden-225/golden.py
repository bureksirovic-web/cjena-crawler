#!/usr/bin/env python3
"""Golden staple queries against a live API. Usage: golden.py [base_url ...]  (default :8126 baseline and :8127 candidate)
Pass = top-1 matches `want` and none of top-3 matches `bad`. Prints a table and a score per API."""

import json
import re
import sys
import urllib.parse
import urllib.request

G = [  # (query, town, want top-1 regex, bad top-3 regex)
    (
        "mlijeko",
        "zadar",
        r"\b(trajno|svje[žz]e|uht|mlijeko \d)",
        r"nivea|body|losion|desert|des\.|paw|čok|cokol|kav|puding|kokos|zob|bademov|soj",
    ),
    ("mlijeka", "zadar", r"mlijek", r"pjenja|dozator|aparat|nivea|des\.|paw"),
    (
        "mlijeko",
        "osijek",
        r"\b(trajno|svje[žz]e|uht|mlijeko)",
        r"nivea|body|des\.|paw|čok|kav|kokos",
    ),
    (
        "kava",
        "split",
        r"kava|cafe|coffee",
        r"tort|liker|jogurt|bombon|čokol|keks|kolač|3u1|3 u 1",
    ),
    ("kava", "zagreb", r"kava|coffee", r"tort|liker|jogurt|bombon|keks|kolač"),
    ("kruh", "osijek", r"kruh", r"kutij|nož|košar|mrvic"),
    ("jaja", "zagreb", r"jaj", r"boj|ukras|čokol|kinder"),
    ("maslac", "zagreb", r"maslac", r"kikir|m&m|krema"),
    ("ulje", "zagreb", r"ulje", r"atf|motor|tuna|cbd|kozmet|za tijelo|masaž|sprej"),
    ("suncokretovo ulje", "zagreb", r"suncokret", r"majonez"),
    ("paracetamol", "zagreb", r"paracet|prct|lekadol|plicet", r"^$"),
    ("brašno", "zagreb", r"bra[šs]n", r"mrkv|radi[čc]"),
    ("šećer", "zagreb", r"[šs]e[ćc]er", r"bez [šs]e[ćc]era|guma|bombon"),
    ("riža", "zagreb", r"ri[žz]", r"krekeri|napitak|mlijeko"),
    ("jogurt", "split", r"jogurt", r"kav|deterd"),
    ("detergent", "zagreb", r"deterg|deterd|prašak|gel", r"jogurt|mlijek"),
    ("bilježnica", "osijek", r"bilje[žz]nic", r"juh|svinj|kobas"),
    ("zobeno mlijeko", "djakovo", r"zob", r"ledena|ice|kava"),
    ("gljive", "djakovo", r"gljiv|šampinjon", r"pizza|juha|gotov"),
    ("deterdžent za suđe", "zadar", r"su[đd]", r"mlijek"),
    # Issue #227: cat food, wet wipes and snack-flavour ketchup ranked junk.
    (
        "piletina",
        "split",
        r"pilet",
        r"mač|mac|hrana za|poslastica|pašteta|sheba|friskies|felix|dreamies|"
        r"pedig|whisk|kitek|dorty|loki|simba|purina|ljubim|za pse|cips|čips",
    ),
    (
        "toaletni papir",
        "split",
        r"toalet",
        r"vlaž|vlaz|maramic|mokr|drža|drza|sapun",
    ),
    ("kečap", "zagreb", r"kečap|kecap", r"cips|čips|chip|flip|clip|grickalic"),
]


def top(base, q, town):
    u = f"{base}/v2/search/?q={urllib.parse.quote(q)}&town={town}&limit=3"
    try:
        d = json.load(urllib.request.urlopen(u, timeout=40))
        return [
            (p.get("display_name") or p.get("name") or "")
            for p in d.get("products") or []
        ]
    except Exception as e:
        return [f"ERR {e}"]


bases = sys.argv[1:] or ["http://127.0.0.1:8126", "http://127.0.0.1:8127"]
score = {b: 0 for b in bases}
for q, t, want, bad in G:
    print(f"\n{q!r} @ {t}")
    for b in bases:
        r = top(b, q, t)
        low = [x.lower() for x in r]
        ok = (
            bool(low)
            and re.search(want, low[0])
            and not any(re.search(bad, x) for x in low if bad != "^$")
        )
        score[b] += bool(ok)
        print(
            f"  {'PASS' if ok else 'FAIL'} {b[-4:]}: " + " | ".join(x[:30] for x in r)
        )
print("\nSCORE " + "  ".join(f"{b[-4:]}={score[b]}/{len(G)}" for b in bases))
