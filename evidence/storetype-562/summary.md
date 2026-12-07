# Evidence summary — cjena-hr#562 (`store_type` on GET /v2/basket/ rows)

Probes: read-only GETs, public data only, no live-DB imports, :8123 never
restarted. BEFORE = deployed :8123 (pre-change code). AFTER = same worktree
code served read-only on :8201 against the SAME cjena RO DB (cjena_ro) that
:8123 uses (`probe_app.py`, the evidence/v2-search-251 pattern); the probe
server was started from this session and killed afterwards via its own PID.

Query (identical for both, the issue's cited Otočac 3-item cart):
`/v2/basket/?town=otocac&eans=3850108020656,3859890611158,3856028414315`

| | before (:8123) | after (:8201, worktree code) |
|---|---|---|
| HTTP | 200 | 200 |
| stores | 6 | 6 |
| row keys | 9 (no `store_type`) | 10 (`store_type` added, nothing removed) |
| ranking / cheapest | [] / null | [] / null (unchanged) |
| other fields | — | identical to before (verified programmatically) |

`store_type` values on the after response (real `public.stores.type`, not a
chain map):

| chain | store_code | store_type |
|---|---|---|
| ina | S062 | benzinska_postaja |
| konzum | 0453 | super |
| pivac | T162 | mesnica |
| plodine | 068 | supermarket |
| studenac | T949 | prodavaonica |
| tisak | 915270 | kiosk |

Null-honesty (issue data caveats): covered by
`tests/test_storetype562.py::test_missing_or_null_store_type_stays_null`
— a null `s.type` (e.g. mueller rows) or a pre-#562 test-double row yields
`store_type: null`, never an invented chain-map guess.

Files: `before-live-otocac.json`, `after-live-otocac.json`, `probe_app.py`,
`probe-server.log`.
