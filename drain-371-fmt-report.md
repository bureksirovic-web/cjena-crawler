# drain-371-fmt report — PR #371 lane (bureksirovic-web/necesrazbojnice-crawler)

Branch `lane/rc1-osm-313`, pushed to remote `gh` only. Prior rounds:
geometry fixes (head `35bc1ff`, see `drain-371-shrink-report.md` addendum).

## Round 2 — Luna VERDICT: BLOCK on head `35bc1ff` (2026-12-11)

Three findings; all fixed. The generated artifact `data/osm_municipality.json`
is NOT re-committed in any fix (it is deploy-time generated, gitignored).

### Finding 1 — reader expects a removed artifact, no configured path
`service/osm_municipality.py`: the artifact path is now CONFIGURABLE.
Resolution order in `resolve_artifact_path()`:
1. explicit `path` argument to `load_artifact(path)`,
2. `CJENA_OSM_MUNICIPALITY_JSON` environment variable (new `ARTIFACT_ENV_VAR`),
3. documented default `data/osm_municipality.json` (repo root).

A missing resolved path still raises `FileNotFoundError` naming the generator
command AND the env var (`... run scripts/osm_municipality_assign.py --osm
<extract> --stores <csv> --out <path> to regenerate it (or set
CJENA_OSM_MUNICIPALITY_JSON to an existing artifact path)`). Deployments
generate the artifact at deploy time and point the service at it via the env
var — no blob in the repo, no silent empty fallback. Module docstring updated.

### Finding 2 — `load_store_coords` crashed on malformed CSV coordinates
`scripts/osm_municipality_assign.py`: per-row validation via `_parse_coord`.
Blank `lat`/`lon` → `None` (downstream reason `no_coordinate`, unchanged).
NON-BLANK but unparseable → the row is set aside and RECORDED, never fatal:
`load_store_coords` now returns `(stores, invalid)` where `invalid` is
`[(store_key, detail), ...]`; `main()` writes each invalid row into the
artifact as `{"municipality": null, "reason": "invalid_coordinate",
"detail": ...}`, prints a stderr warning, and counts it under
`counts.invalid_coordinate`. `StoreAssignment` gained an optional `detail`
key (`NotRequired[str]`).

### Finding 3 — `compute_metric.py` read the removed artifact unconditionally
`evidence/rc1-osm-313/compute_metric.py`: `--artifact` is now a REQUIRED
explicit argument (the generated artifact is not committed); a missing
artifact fails loudly naming the generator command. The docstring lists the
three required inputs (OSM extract, sweep run dir, generated artifact) and
the generation command. Reproduction:

```
python scripts/osm_municipality_assign.py --osm <extract> --stores <csv> --out <artifact>
python evidence/rc1-osm-313/compute_metric.py --osm <extract> --run <run-dir> --artifact <artifact> --out evidence/rc1-osm-313/metric.json
```

Also fixed while there: `--osm`/`--run`/`--out` now declare `type=Path`
(string argv values crashed on `.open()`/`.parent`).

### Tests (hermetic: no DB, no network, no sudo)
New `tests/test_osm_assign_inputs_313.py` (6 tests): valid rows proceed;
blank coordinate → `no_coordinate` row; malformed coordinates recorded not
fatal (3 malformed rows + 1 valid row in one CSV); end-to-end `main()` records
`invalid_coordinate` in the artifact; `compute_metric` runs with an explicit
`--artifact`; missing artifact fails loudly naming the generator.
`tests/test_osm_municipality_313.py` extended (+3): env var overrides the
default path; explicit path beats the env var; missing env-var path fails
loudly naming the generator + env var. Existing fail-loudly test updated for
the new cache/env resolution.

### Prove result
- `pytest tests/test_osm_assign_inputs_313.py tests/test_osm_municipality_313.py tests/test_osm_geo_313.py` → **46 passed** (30 geo + 10 reader + 6 inputs; the reader/inputs files grew by 3 + 6 this round).
- `ruff check` + `ruff format --check` on all touched files → clean.
- `ty check` on all touched files → All checks passed.
- Full suite: see the final message for the run result and head sha.

### Admin rule
No admin action needed: all tests hermetic, no DB, no sudo. No
`needs-admin` issue filed.