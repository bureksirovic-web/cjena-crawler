#!/usr/bin/env python3
"""
Crawl one date with one crawler process per chain, all at the same time.

The data for a date stays in `<root>/data/<DATE>/` between runs. Each run
crawls only the chains whose data is missing or incomplete, and publishes
`<archive-dir>/<DATE>.zip` when the data changed. The crawlers do not change:
each chain runs as `python -m crawler.cli.crawl -c <chain>`.

Layout:

    <root>/data/<DATE>/<chain>/       published data, zipped as-is
    <root>/staging/<DATE>/<chain>/    output of the attempt in progress
    <root>/logs/<DATE>/<chain>.log    crawler output, appended per attempt

Peak memory per chain is reported on Linux and macOS only.
"""

import argparse
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from time import sleep, time
from typing import IO, NamedTuple
from zipfile import ZipFile

from crawler.crawl import get_chains
from crawler.store.output import copy_archive_info, create_archive

logger = logging.getLogger("crawler.daily")

# A chain is complete when each of its counts is at least this share of the
# expected count. At 90%, NTL was complete on 2026-12-04 with 309/343 stores,
# so the later runs did not fetch the 34 files published after 09:00.
THRESHOLD = 0.95

# A crawler process that runs longer than this (in seconds) is killed and its
# attempt discarded, so one stuck chain does not hold back the ZIP of the other
# chains. The slowest chain, Boso, took 66 min on 2026-11-24.
CHAIN_TIMEOUT = 3 * 3600

# (stores, products, prices) from a known-good run. Update by hand when a
# chain opens or closes stores. Every chain in CRAWLERS needs an entry.
EXPECTED: dict[str, tuple[int, int, int]] = {
    "studenac": (1049, 36_946, 3_955_692),
    "spar": (144, 43_680, 1_939_264),
    "konzum": (573, 50_210, 5_281_672),
    "plodine": (154, 77_819, 6_196_694),
    # Lidl published 63 store files on 2026-12-06 (down from 116); the run
    # fetched all of them, exit 0. Refreshed 2026-12-06. Verified 2026-12-08.
    "lidl": (63, 12_769, 1_087_674),
    "tommy": (87, 24_853, 1_678_723),
    "kaufland": (54, 36_885, 1_083_095),
    "eurospin": (45, 4_082, 246_873),
    "dm": (1, 21_829, 21_829),
    "ktc": (35, 46_914, 606_435),
    "metro": (10, 19_568, 128_874),
    "trgocentar": (95, 80_279, 420_820),
    "zabac": (2, 2_033, 4_066),
    "vrutak": (9, 17_087, 76_778),
    "ntl": (343, 18_428, 1_606_748),
    "ribola": (106, 29_931, 952_803),
    "roto": (9, 9_201, 82_949),
    # Ljekarna Splitsko-dalmatinske županije (bureksirovic-web/cjena-hr#967).
    # Lower bound from the adapter lane's full-day evidence run of
    # 2026-12-08 (42 stores, all outlets; every observed date publishes
    # exactly 42 goods files): 42,664 products, 352,567 prices. Hand-update
    # after the first full run (#23, #643 pattern).
    "sdz": (42, 42_664, 352_567),
    "trgovina-krk": (754, 54_123, 2_882_732),
    "brodokomerc": (1, 4_065, 4_065),
    "lorenco": (6, 31_322, 60_123),
    "boso": (283, 12_705, 976_489),
    "jadranka_trgovina": (19, 33_552, 165_771),
    "gavranovic": (179, 16_048, 1_779_616),
    "branka": (2, 16_757, 29_076),
    "djelo_vodice": (37, 20_373, 474_433),
    "bure": (3, 15_845, 28_406),
    "dukat": (6, 415, 4_797),
    "stanic": (31, 2_613, 50_714),
    "stridon": (41, 31_945, 148_412),
    "pivac": (186, 9_543, 1_774_998),
    "bipa": (153, 25_458, 3_895_074),
    "zoocity": (66, 8_202, 316_453),
    "petcentar": (28, 17_269, 483_532),
    "inovine": (193, 9_662, 1_296_701),
    "tisak": (557, 11_083, 2_102_857),
    "ina": (392, 2_353, 850_235),
    "petrol": (202, 4_201, 384_774),
    "mueller": (95, 135_841, 3_396_785),
    # NN 101/2026 retail-coverage chains, registered via #632 (registry
    # lane, 2026-12-08). Counts are lower bounds from the adapter lanes'
    # evidence runs: a subset crawl's counts are valid lower bounds for the
    # full crawl (store files are disjoint, catalogues only grow). 0 = not
    # documented, ungated until the first full run establishes a baseline
    # (update by hand, as above; see also #23).
    "bauhaus": (9, 300, 600),
    "bigbang": (1, 29_741, 29_741),
    "centar_tehnike": (1, 16_523, 16_523),
    "ekupi": (1, 67_450, 67_450),
    "emmezeta": (16, 217_582, 3_481_383),
    "gljz": (44, 16_026, 220_301),
    "hgspot": (13, 16_302, 211_219),
    "hocu_knjigu": (12, 299, 598),
    "instar": (1, 13_932, 13_932),
    "intersport": (44, 47_368, 112_808),
    "jysk": (74, 7_044, 20_008),
    "links": (18, 8_663, 155_934),
    # Ljekarne Sisačko-moslavačke županije (bureksirovic-web/cjena-hr#972).
    # Lower bound from the adapter lane's 2026-12-08 evidence run
    # (evidence/smz-972/current_*.csv: 7 stores publishing, 8731 rows,
    # 3573 distinct sifra); the census counts 11 pharmacies but the page
    # carried 7 feeds + 1 closed location that day. Hand-update after the
    # first full run (#23, #643 pattern).
    "ljekarne_smz": (7, 3_573, 8_731),
    "ljekarne_srce": (30, 25_124, 204_458),
    # Mandis Pharm Ljekarne (bureksirovic-web/cjena-hr#970). Counts from
    # the adapter lane's full 2026-12-08 crawl: 31 stores (30 branches +
    # the WEB entry), 25,041 products, 237,250 prices; see
    # evidence/mandis-970/full-crawl-20261208.txt.
    "mandis": (31, 25_041, 237_250),
    "pevex": (1, 300, 300),
    "prima_pharme": (1, 6_743, 6_743),
    "skolska_knjiga": (31, 300, 600),
    "sportvision": (57, 14_682, 19_836),
    "tokic": (58, 136_237, 7_089_272),
    "auto_hrvatska": (1, 312, 312),
    "babycenter": (2, 15_686, 20_014),
    "deichmann": (2, 571, 580),
    # Lesnina XXXL (bureksirovic-web/cjena-hr#542). Lower bound from the
    # adapter lane's 1-store evidence run; hand-update after the first full
    # run (#23, #643 pattern).
    "lesnina_xxxl": (1, 181_643, 181_643),
    # Europa 92 (bureksirovic-web/cjena-hr#539, PR #111; registered per
    # #663). Lower bound from the adapter lane's 2-store scratch-import
    # evidence run (evidence/adapter-europa92-539/scratch-import-output.txt:
    # n_stores 2, n_products 23262, n_prices 32433); hand-update after the
    # first full run (#23, #643 pattern).
    "europa92": (2, 23_262, 32_433),
    # ZU Ljekarne Vaše zdravlje (Oktal) (bureksirovic-web/cjena-hr#968).
    # Baseline from the adapter lane's parse of the stable national
    # aktualni.csv (evidence/vasezdravlje-968/aktualni.csv, fetched
    # 2026-12-09: 1 webshop store, 7251 products, no rows dropped);
    # hand-update after the first full run (#23, #643 pattern).
    "vasezdravlje": (1, 7_251, 7_251),
    # Ljekarne Joukhadar (bureksirovic-web/cjena-hr#966). Full evidence
    # run 2026-12-09 (evidence/joukhadar-966/crawl-summary.txt: all 49
    # branch latest.csv files, 360887 products); hand-update after the
    # first full daily run (#23, #643 pattern).
    "joukhadar": (49, 360_887, 360_887),
    # Farmacia / Atlantic (bureksirovic-web/cjena-hr#965). Counts from the
    # adapter lane's full 117-store evidence run on 2026-12-09
    # (evidence/farmacia-965/notes.md): 117 stores (66 pharmacies, 50
    # specialty, 1 webshop), 76,908 distinct products, 1,271,634 price rows.
    # Hand-update after the first production run (#23, #643 pattern).
    "farmacia": (117, 76_908, 1_271_634),
    # Ljekarna Čakovec (bureksirovic-web/cjena-hr#973). Full-chain evidence
    # run 2026-12-09 (evidence/cakovec-973/scratch_counts_output.txt): all
    # 11 pharmacies fetched, exit 0; n_stores 11, n_products 18548, n_prices
    # 88374. Hand-update after a full run changes the counts (#23, #643).
    "cakovec": (11, 18_548, 88_374),
    # Istarske ljekarne (bureksirovic-web/cjena-hr#971). Full-chain counts
    # measured on the live site 2026-12-09 (evidence/istarske-971/): all 13
    # branch CSVs downloaded (131,362 price rows, 0 missing naziv/sifra/
    # price, no zero prices); products counts distinct sifra (27,033) since
    # ChainWriter dedupes by product_id. Hand-update after the first full
    # run (#23, #643 pattern).
    "istarske": (13, 27_033, 131_362),
    # Ljekarne Dvoržak (bureksirovic-web/necesrazbojnice-crawler#443).
    # Lower bound from the offline 2 KB sample (evidence/dvorzak/: 1 store
    # file, 1 product, 1 price); the census counts 5 pharmacies as
    # reconciliation candidates and reports them unmatched until the
    # chain's own files are read. This rig has no DNS for
    # ljekarne-dvorzak.hr, so full-chain priced coverage is unmeasured.
    # Hand-update after the first full run (#23, #643 pattern).
    "dvorzak": (1, 1, 1),
    # Ljekarne LEPEŠ (bureksirovic-web/necesrazbojnice-crawler#448). The
    # census (2026-12-11) records 3 pharmacy rows at 2 addresses — a
    # duplicate HQ row plus 2 dispensing units — so 2 stores are the
    # verified dispensing locations. Product/price counts are lower bounds
    # from the census sample (evidence/lepes/sample.csv, a truncated range
    # fetch — 300 bytes stored of the 2 KB requested, cut mid-row);
    # hand-update after the first full run establishes a
    # baseline (#23, #643 pattern).
    "lepes": (2, 2, 2),
    # Ljekarne Talan (bureksirovic-web/necesrazbojnice-crawler#449). The
    # rig cannot resolve the host (no DNS), so no full-chain counts could
    # be measured; 0 = not documented, ungated until the first full run
    # establishes a baseline (#23 pattern). The census (2026-12-11) records
    # 3 pharmacy records at 2 distinct addresses, which is the expected
    # upper bound of stores after address deduplication.
    "talan": (0, 0, 0),
    # Ljekarne Skupnjak (bureksirovic-web/necesrazbojnice-crawler#445).
    # Stores: census-verified — the /cjenici page lists 3 daily goods
    # files (Varaždin, Supila, Šemovec); the census's 4 pharmacy rows
    # are 3 distinct addresses (Zagrebačka 13 appears twice). Products
    # and prices are a minimal floor, not measured counts: this rig
    # could not resolve ljekarne-skupnjak.hr (no DNS) and the staging
    # load is deferred, so the only measured products are the 3 rows of
    # the 2 KB sample of one file. Hand-update after the first full run
    # (#23, #643 pattern).
    "skupnjak": (3, 3, 3),
    # Ljekarne Zagrebačke županije (bureksirovic-web/necesrazbojnice-
    # crawler#430). Full-chain counts measured on the live site 2026-12-12
    # (evidence/ljzz-430/scratch_counts_output.txt): all 22 branch CSVs
    # for the newest published date downloaded and parsed (110,002 price
    # rows, 0 failed downloads); products counts distinct product_id
    # (23,505) since ChainWriter dedupes by product_id. Hand-update after
    # the first full run (#23, #643 pattern).
    "ljzz": (22, 23_505, 110_002),
    # Ljekarne Prima Pharme (bureksirovic-web/necesrazbojnice-crawler#429).
    # Full-chain counts measured on the live site 2026-12-12 for the 2026-12-11
    # lists (evidence/primapharme-429/scratch_counts_output.txt): all 83 branch
    # files fetched, exit 0; n_stores 83, n_products 185772 (unique product_id),
    # n_prices 548088 (prices.csv rows after ChainWriter dedupe; 333 identical
    # and 75 differing duplicate (store_id, product_id) rows dropped). The
    # census count of 87 is not a download target: the census lists 87 locations
    # but the live index links only 83 branches with a goods list for the date
    # (the remaining 4 have no linked file; 19 Usluge service lists are excluded
    # by FILE_PATTERN). Hand-update after the first full run (#23, #643 pattern).
    "primapharme": (83, 185_772, 548_088),
    # Ljekarna Varaždinske županije (bureksirovic-web/necesrazbojnice-
    # crawler#431). Full-chain counts measured on the live site
    # 2026-12-12 (evidence/vzz-431/scratch_counts_output.txt): all 20
    # branch ROBA files for the newest published date (2026-12-11)
    # downloaded and parsed (63,256 price rows, 0 failed downloads);
    # products counts distinct product_id (14,485) since ChainWriter
    # dedupes by product_id. Hand-update after the first full run (#23,
    # #643 pattern).
    "vzz": (20, 14_485, 63_256),
    # Ljekarna Zadar (bureksirovic-web/necesrazbojnice-crawler#433).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/zadar-433/scratch_counts_output.txt): all 9 branch CSVs
    # linked by the /cjenik page downloaded and parsed (26,345 rows, every
    # row carries a price, 0 dropped); per-file row counts match the page's
    # published "Stavaka" counts exactly. products counts distinct
    # sifra_robe (7,350) since ChainWriter dedupes by product_id. The
    # census lists 10 pharmacy rows but the page publishes 9 branches (the
    # two "Brodska ljekarna" mobile lists share the Centar address); all 9
    # are crawled. Hand-update after the first full run (#23, #643 pattern).
    "zadar": (9, 7_350, 26_345),
    # Ljekarne Jagatić (bureksirovic-web/necesrazbojnice-crawler#434).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/jagatic-434/scratch_counts_output.txt): all 10 branch CSVs
    # linked by the /cjenik page downloaded and parsed (74,180 rows, every
    # row carries a price, 0 dropped; each branch publishes the same
    # 7,418-row catalog). products counts distinct sifra (7,417) since
    # ChainWriter dedupes by product_id (one duplicate sifra, C039337).
    # The census lists 10 pharmacy rows but one is a duplicate
    # sjedište/jedinica pair (A.Mihanovića 1 ×2 → 9 distinct addresses),
    # and the page publishes 10 physical branches (Bedenica has no census
    # row); all 10 are crawled. Hand-update after the first full run (#23,
    # #643 pattern).
    "jagatic": (10, 7_417, 74_180),
    # Ljekarna Rijeka (bureksirovic-web/necesrazbojnice-crawler#440).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/rijeka-440/scratch_counts_output.txt): all 6 branch XML
    # files for the newest published date (2026-11-17) downloaded and
    # parsed (111,810 price rows, 0 failed downloads); products counts
    # distinct product_id (36,846) since ChainWriter dedupes by
    # product_id. The census lists 7 Ljekarna Rijeka rows but the site
    # publishes 6 branches (the headquarters, Cambierieva bb, publishes
    # no feed); all 6 are crawled. Hand-update after the first full run
    # (#23, #643 pattern).
    "ljekarna_rijeka": (6, 36_846, 111_810),
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/ljsb-432/scratch_counts_output.txt): the one shared XML
    # catalogue (308-artikli.xml) downloaded once and parsed (5,724 price
    # rows, every row carries a valid positive price, 0 dropped); products
    # counts distinct product_id (5,724) and the writer distributes the
    # same catalogue across the outlets (57,240 price rows). The census
    # lists 11 pharmacy rows for the chain but only 10 distinct
    # (address, city) pairs — the two Vukovarska 10, Sl. Brod records are
    # the same physical location — so 10 outlets are crawled. Hand-update
    # after the first full run (#23, #643 pattern).
    "ljekarna_sb": (10, 5_724, 57_240),
    # Ljekarna Fett (bureksirovic-web/necesrazbojnice-crawler#450). Counts
    # (evidence/fett-450/price-list-current.csv): 2,633 data rows, one
    # 0.00 "GRATIS" row not for sale (2,632 kept); products counts distinct
    # Šifra (2,632, no duplicates) since ChainWriter dedupes by product_id;
    # prices is 2 stores × 2,632 (the DECISION: one chain-wide list serves
    # both physical stores, fetched once per run). Staging load deferred to
    # the first production run; hand-update after it (#23, #643 pattern).
    "fett": (2, 2_632, 5_264),
    # Ljekarne Vuković (bureksirovic-web/necesrazbojnice-crawler#444).
    # Full-chain counts measured on the live site 2026-12-12
    # priced branch files (makarska.csv 5,363 rows, tucepi.csv 2,631 rows)
    # downloaded and parsed (7,994 price rows, every row carries a valid
    # positive price, 0 dropped); products counts distinct product_id
    # (5,711) since ChainWriter dedupes by product_id. The census lists 4
    # pharmacy rows for the chain but exactly two branches have verified
    # price lists; exactly those two are crawled. Hand-update after the
    # first full run (#23, #643 pattern).
    "vukovic": (2, 5_711, 7_994),
    # Ljekarna Šibenik (bureksirovic-web/necesrazbojnice-crawler#435).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/shibenik-435/scratch_counts_output.txt): all 8 branch
    # goods files linked by the /cjenici/ index page downloaded and
    # parsed (85,907 price rows kept; each branch publishes its own
    # catalog, from 5,639 rows at Varoš to 15,701 at Baldekin). products
    # counts distinct sifra (23,909) since ChainWriter dedupes by
    # product_id. The census lists 9 pharmacy rows but one is a duplicate
    # (the unnamed S. Radića 56A row repeats the Baldekin address), and
    # the site publishes exactly 8 physical branches; all 8 are crawled.
    # Hand-update after the first full run (#23, #643 pattern).
    "shibenik": (8, 23_909, 85_907),
    # Ljekarna Marušić (bureksirovic-web/necesrazbojnice-crawler#447).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/marusic-447/scratch_counts_output.txt): both verified
    # priced branch files (store 01 Ravnice 10,604 rows, store 02
    # Ljubljanica 5,736 rows) downloaded and parsed (16,338 price rows;
    # 2 rows dropped for an empty SifraArtikla, the publisher's own gap —
    # yesterday's capture shows the same row without an internal code).
    # products counts distinct product_id (14,397) since ChainWriter
    # dedupes by product_id. The census lists 4 pharmacy rows for the
    # chain but exactly two branches publish price lists (one OIB,
    # 55844543736); exactly those two are crawled. Hand-update after the
    # first full run (#23, #643 pattern).
    "marusic": (2, 14_397, 16_338),
    # Ljekarna Krapinsko-zagorske županije
    # (bureksirovic-web/necesrazbojnice-crawler#441). Full-chain counts
    # measured on the live site 2026-12-12
    # (evidence/krapina-441/scratch_counts_output.txt): all 6 branch ROBA
    # files for the newest published date (2026-12-11) downloaded and
    # parsed (42,190 price rows; the single rejected row is a genuine
    # 0.00 "not for sale" row, IGLE MEDFINE PLUS 32G 4MM A100); products
    # counts distinct product_id (14,859) since ChainWriter dedupes by
    # product_id. The census (2026-12-11) lists 6 pharmacy rows in Desinić,
    # Hum na Sutli, Krapina, Sveti Križ Začretje and Zabok; the live index
    # publishes 6 locations (the sixth, Krapinske Toplice, is not among the
    # census towns) and all 6 are crawled. Hand-update after the first full
    # run (#23, #643 pattern).
    "krapina": (6, 14_859, 42_190),
    # Ljekarna Križevci / Ljekarne ŠAMUGA (bureksirovic-web/necesrazbojnice-
    # crawler#439). Full-chain counts measured on the live site 2026-12-12
    # (evidence/krizevci-439/scratch_counts_output.txt): all 3 store files
    # the /objava-cjenika/ index publishes for the newest published date
    # (2026-12-09) downloaded and parsed (14,376 price rows; one 0.00
    # not-for-sale row in store 002 dropped by keep_row, 0 failed
    # downloads); products counts distinct product_id (8,269) since
    # ChainWriter dedupes by product_id. The census lists 7 pharmacy rows
    # but the site publishes 3 store files under one OIB (50560357007);
    # all 3 are crawled. Hand-update after the first full run (#23, #643
    # pattern).
    "krizevci": (3, 8_269, 14_376),
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/salus-436/scratch_counts_output.txt): all 9 goods files
    # the /cjenici-poslovnica/ index publishes for the newest published
    # date (2026-12-11; the 2026-12-12 files are generated at 08:00 and
    # were not up yet at measurement time) downloaded and parsed (131,286
    # price rows, 0 dropped by keep_row, 0 failed downloads); products
    # counts distinct product_id (38,459) since ChainWriter dedupes by
    # product_id. The census lists 9 pharmacy rows; the site publishes 9
    # goods files (8 pharmacies + the central warehouse, branch 999).
    # Hand-update after the first full run (#23, #643 pattern).
    "salus": (9, 38_459, 131_286),
    # Ljekarna Dubrovnik (bureksirovic-web/necesrazbojnice-crawler#438).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/dubrovnik-438/scratch_counts_output.txt): all 7 store files
    # the /cjenici/ index publishes for the newest published date
    # (2026-12-12) downloaded and parsed (39,003 price rows after
    # (store_id, product_id) dedupe; 4 zero/missing-price rows in stores
    # 007/009/011 dropped by keep_row, 0 failed downloads); products
    # counts distinct product_id (11,903) since ChainWriter dedupes by
    # product_id. The census lists 7 pharmacy rows but the census↔store
    # identity map is not 1:1 verifiable; the site publishes 7 store files
    # (tokens 002/004/007/009/010/011/012) and exactly those are crawled.
    # Hand-update after the first full run (#23, #643 pattern).
    "dubrovnik": (7, 11_903, 39_003),
    # Ljekarne Sv. Kuzma i Damjan (Aromatica)
    # (bureksirovic-web/necesrazbojnice-crawler#451). The live index
    # (probed 2026-12-12) publishes exactly one price list per day —
    # the webshop file (physical-branch coverage is primary per the
    # parent decision of 2026-12-12, but no physical-branch files are
    # published; the store is marked webshop coverage, not a fabricated
    # physical branch). Counts measured on the live file of 2026-12-12:
    # 299 rows, every row carries a valid positive price (0 dropped by
    # keep_row); 11 rows publish no sku and are rejected as product_id is
    # required, leaving 288 products (all skus distinct). Hand-update
    # after the first full run (#23, #643 pattern); the entry is a
    # documented lower bound.
    "aromatica": (1, 288, 288),
    # Ljekarne Diabpharm (bureksirovic-web/necesrazbojnice-crawler#452).
    # Measured on the live site 2026-12-12
    # (evidence/diabpharm/live-measurement.txt): the one shared CSV
    # (https://ljekarne-diabpharm.hr/?sidrena_cijena_file=csv) downloaded
    # once and parsed with 15 products, all EUR and priced; 2 verified
    # retail stores (dugi-dol, knin) each carry the shared list, so 30
    # price rows. The census's third Zagreb row (Hodlova 2) is the
    # company's registered office (sjedište), not a retail unit, and
    # fails closed (#93); geocoding evidence in
    # evidence/diabpharm/geocoding.md. Hand-update after the first
    # full run (#23, #643 pattern).
    "diabpharm": (2, 15, 30),
    # Ljekarne PharmAD (bureksirovic-web/necesrazbojnice-crawler#442).
    # Full-chain counts measured on the live site 2026-12-12
    # (evidence/pharmad-442/scratch_counts_output.txt): the single webshop
    # price list /cjenik/aktualni.xml (publisher object WEB-01, broj
    # pohrane 73, published 2026-12-12) downloaded and parsed; 699 raw
    # rows minus 15 rows with an empty sku (the publisher's own gap, the
    # Marušić empty-SifraArtikla pattern) = 684 products, applied to the
    # 4 census-confirmed outlet stores (the DECISION ruling: Brdovec,
    # Šenkovec, Klanjec, Zabok; the OSM-only Donji Laduč record excluded)
    # = 2,736 price rows, 0 blocked. products counts distinct product_id
    # (684) since ChainWriter dedupes by product_id. Hand-update after
    # the first full run (#23, #643 pattern).
    "pharmad": (4, 684, 2_736),
    # Ljekarna Kremić (bureksirovic-web/necesrazbojnice-crawler#446).
    # Full-chain counts measured on the live site 2026-12-12 via
    # crawl_chain to a scratch directory
    # (evidence/impl-446-kremic/scratch_counts_output.txt): the shared
    # chain-wide price list discovered from the publisher page
    # (LJEKARNA-KREMIC_ZADAR_3_001_20261117T091918.CSV, published
    # 2026-11-17) downloaded and parsed; 8,197 rows, every row a
    # priced "proizvod", 0 dropped. The DECISION ruling covers 3 retail
    # outlets (Nin, Posedarje, Privlaka; the Zadar V.Novaka 6 sjedište
    # gets no store row) and all three receive the one shared list, so
    # 24,591 price rows, 0 blocked. products counts distinct product_id
    # (8,197) since ChainWriter dedupes by product_id. Documented lower
    # bound: 1 store, 1 product, 1 price (never derived by multiplying
    # sample rows by the outlet count — measured live instead).
    # Hand-update after the first full run (#23, #643 pattern).
    "kremic": (3, 8_197, 24_591),
}

# Crawler processes run from here, so `-m crawler.cli.crawl` resolves.
PROJECT_DIR = Path(__file__).resolve().parents[2]

LOG_FORMAT = "%(asctime)s:%(name)s:%(levelname)s:%(message)s"


class Counts(NamedTuple):
    stores: int
    products: int
    prices: int

    def rank(self) -> tuple[int, int, int]:
        """Order in which two attempts are compared: prices first."""
        return (self.prices, self.stores, self.products)

    def __str__(self) -> str:
        return f"{self.stores} stores, {self.products} products, {self.prices} prices"


@dataclass
class Attempt:
    exit_code: int
    seconds: float
    max_rss_kb: int | None
    counts: Counts | None
    replaced: bool


@dataclass(frozen=True)
class Paths:
    root: Path
    day: date
    archive_dir: Path

    @property
    def data(self) -> Path:
        return self.root / "data" / f"{self.day:%Y-%m-%d}"

    @property
    def staging_root(self) -> Path:
        """Output root passed to the crawler, which appends `<DATE>/<chain>`."""
        return self.root / "staging"

    @property
    def staging(self) -> Path:
        return self.staging_root / f"{self.day:%Y-%m-%d}"

    @property
    def logs(self) -> Path:
        return self.root / "logs" / f"{self.day:%Y-%m-%d}"

    @property
    def archive(self) -> Path:
        return self.archive_dir / f"{self.day:%Y-%m-%d}.zip"


def count_lines(path: Path) -> int:
    with open(path, "rb") as f:
        return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(1 << 20), b""))


def count_rows(chain_dir: Path) -> Counts | None:
    """
    Row counts of a chain's CSV files, or None if any of them is missing.

    The chain writer in `crawler/store/output.py` normalizes whitespace, so
    each row is one line.
    """
    paths = [chain_dir / f"{name}.csv" for name in Counts._fields]
    if not all(path.is_file() for path in paths):
        return None
    return Counts(*(max(count_lines(path) - 1, 0) for path in paths))


def is_complete(chain: str, counts: Counts | None) -> bool:
    if counts is None:
        return False
    return all(
        actual >= THRESHOLD * expected
        for actual, expected in zip(counts, EXPECTED[chain])
    )


def should_replace(new: Counts | None, current: Counts | None, force: bool) -> bool:
    """Decide if a new attempt replaces the chain's current data."""
    if new is None or new.stores == 0:
        return False
    if force or current is None:
        return True
    return new.rank() > current.rank()


def seed_from_archive(paths: Paths) -> None:
    """
    Start the data directory from the published ZIP.

    Without this, a run limited to some chains would publish a ZIP with only
    those chains over the full one. The ZIP is extracted in staging and then
    renamed, so an interruption cannot leave a partial data directory. The
    directory gets the ZIP's mtime, so the same data is not published again.
    """
    logger.info(f"Starting {paths.data} from {paths.archive}")
    tmp = paths.staging / ".seed"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with ZipFile(paths.archive) as zf:
        zf.extractall(tmp)
    paths.data.parent.mkdir(parents=True, exist_ok=True)
    tmp.rename(paths.data)
    mtime = paths.archive.stat().st_mtime_ns
    os.utime(paths.data, ns=(mtime, mtime))


def recover_swaps(paths: Paths) -> None:
    """Finish the swaps (see `swap`) that an earlier run did not complete."""
    if not paths.staging.is_dir():
        return
    for old in paths.staging.glob("*.old"):
        live = paths.data / old.name.removesuffix(".old")
        if live.exists():
            shutil.rmtree(old)
        else:
            logger.warning(f"Restoring {live} from an interrupted swap")
            old.rename(live)


def prepare(paths: Paths) -> None:
    if not paths.data.exists():
        if paths.archive.is_file():
            seed_from_archive(paths)
        else:
            paths.data.mkdir(parents=True)
    recover_swaps(paths)


def swap(paths: Paths, chain: str) -> None:
    """Replace the chain's data with the new attempt from staging."""
    live = paths.data / chain
    new = paths.staging / chain
    old = paths.staging / f"{chain}.old"
    if old.exists():
        shutil.rmtree(old)
    if live.exists():
        live.rename(old)
    new.rename(live)
    shutil.rmtree(old, ignore_errors=True)


def needs_publish(paths: Paths) -> bool:
    """
    True if the ZIP is missing or older than the data directory.

    A rename into or out of the data directory updates its mtime, so this
    also catches a replace from an earlier run that stopped before the ZIP.
    """
    if not any(entry.is_dir() for entry in paths.data.iterdir()):
        return False
    if not paths.archive.exists():
        return True
    return paths.data.stat().st_mtime_ns > paths.archive.stat().st_mtime_ns


def publish(paths: Paths) -> None:
    """
    Build the ZIP next to the target and rename it into place.

    The temp name is unique, so two overlapping runs do not write to the same
    file. The API lists only `*.zip` files, so it does not show the temp file.
    """
    logger.info(f"Publishing {paths.archive}")
    paths.archive_dir.mkdir(parents=True, exist_ok=True)
    suffix = secrets.token_hex(4)
    tmp = paths.archive.with_name(f"{paths.archive.name}.tmp.{suffix}")
    copy_archive_info(paths.data)
    try:
        create_archive(paths.data, tmp)
        os.replace(tmp, paths.archive)
    finally:
        tmp.unlink(missing_ok=True)


def crawler_command(chain: str, day: date, staging_root: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "crawler.cli.crawl",
        "-v",
        "info",
        "-z",
        "false",
        "-d",
        f"{day:%Y-%m-%d}",
        "-c",
        chain,
        str(staging_root),
    ]


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def reap(proc: subprocess.Popen) -> tuple[int, int | None] | None:
    """
    Exit code and peak RSS in KB of a process that has exited, or None if it
    is still running. Windows does not report the peak RSS.
    """
    if sys.platform == "win32":
        exit_code = proc.poll()
        return None if exit_code is None else (exit_code, None)
    pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
    if pid == 0:
        return None
    # Already reaped by wait4; tell Popen so it does not wait again.
    proc.returncode = os.waitstatus_to_exitcode(status)
    # ru_maxrss is in bytes on macOS, in KB on Linux.
    max_rss_kb = rusage.ru_maxrss // (1024 if sys.platform == "darwin" else 1)
    return proc.returncode, max_rss_kb


def kill(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        proc.kill()
    else:
        # Not Popen.kill(): it polls, and would reap the process before wait4
        # sees it.
        os.kill(proc.pid, signal.SIGKILL)


def crawl_chains(
    paths: Paths, chains: list[str], force: set[str]
) -> dict[str, Attempt]:
    """
    Start one crawler process per chain and decide each chain when it exits.
    """
    paths.logs.mkdir(parents=True, exist_ok=True)
    paths.staging.mkdir(parents=True, exist_ok=True)

    running: dict[str, tuple[subprocess.Popen, float, IO[str]]] = {}
    for chain in chains:
        shutil.rmtree(paths.staging / chain, ignore_errors=True)
        log = open(paths.logs / f"{chain}.log", "a")
        log.write(f"=== {now()} start {chain}, date {paths.day:%Y-%m-%d}\n")
        log.flush()
        proc = subprocess.Popen(
            crawler_command(chain, paths.day, paths.staging_root),
            cwd=PROJECT_DIR,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        running[chain] = (proc, time(), log)

    attempts: dict[str, Attempt] = {}
    killed: set[str] = set()
    while running:
        for chain, (proc, started, log) in list(running.items()):
            result = reap(proc)
            if result is None:
                if chain not in killed and time() - started > CHAIN_TIMEOUT:
                    logger.warning(
                        f"{chain}: running for {CHAIN_TIMEOUT} s, killing it"
                    )
                    log.write(f"=== {now()} timeout after {CHAIN_TIMEOUT} s, kill\n")
                    log.flush()
                    kill(proc)
                    killed.add(chain)
                continue

            del running[chain]
            exit_code, max_rss_kb = result

            # A non-zero exit means a crash or a kill, so the output can be
            # partial.
            new = count_rows(paths.staging / chain) if exit_code == 0 else None
            current = count_rows(paths.data / chain)
            replaced = should_replace(new, current, chain in force)
            if replaced:
                swap(paths, chain)
            else:
                shutil.rmtree(paths.staging / chain, ignore_errors=True)

            outcome = "replaced" if replaced else "discarded"
            log.write(f"=== {now()} exit {exit_code}: {new or 'no data'}, {outcome}\n")
            log.close()
            logger.info(f"{chain}: exit {exit_code}, {new or 'no data'}, {outcome}")

            attempts[chain] = Attempt(
                exit_code=exit_code,
                seconds=time() - started,
                max_rss_kb=max_rss_kb,
                counts=new,
                replaced=replaced,
            )

        if running:
            sleep(1)

    return attempts


def run(paths: Paths, chains: list[str], force: list[str]) -> dict[str, Attempt]:
    """Crawl the incomplete and the forced chains, then publish if needed."""
    prepare(paths)

    selected = [
        chain
        for chain in chains
        if chain in force or not is_complete(chain, count_rows(paths.data / chain))
    ]
    selected += [chain for chain in force if chain not in selected]

    attempts: dict[str, Attempt] = {}
    if selected:
        logger.info(
            f"Crawling {len(selected)} chain(s) for {paths.day:%Y-%m-%d}: "
            f"{', '.join(selected)}"
        )
        attempts = crawl_chains(paths, selected, set(force))
    else:
        logger.info(f"All chains are complete for {paths.day:%Y-%m-%d}")

    if needs_publish(paths):
        publish(paths)

    return attempts


def chain_status(paths: Paths, chains: list[str]) -> dict[str, dict]:
    status = {}
    for chain in chains:
        counts = count_rows(paths.data / chain)
        status[chain] = {
            "complete": is_complete(chain, counts),
            "actual": counts._asdict() if counts else None,
            "expected": Counts(*EXPECTED[chain])._asdict(),
        }
    return status


def format_cell(actual: int | None, expected: int) -> str:
    if actual is None:
        return f"-/{expected}"
    if expected == 0:
        return f"{actual}/{expected}"
    return f"{actual}/{expected} {actual / expected:4.0%}"


def format_attempt(attempt: Attempt | None) -> str:
    if attempt is None:
        return ""
    outcome = "replaced" if attempt.replaced else "discarded"
    if attempt.exit_code != 0:
        outcome += f" (exit {attempt.exit_code})"
    parts = [outcome, f"{attempt.seconds:.0f} s"]
    if attempt.max_rss_kb is not None:
        parts.append(f"{attempt.max_rss_kb / 1024**2:.1f} GB")
    return ", ".join(parts)


def format_table(
    day: date, status: dict[str, dict], attempts: dict[str, Attempt]
) -> str:
    widths = {"stores": 16, "products": 18, "prices": 22}
    header = f"{'chain':<18}" + "".join(f"{f:>{w}}" for f, w in widths.items())
    lines = [
        f"Status for {day:%Y-%m-%d} (complete: each count >= {THRESHOLD:.0%})",
        f"{header}  {'complete':<9}attempt",
    ]
    for chain, s in status.items():
        actual = s["actual"]
        cells = "".join(
            f"{format_cell(actual[f] if actual else None, s['expected'][f]):>{w}}"
            for f, w in widths.items()
        )
        complete = "yes" if s["complete"] else "no"
        attempt = format_attempt(attempts.get(chain))
        lines.append(f"{chain:<18}{cells}  {complete:<9}{attempt}".rstrip())

    n_complete = sum(1 for s in status.values() if s["complete"])
    n_replaced = sum(1 for a in attempts.values() if a.replaced)
    lines.append(
        f"{n_complete}/{len(status)} complete; "
        f"crawled {len(attempts)}, replaced {n_replaced}"
    )
    return "\n".join(lines)


def cleanup(root: Path, keep_days: int, today: date) -> None:
    """Delete data, staging and logs for dates older than `keep_days`."""
    cutoff = today - timedelta(days=keep_days)
    for sub in ("data", "staging", "logs"):
        base = root / sub
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            try:
                day = date.fromisoformat(entry.name)
            except ValueError:
                continue
            if day < cutoff and entry.is_dir():
                logger.info(f"Deleting {entry}")
                shutil.rmtree(entry)


def parse_chains(parser: argparse.ArgumentParser, value: str | None) -> list[str]:
    if not value:
        return []
    chains = [chain.strip() for chain in value.split(",") if chain.strip()]
    unknown = [chain for chain in chains if chain not in get_chains()]
    if unknown:
        parser.error(f"Unknown chain(s): {', '.join(unknown)}")
    return chains


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    run_parser = commands.add_parser(
        "run", help="crawl missing or incomplete chains, publish the ZIP"
    )
    run_parser.add_argument("root", type=Path, help="state directory")
    run_parser.add_argument(
        "-d", "--date", type=date.fromisoformat, help="YYYY-MM-DD (default: today)"
    )
    run_parser.add_argument(
        "-c", "--chain", help="comma-separated chains to consider (default: all)"
    )
    run_parser.add_argument(
        "--force",
        help="comma-separated chains to crawl even if complete; the result "
        "replaces the current data if it has at least one store",
    )
    run_parser.add_argument(
        "--archive-dir", type=Path, help="where to publish the ZIP (default: root)"
    )

    status_parser = commands.add_parser(
        "status", help="print the status of a date without crawling"
    )
    status_parser.add_argument("root", type=Path, help="state directory")
    status_parser.add_argument(
        "-d", "--date", type=date.fromisoformat, help="YYYY-MM-DD (default: today)"
    )
    status_parser.add_argument("--json", action="store_true", help="print JSON")

    cleanup_parser = commands.add_parser(
        "cleanup", help="delete data, staging and logs of old dates (not ZIPs)"
    )
    cleanup_parser.add_argument("root", type=Path, help="state directory")
    cleanup_parser.add_argument(
        "--keep-days", type=int, default=7, help="days to keep (default: 7)"
    )

    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, stream=sys.stderr)

    root = args.root.resolve()
    today = date.today()

    if args.command == "cleanup":
        if args.keep_days < 0:
            parser.error("--keep-days must be 0 or more")
        cleanup(root, args.keep_days, today)
        return 0

    missing = [chain for chain in get_chains() if chain not in EXPECTED]
    if missing:
        parser.error(f"No EXPECTED entry for: {', '.join(missing)}")

    day = args.date or today
    all_chains = get_chains()

    if args.command == "status":
        paths = Paths(root, day, root)
        status = chain_status(paths, all_chains)
        if args.json:
            data = {"date": f"{day:%Y-%m-%d}", "threshold": THRESHOLD}
            print(json.dumps(data | {"chains": status}, indent=2))
        else:
            print(format_table(day, status, {}))
        return 0

    archive_dir = (args.archive_dir or root).resolve()
    paths = Paths(root, day, archive_dir)
    chains = parse_chains(parser, args.chain) or all_chains
    force = parse_chains(parser, args.force)

    attempts = run(paths, chains, force)
    print(format_table(day, chain_status(paths, all_chains), attempts), flush=True)
    if not paths.archive.exists():
        # Fail, so that the import of an empty directory does not run.
        logger.error(f"No chain has data for {day:%Y-%m-%d}, no ZIP published")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
