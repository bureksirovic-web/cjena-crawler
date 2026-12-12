"""Mutation matrix runner for issue #438 (Ljekarna Dubrovnik adapter).

Each mutant is an exact string replacement applied to the adapter (or a
registration file for M16); the targeted test(s) must FAIL with the mutant
in place, then the original bytes are restored and the baseline must be
GREEN. A surviving mutant means the test doesn't pin the guard.
"""

import os
import subprocess
import sys
from pathlib import Path

ADAPTER = Path("crawler/store/dubrovnik.py")
CRAWL = Path("crawler/crawl.py")
DAILY = Path("crawler/cli/daily.py")

ADAPTER_ORIG = ADAPTER.read_text(encoding="utf-8")
CRAWL_ORIG = CRAWL.read_text(encoding="utf-8")
DAILY_ORIG = DAILY.read_text(encoding="utf-8")

# (id, description, file, old, new, target tests)
MUTANTS = [
    (
        "M1",
        "keep_row price guard disabled (zero/missing price accepted)",
        ADAPTER,
        """        price = self.parse_price(price_value, required=False)
        if price is None:""",
        """        price = self.parse_price(price_value, required=False)
        if False and price is None:""",
        "tests/test_dubrovnik.py::test_keep_row_guard_directly_pins_the_price_gate",
    ),
    (
        "M1b",
        "keep_row zero-price branch disabled",
        ADAPTER,
        "        if price <= 0:",
        "        if False and price <= 0:",
        "tests/test_dubrovnik.py::test_keep_row_guard_directly_pins_the_price_gate",
    ),
    (
        "M2",
        "unit_price mapped to another column (bazna_cijena)",
        ADAPTER,
        '"unit_price": ("cijena_za_jedinicu_mjere", False),',
        '"unit_price": ("bazna_cijena", False),',
        "tests/test_dubrovnik.py::test_unit_price_column_is_read_not_fallen_back",
    ),
    (
        "M3",
        "host rejection disabled",
        ADAPTER,
        """        host = (parts.hostname or "").lower()
        if host != self.ALLOWED_HOST:""",
        """        host = (parts.hostname or "").lower()
        if False and host != self.ALLOWED_HOST:""",
        "tests/test_dubrovnik.py::test_get_index_page_rejects_foreign_hosts_and_traversal",
    ),
    (
        "M4",
        "date filter disabled (post-date files accepted)",
        ADAPTER,
        """            if published > date:
                # Future-dated files are not published yet for this date.
                continue""",
        """            if published > date and False:
                # Future-dated files are not published yet for this date.
                continue""",
        "tests/test_dubrovnik.py::test_get_index_page_skips_files_published_after_the_date",
    ),
    (
        "M5",
        "robots 5xx/429 fail-open",
        ADAPTER,
        "            if status in (403, 429) or status >= 500:",
        "            if False and (status in (403, 429) or status >= 500):",
        "tests/test_dubrovnik.py::test_robots_5xx_fails_closed",
    ),
    (
        "M6",
        "robots 403 dropped from the fail-closed status set",
        ADAPTER,
        "            if status in (403, 429) or status >= 500:",
        "            if status in (429,) or status >= 500:",
        "tests/test_dubrovnik.py::test_robots_403_blocks_the_chain",
    ),
    (
        "M6b",
        "robots 403 (CrawlerBlocked from base) fail-open",
        ADAPTER,
        """        except CrawlerBlocked:
            # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed.
            raise""",
        """        except CrawlerBlocked:
            # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed.
            return None""",
        "tests/test_dubrovnik.py::test_robots_base_crawler_blocked_fails_closed",
    ),
    (
        "M7",
        "robots network error fail-open",
        ADAPTER,
        """        except httpx.HTTPError as e:
            self.blocked = True
            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt unreachable") from e""",
        """        except httpx.HTTPError as e:
            return None""",
        "tests/test_dubrovnik.py::test_robots_network_error_fails_closed",
    ),
    (
        "M8",
        "barcode preference: invalid ean exported as-is",
        ADAPTER,
        "        if is_valid_ean(ean):",
        "        if ean:",
        "tests/test_dubrovnik.py::test_invalid_ean_barkod_falls_back_to_valid_barkod",
    ),
    (
        "M9",
        "USE_CHAIN_ID_FOR_INVALID_GTIN disabled (invalid GTIN exported as-is)",
        ADAPTER,
        "    USE_CHAIN_ID_FOR_INVALID_GTIN = True",
        "    USE_CHAIN_ID_FOR_INVALID_GTIN = False",
        "tests/test_dubrovnik.py::test_invalid_gtin_replaced_by_chain_code_in_fix",
    ),
    (
        "M10",
        "raw traversal check disabled",
        ADAPTER,
        """            if not href or ".." in href:""",
        """            if not href:""",
        "tests/test_dubrovnik.py::test_raw_traversal_href_rejected_before_folding",
    ),
    (
        "M11",
        "branch download failure swallowed",
        ADAPTER,
        """                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: chain incomplete — store {store_id} failed"
                ) from e""",
        """                self.blocked = False
                continue""",
        "tests/test_dubrovnik.py::test_iter_stores_keeps_stores_yielded_before_a_failed_branch",
    ),
    (
        "M12",
        "empty store file accepted",
        ADAPTER,
        """            if not store.items:
                # An empty store file is not a silent gap either: the run
                # is incomplete, and the stores yielded before it are kept
                # (the Vuković pattern).
                logger.error(f"{url} published no products; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} published no products; chain incomplete"
                )""",
        """            if False and not store.items:
                # An empty store file is not a silent gap either: the run
                # is incomplete, and the stores yielded before it are kept
                # (the Vuković pattern).
                logger.error(f"{url} published no products; chain incomplete")
                self.blocked = True
                raise CrawlerBlocked(
                    f"{self.CHAIN}: {url} published no products; chain incomplete"
                )""",
        "tests/test_dubrovnik.py::test_iter_stores_empty_file_marks_chain_incomplete",
    ),
    (
        "M13",
        "index failure swallowed",
        ADAPTER,
        """            self.blocked = True
            raise CrawlerBlocked(
                f"{self.CHAIN}: chain incomplete — no price lists for {date}"
            ) from e""",
        """            self.blocked = False
            return""",
        "tests/test_dubrovnik.py::test_iter_stores_index_failure_blocks",
    ),
    (
        "M14",
        "impossible date accepted (month 13)",
        ADAPTER,
        """            logger.warning(
                f"{self.CHAIN}: skipping {file_name!r}: invalid date {date_str}"
            )
            return None""",
        """            published = datetime.date(2026, 1, 1)""",
        "tests/test_dubrovnik.py::test_file_pattern_rejects_services_and_foreign_shapes",
    ),
    (
        "M15",
        "services (USLUGE) files accepted",
        ADAPTER,
        r'r"^(?P<oib>\d+)_(?P<name>.+?)_(?P<store>\d{3})_ROBA_.+"',
        r'r"^(?P<oib>\d+)_(?P<name>.+?)_(?P<store>\d{3})_(?:ROBA|USLUGA_.+)"',
        "tests/test_dubrovnik.py::test_file_pattern_rejects_services_and_foreign_shapes",
    ),
    (
        "M16",
        "registration removed (CRAWLERS entry)",
        CRAWL,
        "    DubrovnikCrawler.CHAIN: DubrovnikCrawler,\n",
        "",
        "tests/test_dubrovnik.py::test_dubrovnik_registered_everywhere",
    ),
    (
        "M17",
        "same-day time tie-break disabled (date-only comparison)",
        ADAPTER,
        "            key = (published, published_time)",
        '            key = (published, "")',
        "tests/test_dubrovnik.py::test_get_index_page_time_breaks_same_day_tie",
    ),
    (
        "M18",
        "store keyed by (OIB, token) instead of token (former-OIB duplicate)",
        ADAPTER,
        """            key = (published, published_time)
            if store_id not in best or key > best[store_id][0]:
                best[store_id] = (key, url, published)""",
        """            key = (published, published_time)
            skey = (store_id, url.rsplit("/", 1)[-1].split("_")[0])
            if skey not in best or key > best[skey][0]:
                best[skey] = (key, url, published)""",
        "tests/test_dubrovnik.py::test_get_index_page_former_oib_file_loses_to_current_oib_same_store",
    ),
    (
        "M19",
        "case-insensitive price lookup disabled",
        ADAPTER,
        "            return next((v for k, v in row.items() if k and k.lower() == name), None)",
        "            return next((v for k, v in row.items() if k == name), None)",
        "tests/test_dubrovnik.py::test_keep_row_case_insensitive_price_lookup",
    ),
]


def run_tests(targets: str):
    # PYTHONDONTWRITEBYTECODE: the adapter source changes between mutants;
    # without this, two mutants of equal byte size written within one
    # filesystem timestamp tick can collide in __pycache__ and a stale
    # .pyc (a previous mutant's bytecode) gets imported — observed once as
    # a false SURVIVED for M4. Never write bytecode during the matrix.
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        ["uv", "run", "pytest", "-q", "-o", "addopts=", *targets.split()],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
    )
    return proc.returncode, proc.stdout + proc.stderr


def main():
    results = []
    baseline_rc, baseline_out = run_tests("tests/test_dubrovnik.py")
    print(f"baseline: rc={baseline_rc}")
    print(baseline_out.strip().splitlines()[-1])
    if baseline_rc != 0:
        print("BASELINE NOT GREEN — abort")
        sys.exit(1)

    for mid, desc, path, old, new, tests in MUTANTS:
        orig = path.read_text(encoding="utf-8")
        if old not in orig:
            results.append((mid, desc, "PATCH-MISS", tests, ""))
            continue
        mutated = orig.replace(old, new, 1)
        path.write_text(mutated, encoding="utf-8")
        try:
            rc, out = run_tests(tests)
        finally:
            path.write_text(orig, encoding="utf-8")
        killed = rc != 0
        # capture the failing line(s)
        fail_lines = [
            line
            for line in out.splitlines()
            if "FAILED" in line or "error" in line.lower()
        ]
        results.append(
            (
                mid,
                desc,
                "KILLED" if killed else "SURVIVED",
                tests,
                fail_lines[0][:160]
                if fail_lines
                else out.strip().splitlines()[-1][:160],
            )
        )

    # restore check
    assert ADAPTER.read_text(encoding="utf-8") == ADAPTER_ORIG
    assert CRAWL.read_text(encoding="utf-8") == CRAWL_ORIG
    assert DAILY.read_text(encoding="utf-8") == DAILY_ORIG
    rc, out = run_tests("tests/test_dubrovnik.py")
    print(f"restored baseline: rc={rc} {out.strip().splitlines()[-1]}")

    print()
    print("=== mutation matrix ===")
    survivors = 0
    for mid, desc, status, tests, detail in results:
        print(f"{status:9s} {mid}: {desc}")
        print(f"          tests: {tests}")
        print(f"          detail: {detail}")
        if status != "KILLED":
            survivors += 1
    print(f"mutants killed: {len(results) - survivors}/{len(results)}")
    sys.exit(1 if survivors or rc != 0 else 0)


if __name__ == "__main__":
    main()
