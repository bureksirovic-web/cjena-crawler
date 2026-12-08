# Round-3 evidence notes (critic-gate)

Live re-probe after both critic fixes, commit `511c495` (branch
`lane/storeless-607-followup`, PR #102), 2026-12-08 ~01:30 Europe/Zagreb.

Server: real v2 router on the live read-only DB (cjena_ro), started with:

```
pw=$(sudo systemd-creds decrypt /etc/cjena/ro-db-password.cred)
enc=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$pw")
V2_DB_DSN="postgresql://cjena_ro:${enc}@127.0.0.1:5432/cjena" \
  PYTHONPATH=evidence/basket-plan-async-180 \
  uv run --frozen uvicorn probe_app:app --host 127.0.0.1 --port 8137
```

Probe commands and full JSON (untrimmed) in this directory; sha256:

| file | endpoint | sha256 |
|---|---|---|
| round3-basket.json | `GET /v2/basket/?town=gornji-bogicevci&eans=3858884601731` | e77d422ab9c6d2f3211a20f085293e3a4d641ebe3382ac31dc1267c0034239ea |
| round3-search.json | `GET /v2/search/?q=mlijeko&town=gornji-bogicevci` | b4d49c730765c20c20f5f827ba2eec60da3bd92f95d4107b5056a95d5fa73df6 |
| round3-product.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci` | ded1503e2fb84849f23bcf1b45547ea2bdba59e2377186455be10dea5bcaafd5 |
| round3-product-chains-lidl.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci&chains=lidl` | 85212b77edc01b854e82318784f835259bf9c51ee3e55c32408978da71004b68 |
| round3-basket-zagreb.json | `GET /v2/basket/?town=zagreb&eans=3858884601731` (mapped-town control) | 4ce6800ed70207b926a171682aeb9d3d78c6ea1b669fe648d446a8ee129d770a |

Measured values:

- basket (gornji-bogicevci, storeless): `store_source=town_radius`,
  `radius_km=15.0`, `radius_widened=false`, 26 stores — unchanged from the
  committed `after-basket.json`.
- search: 20 products, 5 priced (was 6 at the first probe; the price set
  moves with the live `prices` table — count varies by day, the behaviour
  "priced, not empty" is the criterion).
- product detail: 7 chains priced (bipa 1.25, boso 1.33, konzum 1.19,
  lidl 1.19, pivac 1.29, tisak 1.79, trgovina-krk 1.89) — identical to
  `after-product.json`.
- product detail WITH `chains=lidl` (new, exercises the round-2 fix path):
  exactly one chain row, `lidl min_price 1.19` — the chains filter now
  scopes the radius fallback stores, not just the price rows.
- zagreb control: `store_source=store_town`, 701 stores — unchanged.

Targeted tests (all four owned/adjacent files):

```
uv run pytest tests/test_storeless607.py tests/test_nullprice609.py \
  tests/test_basket_price_index_36.py tests/test_search_relevance_128.py -q
=> 40 passed
```

The two new chain-filtered regressions were falsified against the pre-fix
code (revert the one-line fix, both fail; restore, both pass):

```
FAILED tests/test_storeless607.py::test_product_detail_fallback_chains_filter_widens_past_excluded_ring
FAILED tests/test_storeless607.py::test_product_detail_fallback_chains_filter_stops_at_15km
2 failed, 2 passed, 7 deselected
```

ruff check + ruff format --check + ty: clean on touched files.