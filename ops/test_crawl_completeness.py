"""Unit tests for ops/crawl-completeness.py (bureksirovic-web/cjena-hr#79).

Runnable three ways (renamed from crawl-completeness.test.py by #148 so
plain `uv run pytest` collects it; the module under test keeps its
hyphenated name and is loaded via importlib below):
    uv run pytest ops/test_crawl_completeness.py
    python3 ops/test_crawl_completeness.py
    python3 -m unittest test_crawl_completeness  (from ops/)

The tests build synthetic crawl roots and invoke the check as a standalone
subprocess, so they prove the script's real exit codes and messages, and
they fail on regression (e.g. if the check starts exiting 0 on incomplete
days, or stops naming the incomplete chains).
"""

import importlib.util
import json
import subprocess
import sys
import unittest
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "ops" / "crawl-completeness.py"
DAY = date(2026, 12, 6)

spec = importlib.util.spec_from_file_location("crawl_completeness", SCRIPT)
assert spec is not None and spec.loader is not None  # narrows ModuleSpec | None
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)

EXPECTED, THRESHOLD = cc.load_baseline()


def write_chain(
    root: Path, chain: str, stores: int, products: int, prices: int
) -> None:
    chain_dir = root / "data" / f"{DAY:%Y-%m-%d}" / chain
    chain_dir.mkdir(parents=True, exist_ok=True)
    for name, n in (("stores", stores), ("products", products), ("prices", prices)):
        (chain_dir / f"{name}.csv").write_text(
            "header\n" + "row\n" * n, encoding="utf-8"
        )


def run_check(
    *extra_args: str, root: Path | None = None
) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT)]
    if root is not None:
        cmd.append(str(root))
    cmd += ["--date", f"{DAY:%Y-%m-%d}", *extra_args]
    return subprocess.run(cmd, capture_output=True, text=True, cwd=REPO_ROOT)


class BaselineTests(unittest.TestCase):
    def test_baseline_reads_real_expected_and_threshold(self):
        # The baseline must come from the real daily.py, not a copy.
        self.assertGreater(len(EXPECTED), 0)
        self.assertIsInstance(EXPECTED["studenac"], tuple)
        self.assertEqual(len(EXPECTED["studenac"]), 3)
        self.assertGreater(THRESHOLD, 0.0)
        self.assertLess(THRESHOLD, 1.0)


class PassTests(unittest.TestCase):
    def test_all_chains_complete_exits_zero(
        self,
    ):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for chain, (stores, products, prices) in EXPECTED.items():
                write_chain(root, chain, stores, products, prices)
            result = run_check(root=root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Complete: {len(EXPECTED)}/{len(EXPECTED)}", result.stdout)
        self.assertIn("PASS", result.stdout)


class FailTests(unittest.TestCase):
    def test_missing_chains_fail_and_are_named(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chains = sorted(EXPECTED)
            complete = chains[:10]
            missing = chains[10:]
            for chain in complete:
                write_chain(root, chain, *EXPECTED[chain])
            result = run_check(root=root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL", result.stdout)
        for chain in missing:
            self.assertIn(chain, result.stdout, f"{chain} not named as incomplete")
        for chain in complete:
            self.assertNotIn(f"  {chain}:", result.stdout)

    def test_counts_below_threshold_are_incomplete(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for chain, (stores, products, prices) in EXPECTED.items():
                # One chain at 94% of stores: below the 95% THRESHOLD.
                if chain == "studenac":
                    stores = int(stores * 0.94)
                write_chain(root, chain, stores, products, prices)
            result = run_check(root=root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("studenac", result.stdout)
        self.assertIn("counts below", result.stdout)

    def test_missing_csv_files_are_incomplete(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for chain, counts in EXPECTED.items():
                write_chain(root, chain, *counts)
            # Remove one CSV from one chain.
            victim = sorted(EXPECTED)[0]
            (root / "data" / f"{DAY:%Y-%m-%d}" / victim / "prices.csv").unlink()
            result = run_check(root=root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(victim, result.stdout)
        self.assertIn("CSV files missing", result.stdout)

    def test_missing_data_dir_fails(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            result = run_check(root=Path(tmp))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("data dir missing", result.stdout)


class ThresholdTests(unittest.TestCase):
    def test_min_complete_allows_known_incomplete_count(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chains = sorted(EXPECTED)
            for chain in chains[:5]:
                write_chain(root, chain, *EXPECTED[chain])
            # 5 complete, len(EXPECTED)-5 incomplete.
            result = run_check("--min-complete", "5", root=root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_min_complete_above_actual_fails(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chains = sorted(EXPECTED)
            for chain in chains[:5]:
                write_chain(root, chain, *EXPECTED[chain])
            result = run_check("--min-complete", "6", root=root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL", result.stdout)

    def test_default_threshold_requires_every_chain(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chains = sorted(EXPECTED)
            for chain in chains[:-1]:
                write_chain(root, chain, *EXPECTED[chain])
            result = run_check(root=root)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)


class StatusJsonTests(unittest.TestCase):
    def _payload(self, complete_chains: list[str]) -> dict:
        chains = {}
        for chain, (stores, products, prices) in EXPECTED.items():
            done = chain in complete_chains
            chains[chain] = {
                "complete": done,
                "actual": {
                    "stores": stores if done else 0,
                    "products": products if done else 0,
                    "prices": prices if done else 0,
                }
                if done
                else None,
                "expected": {"stores": stores, "products": products, "prices": prices},
            }
        return {
            "date": f"{DAY:%Y-%m-%d}",
            "threshold": THRESHOLD,
            "chains": chains,
        }

    def test_status_json_all_complete_passes(self):
        import tempfile

        payload = self._payload(list(EXPECTED))
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "status.json"
            f.write_text(json.dumps(payload), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--status-json",
                    str(f),
                    "--date",
                    f"{DAY:%Y-%m-%d}",
                ],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS", result.stdout)

    def test_status_json_incomplete_fails_and_names_chains(self):
        import tempfile

        chains = sorted(EXPECTED)
        payload = self._payload(chains[:3])
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "status.json"
            f.write_text(json.dumps(payload), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--status-json",
                    str(f),
                    "--date",
                    f"{DAY:%Y-%m-%d}",
                ],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
            )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for chain in chains[3:]:
            self.assertIn(chain, result.stdout)

    def test_status_json_date_mismatch_warns(self):
        import tempfile

        payload = self._payload(list(EXPECTED))
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "status.json"
            f.write_text(json.dumps(payload), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--status-json",
                    str(f),
                    "--date",
                    "2026-01-01",
                ],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING", result.stdout)


class UsageTests(unittest.TestCase):
    def test_no_source_exits_error(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--date", f"{DAY:%Y-%m-%d}"],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
        self.assertEqual(result.returncode, 2)

    def test_bad_root_exits_error(self):
        result = run_check(
            root=Path("/nonexistent-root-79"),
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
