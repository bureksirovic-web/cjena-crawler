#!/usr/bin/env python3
"""Capture the full price-list sources for issue #453 (lane small-pharmacies).

Polite capture, one script run:
- descriptive User-Agent;
- >= 1.0 s between requests to the same host (the ticket's floor);
- robots.txt fetched first per host and honored (Disallow -> skip fetch);
- every response recorded with status, content-type and byte count in
  capture-log.txt; the bodies are saved next to this script.

The census samples under ~/Research/jobs/.../verify/samples/ are truncated
(~400-600 byte range fetches); the guide requires complete source captures
before fixture assertions, which is what this script produces.
"""

import sys
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

UA = "cjena-crawler/small-pharmacies-453 (research capture; contact: tomi)"
DELAY = 1.5  # seconds between requests to one host (>= 1.0 required)
OUT = Path(__file__).resolve().parent

HOSTS = {
    "www.biofarm.hr": "https://www.biofarm.hr/sidrena-cijena-robe.xml",
    "www.ljekarna-dajkovic.hr": "https://www.ljekarna-dajkovic.hr/hr/cjenik",
    "ljekarne-plantak.hr": "https://ljekarne-plantak.hr/sidrena-cijena.xml",
    "ljekarne.hr": (
        "https://ljekarne.hr/arhiva-cjenika/"
        "73235937606_internet-trgovina_ljekarne-hr_1_ROBA_17_20261204_0652.csv"
        "?download=1"
    ),
    "kemig4u.hr": (
        "https://kemig4u.hr/wp-content/uploads/kemig-cjenici/"
        "aktualni-cjenik-2026-12-11.csv"
    ),
    "elbi-medikal.hr": "https://elbi-medikal.hr/sidrena-cijena-robe.xml",
    "ljekarnanatura.hr": "https://ljekarnanatura.hr/sidrena-cijena-robe.csv",
    "gradjevinska-apoteka.hr": "https://gradjevinska-apoteka.hr/sidrena-cijena.xml",
    "karlovackaljekarna.hr": (
        "https://karlovackaljekarna.hr/data/cjenici/"
        "webshop_Kralja%20Tomislava%2019-a%20Karlovac_WS_27_11.12.2026_02-45.csv"
    ),
}

# Output file names (host-based; the census sample naming convention).
NAMES = {
    "www.biofarm.hr": "biofarm.hr.xml",
    "www.ljekarna-dajkovic.hr": "ljekarna-dajkovic.hr.csv",
    "ljekarne-plantak.hr": "ljekarne-plantak.hr.xml",
    "ljekarne.hr": "ljekarne.hr.galesic.csv",
    "kemig4u.hr": "kemig4u.hr.csv",
    "elbi-medikal.hr": "elbi-medikal.hr.xml",
    "ljekarnanatura.hr": "ljekarnanatura.hr.csv",
    "gradjevinska-apoteka.hr": "gradjevinska-apoteka.hr.xml",
    "karlovackaljekarna.hr": "karlovackaljekarna.hr.csv",
}

log_lines: list[str] = []


def log(msg: str) -> None:
    print(msg)
    log_lines.append(msg)


def fetch(client: httpx.Client, url: str, last: dict) -> httpx.Response | None:
    """Fetch one URL with pacing; None when robots.txt disallows it."""
    host = urlparse(url).netloc
    now = time.monotonic()
    if host in last:
        wait = DELAY - (now - last[host])
        if wait > 0:
            time.sleep(wait)
    last[host] = time.monotonic()
    try:
        resp = client.get(url)
    except httpx.HTTPError as e:
        log(f"ERROR {url} -> {type(e).__name__}: {e}")
        return None
    ct = resp.headers.get("content-type", "?")
    log(f"{resp.status_code} {url} -> {len(resp.content)} bytes (content-type: {ct})")
    return resp


def main() -> int:
    last: dict[str, float] = {}
    with httpx.Client(
        headers={"User-Agent": UA}, timeout=30.0, follow_redirects=True
    ) as client:
        for host, url in HOSTS.items():
            log(f"=== {host}")
            # 1. robots.txt first (RFC 9309 posture).
            robots_url = f"https://{host}/robots.txt"
            robots_resp = fetch(client, robots_url, last)
            parser: RobotFileParser | None = None
            if robots_resp is not None and robots_resp.status_code == 200:
                parser = RobotFileParser()
                parser.parse(robots_resp.text.splitlines())
                allowed = parser.can_fetch("*", url)
                log(f"robots.txt parsed; can_fetch({url!r}) = {allowed}")
                if not allowed:
                    log(f"SKIP {url}: robots.txt disallows")
                    continue
            elif robots_resp is not None:
                log(
                    f"robots.txt status {robots_resp.status_code} "
                    f"(non-200: treated per RFC 9309 as no rules only "
                    f"for 404; other codes fail closed)"
                )
                if robots_resp.status_code != 404:
                    log(f"SKIP {url}: robots.txt not safely readable")
                    continue
            else:
                log(f"SKIP {url}: robots.txt unreachable (fail closed)")
                continue
            # 2. the price-list file itself.
            resp = fetch(client, url, last)
            if resp is None or resp.status_code != 200:
                log(f"FAIL {url}: no 200 body to capture")
                continue
            out = OUT / NAMES[host]
            out.write_bytes(resp.content)
            log(f"saved {out.name}")
    (OUT / "capture-log.txt").write_text("\n".join(log_lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
