# mueller-serve-896 report — Müller rows served with empty store_type / null address+city (bureksirovic-web/cjena-hr#896)

**Verdict: fixed-in-sql (address/city), plus a data-backfill follow-up for `store_type`.**

- `address`/`city`: FIXED in the serving SQL — `GET /v2/stores/` now falls
  back column-by-column to the `cjena.store_town` mapping row (which carries
  the real Müller street + city for all 95 rows). Verified on the live
  staging DB: Zadar Müller 4983 now serves `address="Murvica 1", city="Zadar"`.
- `zipcode`: still `null` — it is genuinely absent everywhere (all 95
  enrichment rows carry an empty zipcode; nothing to serve).
- `store_type`: the real `prodavaonica` value exists NOWHERE in the live DB
  (only in `upstream/enrichment/stores.csv` and the 2026-12-08 crawl archive).
  The serving SQL now returns `null` ("unknown", honest per #562) instead of
  a misleading `""`. Serving `prodavaonica` needs a **data backfill into
  `public.stores.type`** — a DB change this lane must not make (see
  "Follow-up" below).

## The problem (issue #896, S3)

`GET /v2/stores/?town=zadar` served Müller rows with `store_type:""`,
`address:null`, `city:null`, `zipcode:null` (`source:"store_town"`), although
the enrichment CSV carries all 95 Müller rows with `store_type="prodavaonica"`
+ non-empty address + city. Müller could not be labelled/filtered by store
type (F7) and displayed no address.

## Trace — where the fields were dropped (step 1)

Serving path: `service/routers/v2.py` → `stores_by_town()` (GET `/v2/stores/`),
the mapping query at ~line 2995. The projection was:

```sql
SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
       s.type AS store_type,
       s.address, s.city, s.zipcode, s.lat, s.lon, ...
FROM cjena.store_town st
JOIN cjena.towns t ON t.slug = st.town_slug
JOIN public.chains c ON c.code::text = st.chain_code
JOIN public.stores s ON s.chain_id = c.id AND s.code::text = st.store_code
WHERE st.town_slug = $1 ...
```

Diagnosis: **(a) the SQL projected only `public.stores` columns** for
address/city/zipcode/store_type, while the `cjena.store_town` mapping row it
already joins carries the real values. The serializer does not drop anything
(no serializer filtering — rows are returned as fetched). The sibling
`GET /v2/basket/` query already uses `COALESCE(s.address, st.address)`;
`GET /v2/towns/{slug}/stores/` got the same column-by-column fallback in
#808 — but `GET /v2/stores/` never did.

## DB inspection (step 2, read-only cjena_ro @127.0.0.1:5432/cjena)

Evidence: `evidence/mueller-serve-896/live-db-probe.txt`.

- `public.stores` for Müller (the served source): `type=''` (empty string,
  all 95), `address`/`city`/`zipcode` NULL for all 95. The crawl that fed the
  live import (`crawl-root/data/2026-12-06/mueller/stores.csv`) carried them
  empty; the 2026-12-08 crawl archive carries `prodavaonica`+address+city but
  has not been re-imported into the live DB.
- `cjena.store_town` for Müller (the mapping the query joins): `address`
  95/95 non-null, `city` 95/95 non-null, `zipcode` 0/95 (genuinely absent),
  method `city`, coordinates present.
- `prodavaonica` for Müller exists nowhere in the live DB (0 rows); it is
  only in `upstream/enrichment/stores.csv` (95 rows) and the 2026-12-08 crawl.
- `cjena.store_town` has no `type` column, so no mapping-side source for the
  store type exists either.

Conclusion: the address/city drop is a **serving-SQL gap** (fixable in
`v2.py`); the `store_type='prodavaonica'` gap is a **data gap** (needs an
import/backfill — not writable from this lane).

## The fix (step 3 — `service/routers/v2.py` only, DB untouched)

In the `GET /v2/stores/` mapping query (`stores_by_town`):

1. `COALESCE(s.address, to_jsonb(st)->>'address') AS address` (and the same
   for `city`, `zipcode`) — column-by-column fallback to the mapping row the
   query already joins. `public.stores` stays authoritative where present, so
   **no existing row changes**; only the NULLs fill (the #808 pattern, same
   direction as the existing `/v2/basket/` COALESCE).
   - The `to_jsonb(st)->>col` form (not a bare `st.col`) is deliberate: the
     scratch-DB test doubles (e.g. `tests/test_radius_spatial.py`) create
     MINIMAL `cjena.store_town` mirrors without every column, and a bare
     reference to a missing column is a hard `UndefinedColumnError`
     (measured: it failed 2 seeded tests before this form was adopted).
     `to_jsonb(st)->>col` yields NULL for a missing column, so COALESCE falls
     through — identical behaviour on the full production schema. Verified
     identical results on the live DB with both forms.
2. `NULLIF(s.type, '') AS store_type` — the empty-string Müller type serves
   as `null` ("unknown"), the honest value per #562's documented treatment of
   the Müller rows, instead of a misleading `""`. Every non-empty type passes
   through byte-identical.

Not changed: the `cjena.store_town` table, the `v_store_town` view, any DB
data, `service/db/` (owned by geo-migration-177), the `GET /v2/towns/{slug}/
stores/` endpoint (issue #896 names `/v2/stores/`; see Follow-ups).

## Test + verification (step 4)

- `evidence/mueller-serve-896/test_mueller_serve_896.py` — 4 tests against a
  per-run scratch DB (#193 provisioner pattern, never the live DB):
  1. the #896 defect shape (public.stores `type=''` + NULL address/city,
     mapping row real) now serves the mapping address/city and a null
     (not `""`) store_type;
  2. zero-regression: where `public.stores` carries a real type + address
     they stay authoritative (byte-identical to pre-fix output);
  3. both-NULL row stays null honestly;
  4. the SQL projection text is pinned (COALESCE/NULLIF present).
- Result: `4 passed` — `evidence/mueller-serve-896/pytest-verification.txt`.
- Live-DB proof (read-only): the new projection run against
  `cjena`@127.0.0.1 returns `4983 | address=Murvica 1 | city=Zadar` for the
  exact issue repro store — `evidence/mueller-serve-896/live-db-probe.txt`.
- Regression checks: `tests/test_radius_spatial.py` + `tests/test_rowcap188.py`
  24 passed; the store/towns/basket/public test group 102 passed. The 2
  residual failures in `tests/test_v2_public.py`
  (`test_products_list_keyset_pagination`, `test_freshness_from_fold_runs`)
  are pre-existing `QueryCanceledError` statement_timeout flakes under
  concurrent DB load — they fail identically on the clean tree (verified via
  `git stash` + re-run) and touch `/v2/products/list/` + `/v2/freshness/`,
  never `/v2/stores/`. Full-suite run recorded in the PR check output.

## Follow-ups (reported, not made)

1. **DB backfill needed for `store_type='prodavaonica'`** (data change —
   owned by the import/ingestion lane, not this one): re-import the
   2026-12-08 crawl Müller `stores.csv` (or backfill `public.stores.type`
   from `upstream/enrichment/stores.csv`) so the 95 Müller rows carry
   `type='prodavaonica'` (+ address/city) in the live DB. After that backfill
   this lane's projection serves the real value automatically — no further
   serving change needed. Filed as bureksirovic-web/cjena-hr#941
   (data/finding/S3) — orchestrator assigns the import lane.
2. `GET /v2/towns/{slug}/stores/` still projects `s.type AS store_type`
   without the `NULLIF` and has the #808 address fallback but no type
   normalisation; after the backfill it serves `prodavaonica` too. Out of
   scope for #896 (the issue names `/v2/stores/`).
3. `zipcode` remains null for Müller everywhere (absent in enrichment,
   crawl and DB) — honest null until a data source provides it.

## Rules compliance

- Staging only; DB touched read-only via `cjena_ro` (no writes).
- `service/db/` untouched (geo-migration-177 lane).
- Owned files only: `service/routers/v2.py`,
  `evidence/mueller-serve-896/*`, this report.
- No client-facing prose added (no new user-visible strings).