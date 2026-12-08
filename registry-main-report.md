# Registry lane report — registry-main (cjena-crawler#632 + board follow-ups)

Date: 2026-12-08, lane `registry-main`, worktree
`/home/tomi/worktrees/cjena-crawler/registry-main`, branch `lane/registry-main`.

## Verdict

DONE — 21 adapters registered in CRAWLERS (the 6 merged before this lane
started, the 6 earlier NN 101/2026 adapters that had no registry entry, and
3 more — auto_hrvatska, babycenter, deichmann — that merged into main while
this lane was running), display names and categories present for all 59
chains, `tests/test_registry.py` added, and the `daily.py` EXPECTED entries
committed (orchestrator authorized the file 2026-12-08). Full suite green:
1367 passed, 7 skipped. No blockers.

## 1. Branch reconciliation

The lane branch was 4 commits behind `gh/main` when the lane started;
fast-forwarded. Mid-lane, 4 more commits landed on main (deichmann #94,
auto_hrvatska #93, babycenter #97, intersport 403-retry fix #95); the lane
commit was rebased onto the new main and the 3 new adapters registered too
(they have tests, so the task's "register other unregistered adapters"
clause applies). `tests/test_registry.py` caught deichmann on the first CI
run — evidence the completeness test works.

## 2. Chains registered (crawl.py imports + CRAWLERS entries)

All 21 chains whose `crawler/store/<chain>.py` adapter existed without a
CRAWLERS entry; each has tests under `tests/crawler/store/` (AST-verified in
`test_registry.py`, none unregistered).

| Chain code | Class | Category | Display name |
|---|---|---|---|
| bauhaus (#85) | BauhausCrawler | electronics_home | Bauhaus |
| bigbang | BigBangCrawler | electronics_home | Big Bang |
| centar_tehnike | CentarTehnikeCrawler | electronics_home | Centar tehnike |
| ekupi | EkupiCrawler | electronics_home | eKupi |
| emmezeta (#82) | EmmezetaCrawler | electronics_home | Emmezeta |
| gljz | GljzCrawler | pharmacy | Gradska ljekarna Zagreb |
| hgspot | HgspotCrawler | electronics_home | HGSpot |
| hocu_knjigu (#90) | HocuKnjiguCrawler | books | Hoću knjigu |
| instar | InstarCrawler | electronics_home | Instar |
| intersport (#89, cjena-hr#632) | IntersportCrawler | sport | Intersport |
| jysk | JyskCrawler | electronics_home | Jysk |
| links | LinksCrawler | electronics_home | Links |
| ljekarne_srce | LjekarneSrceCrawler | pharmacy | Ljekarna Srce |
| pevex | PevexCrawler | electronics_home | Pevex |
| prima_pharme | PrimaPharmeCrawler | pharmacy | Prima Pharme |
| skolska_knjiga (#87) | SkolskaKnjigaCrawler | books | Školska knjiga |
| sportvision | SportVisionCrawler | sport | Sport Vision |
| tokic (#80) | TokicCrawler | auto | Tokić |
| auto_hrvatska (#93, merged mid-lane) | AutoHrvatskaCrawler | auto | Auto Hrvatska |
| babycenter (#97, merged mid-lane) | BabyCenterCrawler | baby_toys | Baby Center |
| deichmann (#94, merged mid-lane) | DeichmannCrawler | fashion | Deichmann |

Display-name spellings taken from the adapters' own strings/docstrings
(Tokić, eKupi, Sport Vision, Gradska ljekarna Zagreb, etc.).

## 3. Categories and names

- `service/chain_categories.py`: all 21 codes already had planned category
  entries (set up front in #511/#491); no category values changed. Comments
  updated to reflect they are now in CRAWLERS; the 6 still-planned codes
  (ikea, lesnina_xxxl, decathlon, hervis, auto_hrvatska, narodne_novine,
  babycenter, deichmann, europa92) kept under a separate "still planned"
  heading.
- `service/chain_names.py`: 21 display names added, alphabetically; comment
  updated.
- `crawler/cli/daily.py` EXPECTED (**committed; orchestrator authorized it
  2026-12-08** — originally outside the lane's owned globs, the pre-commit
  hook refused it, so `crawler/cli/daily.py` and
  `tests/crawler/test_daily.py` were appended to this worktree's
  lane-owners file per the orchestrator's instruction). The daily runner
  hard-fails without an EXPECTED entry per CRAWLERS chain
  (`parser.error("No EXPECTED entry for ...")`) and
  `tests/crawler/test_daily.py::test_expected_covers_all_chains` asserts
  `set(EXPECTED) == set(get_chains())`. `REAL_EXPECTED` is a live reference
  to `daily.EXPECTED`, so the fix belongs in daily.py, not the test file;
  test_daily.py needed no edit. Counts are lower bounds from the adapter
  lanes' evidence runs (subset crawls are valid lower bounds). Repo pattern:
  Mueller, 0e176c2, added its EXPECTED entry with the chain. A follow-up
  issue (#643) tracks hand-updating the counts after the first full run.

## 4. New test: tests/test_registry.py

AST-based discovery (no imports, no network) asserts: no adapter file
unregistered; no ghost CRAWLERS keys; the 6 merged-tonight chains present;
every CRAWLERS chain has a category, a display name, and a valid category
value; every registry key equals its adapter's own CHAIN attribute.

## 5. Checks run (local)

- `uv sync --frozen` — OK.
- `uv run --frozen ruff check` — All checks passed.
- `uv run --frozen ruff format --check` (changed files) — clean after
  formatting test_registry.py once.
- `uv run --frozen ty check` (changed files) — All checks passed.
- `uv run --frozen pytest -q -o addopts= tests/test_registry.py` — 7 passed.
- `uv run --frozen pytest -q -o addopts= tests/test_registry.py tests/crawler/test_daily.py` — 38 passed.
- `uv run --frozen pytest -q -o addopts=` (full suite, daily.py committed) —
  **1367 passed, 7 skipped**, exit 0 (measured locally 2026-12-08, 570 s).
  Without the daily.py EXPECTED entries the suite is 1366 passed, 1 failed
  (`test_daily.py::test_expected_covers_all_chains`); with them, green.

## 6. Do-not-touch compliance

Ports :3210/:3211/:8123/:8125 untouched; no adapter file under
crawler/store/ edited; no gh writes outside bureksirovic-web/*; scratch DB
not needed (registry-only change); no background PIDs left.

## 7. daily.py EXPECTED (committed; counts to be refreshed after first full run)

The orchestrator authorized `crawler/cli/daily.py` on 2026-12-08 (it was
outside the lane's original owned globs), so the 21 EXPECTED entries are
committed here rather than left as a patch. `tests/crawler/test_daily.py`
needed no edit: its `REAL_EXPECTED` is a live reference to `daily.EXPECTED`,
so it picks up the fix automatically. The committed counts are lower bounds
from the adapter lanes' evidence runs (subset crawls are valid lower bounds;
`0`/undocumented product counts are ungated). Follow-up issue
bureksirovic-web/cjena-hr#643 tracks hand-updating them after the first full
crawl establishes a baseline (the #23 pattern). The original patch is kept at
`evidence/registry-main/daily-expected.patch` for reference.