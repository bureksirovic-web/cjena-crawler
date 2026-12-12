#!/usr/bin/env python3
"""Mutation matrix for issue #436 (salus).

Each mutant is applied to the owned file(s); the salus suite
(uv run pytest tests/test_salus.py -q -o addopts=) must FAIL, proving the
guard has a biting test. The file is then restored and the suite must be
green again. The result is written to
evidence/salus-436/mutation-matrix.txt.

Run from the repo root:
    uv run python -B evidence/salus-436/mutation_matrix.py
"""

import datetime
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SALUS = REPO / "crawler" / "store" / "salus.py"
CRAWL = REPO / "crawler" / "crawl.py"
DAILY = REPO / "crawler" / "cli" / "daily.py"
TESTS = REPO / "tests" / "test_salus.py"
OUT = REPO / "evidence" / "salus-436" / "mutation-matrix.txt"

# (id, description, file, old, new, catching test)
MUTANTS = [
    (
        "M1",
        "barcode preference reversed (barkod wins over ean_barkod)",
        SALUS,
        '        if is_valid_ean(ean):\n            row["barkod"] = ean\n        elif is_valid_ean(barkod):\n            row["barkod"] = barkod\n        else:\n            row["barkod"] = ""',
        '        if is_valid_ean(barkod):\n            row["barkod"] = barkod\n        elif is_valid_ean(ean):\n            row["barkod"] = ean\n        else:\n            row["barkod"] = ""',
        "test_valid_ean_barkod_preferred_over_barkod",
    ),
    (
        "M2",
        "USE_CHAIN_ID_FOR_INVALID_GTIN off",
        SALUS,
        "USE_CHAIN_ID_FOR_INVALID_GTIN = True",
        "USE_CHAIN_ID_FOR_INVALID_GTIN = False",
        "test_invalid_gtin_replaced_by_chain_code_in_fix",
    ),
    (
        "M3",
        "keep_row zero/negative guard removed",
        SALUS,
        "        if price <= 0:\n            # Zero or negative: not for sale (the Talan pattern).\n            return False\n        return True",
        "        return True",
        "test_keep_row_rejects_zero_and_unparsable_prices",
    ),
    (
        "M4",
        "keep_row missing-price guard removed",
        SALUS,
        "        if price is None:\n            logger.warning(\n                f\"{self.CHAIN}: row {_get('naziv') or '?'!r} has no valid \"\n                f\"price ({price_value!r}), skipping\"\n            )\n            return False",
        "        if price is None:\n            return True",
        "test_keep_row_rejects_row_with_unit_price_but_no_retail_price",
    ),
    (
        "M5",
        "unit_price repointed at the retail price column",
        SALUS,
        '"unit_price": ("cijena_za_jedinicu_mjere", False),',
        '"unit_price": ("maloprodajna_cijena", False),',
        "test_unit_price_column_is_read_not_fallen_back",
    ),
    (
        "M6",
        "sidrena_cijena anchor alias removed",
        SALUS,
        '        if "bazna_cijena" not in row and "sidrena_cijena" in row:\n            row["bazna_cijena"] = row["sidrena_cijena"]',
        "        pass",
        "test_salus_web_csv_missing_barcode",
    ),
    (
        "M7",
        "available (dostupnost) mapping removed",
        SALUS,
        '        "available": ("dostupnost", False),',
        "",
        "test_availability_flag_read_when_published",
    ),
    (
        "M8",
        "sale-flag mirror removed (active path)",
        SALUS,
        '        if on_special and data.get("special_price") is None:\n            data["special_price"] = data["price"]',
        "        pass",
        "test_special_flag_active_mirrors_price_when_published",
    ),
    (
        "M9",
        "sale-flag mirror unconditional (dormant path broken)",
        SALUS,
        '        if on_special and data.get("special_price") is None:\n            data["special_price"] = data["price"]',
        '        if data.get("special_price") is None:\n            data["special_price"] = data["price"]',
        "test_special_flag_dormant_on_branch_files",
    ),
    (
        "M10",
        "FILE_PATTERN kind token unpinned (services leak in)",
        SALUS,
        "(?P<kind>ROBA)",
        "(?P<kind>[^_]+)",
        "test_file_pattern_rejects_services_and_foreign_shapes",
    ),
    (
        "M11",
        "FILE_PATTERN date bounds removed (impossible date accepted)",
        SALUS,
        "(?P<date>\\d{4}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\\d|3[01]))",
        "(?P<date>\\d{8})",
        "test_file_pattern_rejects_services_and_foreign_shapes",
    ),
    (
        "M12",
        "CHECKSUM_PATTERN loosened",
        SALUS,
        'CHECKSUM_PATTERN = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)',
        'CHECKSUM_PATTERN = re.compile(r"[0-9a-z]{1,}", re.IGNORECASE)',
        "test_parse_download_url_rejects_foreign_shapes",
    ),
    (
        "M13",
        "branch-code cross-check removed",
        SALUS,
        '            if m["code"] != parsed["branch_code"]:\n                logger.warning(\n                    f"Skipping {name}: file name branch code "\n                    f"{m[\'code\']!r} != link branch_code {parsed[\'branch_code\']!r}"\n                )\n                continue',
        "            pass",
        "test_parse_index_skips_date_mismatch_checksum_and_code",
    ),
    (
        "M14",
        "file-name date cross-check removed",
        SALUS,
        '            if m["date"] != day.replace("-", ""):\n                logger.warning(\n                    f"Skipping {name}: file name date {m[\'date\']} != requested {day}"\n                )\n                continue',
        "            pass",
        "test_parse_index_skips_date_mismatch_checksum_and_code",
    ),
    (
        "M15",
        "branch-code dedup removed",
        SALUS,
        '            if parsed["branch_code"] in seen_codes:',
        "            if False:",
        "test_parse_index_dedups_branch_codes",
    ),
    (
        "M16",
        "empty-index ValueError removed",
        SALUS,
        '        if not entries:\n            raise ValueError(f"No price list found for {date}")',
        "        pass",
        "test_parse_index_raises_when_no_price_lists",
    ),
    (
        "M17",
        "robots disallow check removed",
        SALUS,
        '        if not self._robots_allows(url):\n            self.blocked = True\n            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt disallows {url}")',
        "        pass",
        "test_robots_disallow_blocks_the_chain",
    ),
    (
        "M18",
        "robots 404 treated as a block instead of 'no rules'",
        SALUS,
        '            if status in (403, 429) or status >= 500:\n                self.blocked = True\n                raise CrawlerBlocked(\n                    f"{self.CHAIN}: robots.txt returned {status}"\n                ) from e\n            return None',
        '            self.blocked = True\n            raise CrawlerBlocked(\n                f"{self.CHAIN}: robots.txt returned {status}"\n            ) from e',
        "test_robots_missing_allows_the_fetch",
    ),
    (
        "M19",
        "robots 5xx fail-closed removed",
        SALUS,
        "            if status in (403, 429) or status >= 500:",
        "            if status in (403, 429):",
        "test_robots_5xx_fails_closed",
    ),
    (
        "M20",
        "robots 403 fail-closed removed",
        SALUS,
        "            if status in (403, 429) or status >= 500:",
        "            if status in (429,) or status >= 500:",
        "test_robots_403_blocks_the_chain",
    ),
    (
        "M21",
        "robots network-error fail-closed removed",
        SALUS,
        '        except httpx.HTTPError as e:\n            self.blocked = True\n            raise CrawlerBlocked(f"{self.CHAIN}: robots.txt unreachable") from e',
        "        except httpx.HTTPError:\n            return None",
        "test_robots_network_error_fails_closed",
    ),
    (
        "M22",
        "download URL validation removed",
        SALUS,
        '        if self._parse_download_url(url) is None:\n            self.blocked = True\n            raise CrawlerBlocked(f"{self.CHAIN}: download URL not accepted: {url}")',
        "        pass",
        "test_fetch_price_file_rejects_unvalidated_urls",
    ),
    (
        "M23",
        "failed branch download tolerated (silent gap)",
        SALUS,
        '            except Exception as e:\n                logger.error(\n                    f"{self.CHAIN}: store {store.store_id} unusable: {e}", exc_info=True\n                )\n                self.blocked = True\n                raise CrawlerBlocked(\n                    f"{self.CHAIN}: chain incomplete — store {store.store_id} failed"\n                ) from e',
        "            except Exception:\n                continue",
        "test_iter_stores_keeps_stores_yielded_before_a_failed_branch",
    ),
    (
        "M24",
        "empty store file tolerated (silent gap)",
        SALUS,
        "            if not store.items:",
        "            if False:",
        "test_iter_stores_empty_file_marks_chain_incomplete",
    ),
    (
        "M25",
        "index failure tolerated (silent gap)",
        SALUS,
        '        except Exception as e:\n            logger.error(f"{self.CHAIN}: index unusable for {date}: {e}", exc_info=True)\n            self.blocked = True\n            raise CrawlerBlocked(\n                f"{self.CHAIN}: chain incomplete — no price lists for {date}"\n            ) from e',
        "        except Exception:\n            return iter(())",
        "test_iter_stores_index_failure_blocks",
    ),
    (
        "M26",
        "blocked-flag reset removed between runs",
        SALUS,
        "        self.blocked = False",
        "        pass",
        "test_iter_stores_blocked_flag_resets_between_runs",
    ),
    (
        "M27",
        "parse_address postcode split removed",
        SALUS,
        '        for i, part in enumerate(parts):\n            if len(part) == 5 and part.isdigit():\n                return " ".join(parts[:i]), " ".join(parts[i + 1 :]), part',
        '        return " ".join(parts), "", ""',
        "test_parse_address_splits_slug",
    ),
    (
        "M28",
        "REQUIRED_COLUMNS barcode any-of collapsed to barkod only",
        SALUS,
        '["barkod", "ean_barkod"],',
        '"barkod",',
        "test_required_any_of_columns_accepts_ean_barkod_only",
    ),
    (
        "M29",
        "get_index drops the date parameter",
        SALUS,
        'url = f"{self.INDEX_URL}?pricelist_date={date.isoformat()}"',
        "url = self.INDEX_URL",
        "test_get_index_requests_the_dated_url",
    ),
    (
        "M30",
        "CRAWLERS registration removed",
        CRAWL,
        "    SalusCrawler.CHAIN: SalusCrawler,\n",
        "",
        "test_salus_registered_everywhere",
    ),
    (
        "M31",
        "EXPECTED registration removed",
        DAILY,
        '    "salus": (9, 38_459, 131_286),',
        '    # "salus": (9, 38_459, 131_286),',
        "test_salus_registered_everywhere",
    ),
    (
        "M32",
        "raw traversal check removed in parse_index",
        SALUS,
        '            if ".." in href:\n                logger.warning(f"Skipping {name}: raw link carries \'..\': {href!r}")\n                continue',
        "            pass",
        "test_parse_index_rejects_foreign_hosts_and_traversal",
    ),
]


def run_suite() -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "uv",
            "run",
            "pytest",
            str(TESTS),
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    )


def failed_tests(output: str) -> list[str]:
    out = []
    for line in output.splitlines():
        if line.startswith("FAILED "):
            out.append(line.split("::")[-1].split(" ")[0])
    return out


def main() -> int:
    backups = {}
    for f in (SALUS, CRAWL, DAILY):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f.suffix)
        shutil.copyfile(f, tmp.name)
        backups[f] = tmp.name

    def restore():
        for f, backup in backups.items():
            shutil.copyfile(backup, f)

    lines = [
        "MUTATION MATRIX — issue #436 (salus)",
        f"Generated {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "Method: each mutant applied to the owned file; the salus suite",
        "  (uv run pytest tests/test_salus.py -q -o addopts=) must FAIL,",
        "  proving the guard has a biting test. The file is then restored",
        "  and the suite must be green again.",
        "",
    ]

    # Baseline must be green.
    proc = run_suite()
    if proc.returncode != 0:
        lines.append(f"BASELINE: FAIL (exit {proc.returncode}) — fix before mutating")
        lines.append(proc.stdout[-2000:])
        OUT.write_text("\n".join(lines) + "\n")
        print("\n".join(lines))
        return 1
    lines.append("BASELINE: restored state green (exit 0)")
    lines.append("")

    caught = 0
    not_caught = []
    for mid, desc, path, old, new, catching in MUTANTS:
        src = path.read_text()
        if old not in src:
            lines.append(
                f"{mid}: SKIP — mutation target string not found in {path.name}"
            )
            not_caught.append(mid)
            continue
        path.write_text(src.replace(old, new, 1))
        proc = run_suite()
        if proc.returncode != 0:
            fails = failed_tests(proc.stdout)
            ok = catching in fails
            caught += 1
            lines.append(f"{mid}: {desc}")
            lines.append(f"  mutant FAILED as expected (exit {proc.returncode})")
            lines.append(
                f"  catching test: {catching} — {'CONFIRMED' if ok else 'NOT in failure list'}"
            )
            lines.append(
                f"  failing tests: {', '.join(fails) if fails else '(none listed)'}"
            )
        else:
            lines.append(f"{mid}: {desc}")
            lines.append("  mutant NOT CAUGHT — suite green with the mutant applied")
            not_caught.append(mid)
        restore()
        lines.append("")

    # Final: restored state must be green.
    proc = run_suite()
    if proc.returncode != 0:
        lines.append(f"FINAL: FAIL (exit {proc.returncode})")
        lines.append(proc.stdout[-2000:])
        OUT.write_text("\n".join(lines) + "\n")
        print("\n".join(lines))
        return 1
    lines.append("FINAL: restored state green (exit 0)")
    lines.append(f"Caught: {caught}/{len(MUTANTS)} mutants")
    if not_caught:
        lines.append(f"Not caught: {', '.join(not_caught)}")

    OUT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0 if not not_caught else 1


if __name__ == "__main__":
    sys.exit(main())
