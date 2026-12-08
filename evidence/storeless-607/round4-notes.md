# Round-4 evidence notes (critic-gate)

Live probe after the round-3 blocker fix (`031819d`) and the merge of
`gh/main` (`5d269b2`), 2026-12-08 ~01:45 Europe/Zagreb, branch
`lane/storeless-607-followup`, PR #102.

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
| round4-basket.json | `GET /v2/basket/?town=gornji-bogicevci&eans=3858884601731` | e77d422ab9c6d2f3211a20f085293e3a4d641ebe3382ac31dc1267c0034239ea |
| round4-search.json | `GET /v2/search/?q=mlijeko&town=gornji-bogicevci` | a922f1ce94d010cfe2e16e2ec5995d2240e7e4eaa5a5c5f1df15f4bf7448eddc |
| round4-product.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci` | 6e9900db77258904a6c50ce4b8ec1d11b9853690b3ab884a9a91edd46802aad8 |
| round4-product-chains-lidl.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci&chains=lidl` | 881f38adf6eb6f8d652b459f3fd0501db30fe5f58dbd6dadc01854ef2157d621 |
| round4-basket-zagreb.json | `GET /v2/basket/?town=zagreb&eans=3858884601731` (mapped-town control) | 4ce6800ed70207b926a171682aeb9d3d78c6ea1b669fe648d446a8ee129d770a |
| round4-search-zagreb.json | `GET /v2/search/?q=mlijeko&town=zagreb` (mapped-town control) | 561c5d727bdf75e489594ff5cad5dd415f407e59d22f7ffad0a0532482a4c6d0 |

Measured values — the round-3 blocker is now visible in ALL responses:

- basket (gornji-bogicevci, storeless): `store_source=town_radius`,
  `radius_km=15.0`, `radius_widened=false`, 26 stores.
- search (storeless): `store_source=town_radius`, `radius_km=15.0`,
  `radius_widened=false`; 20 products, 5 priced (NEW keys).
- product detail (storeless): `store_source=town_radius`, `radius_km=15.0`,
  `radius_widened=false`; 7 chains priced (bipa 1.25, boso 1.33, konzum
  1.19, lidl 1.19, pivac 1.29, tisak 1.79, trgovina-krk 1.89) (NEW keys).
- product detail WITH `chains=lidl`: exactly one chain row, `lidl 1.19`.
- zagreb basket control: `store_source=store_town`, `radius_km=null`,
  `radius_widened=false`, 701 stores.
- zagreb search control: `store_source=store_town`, `radius_km=null`,
  `radius_widened=false`; 20 products, 13 priced.

CI: run 47955566083 SUCCESS on `5d269b2` (merged HEAD at probe time);
runs 47955501240 / 47954224656 SUCCESS on `031819d` / `1b6f5c2`. The
earlier failures (47953406744, 47953648788) were
`tests/test_storetype562.py::test_store_type_comes_from_stores_join` — the
unquoted `cjena.store_town` substring in the new EXISTS shadowed the #562
fake dispatch; fixed by `1b6f5c2` (quoted `"store_town"`).

Verification transcript is recorded in the critic bundle; summary:

```
uv run pytest tests/test_storeless607.py tests/test_nullprice609.py \
  tests/test_basket_price_index_36.py tests/test_search_relevance_128.py \
  tests/test_storetype562.py tests/test_agg610.py -q -p no:randomly
=> 54 passed
uv run pytest -q   (full suite, at 031819d)
=> 1380 passed, 7 skipped in 544.90s
```

Falsification of the round-3 blocker fix (revert `service/routers/v2.py`
to `1b6f5c2`, keep the new tests):

```
FAILED tests/test_storeless607.py::test_search_storeless_town_prices_radius_stores
FAILED tests/test_storeless607.py::test_product_detail_storeless_town_prices_radius_stores
FAILED tests/test_storeless607.py::test_search_fallback_chains_filter_widens_past_excluded_ring
3 failed, 9 passed
```

ruff check + ruff format --check + ty: clean on touched files.