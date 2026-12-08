# Round-5 evidence notes (critic-gate)

Live probe after the round-4 defect fix, commit `27e5d75` (branch
`lane/storeless-607-followup`, PR #102), 2026-12-08 ~01:55 Europe/Zagreb.

Server: real v2 router on the live read-only DB (cjena_ro), same start
command as round4-notes.md (port 8137).

The round-4 fix only changes the EMPTY-fallback paths (defaults set before
early returns), so the happy-path responses are byte-identical to round 4 —
the sha256 table below matches round4-notes.md exactly. That identity is
itself the regression proof: no happy-path drift from the defaults change.

| file | endpoint | sha256 |
|---|---|---|
| round5-basket.json | `GET /v2/basket/?town=gornji-bogicevci&eans=3858884601731` | e77d422ab9c6d2f3211a20f085293e3a4d641ebe3382ac31dc1267c0034239ea |
| round5-search.json | `GET /v2/search/?q=mlijeko&town=gornji-bogicevci` | a922f1ce94d010cfe2e16e2ec5995d2240e7e4eaa5a5c5f1df15f4bf7448eddc |
| round5-product.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci` | 6e9900db77258904a6c50ce4b8ec1d11b9853690b3ab884a9a91edd46802aad8 |
| round5-product-chains-lidl.json | `GET /v2/products/3858884601731/?town=gornji-bogicevci&chains=lidl` | 881f38adf6eb6f8d652b459f3fd0501db30fe5f58dbd6dadc01854ef2157d621 |
| round5-basket-zagreb.json | `GET /v2/basket/?town=zagreb&eans=3858884601731` (mapped-town control) | 4ce6800ed70207b926a171682aeb9d3d78c6ea1b669fe648d446a8ee129d770a |
| round5-search-zagreb.json | `GET /v2/search/?q=mlijeko&town=zagreb` (mapped-town control) | 561c5d727bdf75e489594ff5cad5dd415f407e59d22f7ffad0a0532482a4c6d0 |

The round-4 defect (empty-path provenance) is covered by three new offline
regressions, falsified against the pre-fix code:

```
$ git stash push service/routers/v2.py   # revert only the fix
uv run pytest tests/test_storeless607.py -q
FAILED tests/test_storeless607.py::test_search_zero_match_still_carries_provenance
FAILED tests/test_storeless607.py::test_search_no_coordinates_still_carries_provenance
FAILED tests/test_storeless607.py::test_search_empty_rings_still_carries_provenance
3 failed, 12 passed
$ git stash pop && uv run pytest tests/test_storeless607.py -q
15 passed
```

Targeted suite (owned + adjacent files):

```
uv run pytest tests/test_storeless607.py tests/test_nullprice609.py \
  tests/test_basket_price_index_36.py tests/test_search_relevance_128.py \
  tests/test_storetype562.py -q -p no:randomly
=> 48 passed
```

Full suite re-run at `27e5d75` — recorded in the critic bundle transcript
(02-verification-transcript.txt).

ruff check + ruff format --check + ty: clean on touched files.