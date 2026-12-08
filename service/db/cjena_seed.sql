-- cjena_seed.sql — deterministic fixture seed for the CI test databases
-- (issues #41/#42: the DB-backed tests must RUN AND PASS on CI, fail-closed,
-- with no silent skips). Loaded by .github/workflows/ci.yml into
-- cjena_api_test AND cjena (the live-DB stand-in the search tests derive
-- from the test DSN). Identical content in both databases.
--
-- Public-repo safe: every row is synthetic fixture data; no real store
-- data, no secrets, no key-shaped strings.
--
-- Fixture responsibilities (pinned by the test suite):
--   * milk  EAN 3858001000003, lidl chain_product name 'punomastno mlijeko':
--       - trigram band: similarity('mljeko', expr) in [0.15, 0.3) and
--         similarity('mlijeko', expr) >= 0.3 (test_search_trgm.py);
--       - the ONLY product whose Zagreb town-min differs from its national
--         min (1.39 in Zagreb vs 1.19 in Virovitica) => `seeded` fixture's
--         "differing" product (test_v2_public.py);
--       - priced at ALL 12 mapped lidl-Zagreb stores (basket e1) and at the
--         mapped lidl store in Virovitica (relevance criterion 1).
--   * kruh  EAN 3858001000010: the ONLY EAN with anchor_price rows, all
--       dated, lidl-only => deterministic `anchor_ean` (issue #83 filter);
--       priced at only 5 of the 12 lidl-Zagreb stores => basket e2 with
--       strictly fewer stores (test_api_basket.py); carries the only
--       multi-row price group (L1 at 2026-12-05 + 2026-12-06) required by
--       test_avail_unavailable.py::test_db_latest_row_wins_equivalence.
--   * demo  EAN 3858881320017 (two konzum chain_products rows,
--       'TOST 500 g ZP KLARA' + 'TOAST 500 g ZP KLARA'): whole-word "tost",
--       "toast" and "klara" coverage for the v1 search acceptance tests
--       (test_search_recall_226.py).
--   * secer/sir/sabun/sok + jaja/ulje/sol names: LIKE-branch coverage for
--       the issue/regression queries in test_search_trgm.py.
--   * sol: latest rows available FALSE (test_avail_unavailable.py scenario).
--   * store_town: Zagreb strictly largest mapped town (51 rows; rowcap188
--       pagination needs > 50 raw rows and > 10 joined rows); boso unmapped
--       from Zagreb with geocoded stores <= 50 km (stores_radius_181 AC1);
--       Virovitica mapped (lidl + konzum); Varaždin mapped + geocoded
--       (test_town_filter.py radius tests).
--   * towns: four storeless towns with coords (apsevci, arapovac, begluci,
--       gornji-bogicevci) + geocoded ring stores and priced EANs inside the
--       rings (test_plan_radius_130.py); begluci's only ring store is
--       > 15 km out => radius widening to 30 km; orahovica has NO coords and
--       no mapping rows (stores_radius_181 AC3, incl. radius_km -> 422).
--   * chain_stats + chain_prices at 2026-12-06 for every chain and every
--       priced chain_product (v1 search EXISTS gate, national history).
--   * fold_runs: all six chains verdict 'folded' at 2026-12-06
--       (test_freshness_from_fold_runs.py).
--   * price_spans mirror public.prices exactly (open span per latest row,
--       closed spans for superseded rows) so town history (spans-based)
--       equals the independent public.prices computation.
--   * compute_chain_weekly('2026-11-30') materialised for the national
--       weekly history assertions.
--
-- Idempotent: TRUNCATE ... RESTART IDENTITY first, then insert.
-- Run AFTER service/db/psql.sql and service/db/cjena_schema.sql.

BEGIN;

TRUNCATE
    cjena.chain_daily, cjena.chain_weekly, cjena.fold_runs, cjena.ingest_runs,
    cjena.price_spans, cjena.store_town, cjena.towns,
    public.prices, public.chain_prices, public.chain_stats,
    public.chain_products, public.stores, public.products, public.chains,
    public.users
RESTART IDENTITY CASCADE;

-- chains (SERIAL ids; never pin ids — fold_visibility inserts more chains)
INSERT INTO public.chains (code) VALUES
    ('lidl'), ('konzum'), ('ntl'), ('studenac'), ('tommy'), ('boso');

-- stores (earth_point GENERATED from lat/lon; every store geocoded)
INSERT INTO public.stores (chain_id, code, city, zipcode, lat, lon)
SELECT c.id, v.code, v.city, v.zipcode, v.lat, v.lon
FROM (VALUES
    ('lidl', 'L1', 45.8115, 15.9594, 'Zagreb', '10000'),
    ('lidl', 'L2', 45.8255, 15.9639, 'Zagreb', '10000'),
    ('lidl', 'L3', 45.801, 15.9684, 'Zagreb', '10000'),
    ('lidl', 'L4', 45.815, 15.9729, 'Zagreb', '10000'),
    ('lidl', 'L5', 45.829, 15.9774, 'Zagreb', '10000'),
    ('lidl', 'L6', 45.8045, 15.9819, 'Zagreb', '10000'),
    ('lidl', 'L7', 45.8185, 15.9864, 'Zagreb', '10000'),
    ('lidl', 'L8', 45.8325, 15.9909, 'Zagreb', '10000'),
    ('lidl', 'L9', 45.808, 15.9954, 'Zagreb', '10000'),
    ('lidl', 'L10', 45.822, 15.9999, 'Zagreb', '10000'),
    ('lidl', 'L11', 45.7975, 16.0044, 'Zagreb', '10000'),
    ('lidl', 'L12', 45.8115, 16.0089, 'Zagreb', '10000'),
    ('lidl', 'L13', 45.555, 17.383, 'Virovitica', '33000'),
    ('lidl', 'L14', 45.89, 17.37, 'Apsevci', '42220'),
    ('lidl', 'L15', 45.71, 17.46, 'Arapovac', '10370'),
    ('lidl', 'L16', 45.715, 17.465, 'Arapovac', '10370'),
    ('lidl', 'L17', 45.695, 17.445, 'Arapovac', '10370'),
    ('lidl', 'L18', 45.955, 16.905, 'Gornji Bogicevci', '10370'),
    ('lidl', 'L19', 45.6, 16.91, 'Begluci', '10360'),
    ('lidl', 'L20', 46.31, 16.34, 'Varaždin', '42000'),
    ('konzum', 'K1', 45.8255, 15.9999, 'Zagreb', '10000'),
    ('konzum', 'K2', 45.801, 16.0044, 'Zagreb', '10000'),
    ('konzum', 'K3', 45.815, 16.0089, 'Zagreb', '10000'),
    ('konzum', 'K4', 45.829, 15.9549, 'Zagreb', '10000'),
    ('konzum', 'K5', 45.8045, 15.9594, 'Zagreb', '10000'),
    ('konzum', 'K6', 45.8185, 15.9639, 'Zagreb', '10000'),
    ('konzum', 'K7', 45.8325, 15.9684, 'Zagreb', '10000'),
    ('konzum', 'K8', 45.808, 15.9729, 'Zagreb', '10000'),
    ('konzum', 'K9', 45.822, 15.9774, 'Zagreb', '10000'),
    ('konzum', 'K10', 45.7975, 15.9819, 'Zagreb', '10000'),
    ('konzum', 'K11', 45.8115, 15.9864, 'Zagreb', '10000'),
    ('konzum', 'K12', 45.8255, 15.9909, 'Zagreb', '10000'),
    ('konzum', 'K13', 45.801, 15.9954, 'Zagreb', '10000'),
    ('konzum', 'K14', 45.815, 15.9999, 'Zagreb', '10000'),
    ('konzum', 'K15', 45.829, 16.0044, 'Zagreb', '10000'),
    ('konzum', 'K16', 45.8045, 16.0089, 'Zagreb', '10000'),
    ('konzum', 'K17', 45.8185, 15.9549, 'Zagreb', '10000'),
    ('konzum', 'K18', 45.8325, 15.9594, 'Zagreb', '10000'),
    ('konzum', 'K19', 45.808, 15.9639, 'Zagreb', '10000'),
    ('konzum', 'K20', 45.822, 15.9684, 'Zagreb', '10000'),
    ('konzum', 'K21', 45.553, 17.38, 'Virovitica', '33000'),
    ('ntl', 'N1', 45.801, 15.9819, 'Zagreb', '10000'),
    ('ntl', 'N2', 45.815, 15.9864, 'Zagreb', '10000'),
    ('ntl', 'N3', 45.829, 15.9909, 'Zagreb', '10000'),
    ('ntl', 'N4', 45.8045, 15.9954, 'Zagreb', '10000'),
    ('ntl', 'N5', 45.8185, 15.9999, 'Zagreb', '10000'),
    ('ntl', 'N6', 45.8325, 16.0044, 'Zagreb', '10000'),
    ('ntl', 'N7', 45.808, 16.0089, 'Zagreb', '10000'),
    ('ntl', 'N8', 45.822, 15.9549, 'Zagreb', '10000'),
    ('ntl', 'N9', 45.7975, 15.9594, 'Zagreb', '10000'),
    ('ntl', 'N10', 45.8115, 15.9639, 'Zagreb', '10000'),
    ('tommy', 'T1', 45.815, 15.9639, 'Zagreb', '10000'),
    ('tommy', 'T2', 45.829, 15.9684, 'Zagreb', '10000'),
    ('tommy', 'T3', 45.8045, 15.9729, 'Zagreb', '10000'),
    ('tommy', 'T4', 45.8185, 15.9774, 'Zagreb', '10000'),
    ('tommy', 'T5', 45.8325, 15.9819, 'Zagreb', '10000'),
    ('studenac', 'S1', 45.829, 16.0044, 'Zagreb', '10000'),
    ('studenac', 'S2', 45.8045, 16.0089, 'Zagreb', '10000'),
    ('studenac', 'S3', 45.8185, 15.9549, 'Zagreb', '10000'),
    ('studenac', 'S4', 45.8325, 15.9594, 'Zagreb', '10000'),
    ('boso', 'BO1', 45.85, 16.05, 'Zagreb', '10000'),
    ('boso', 'BO2', 45.78, 15.9, 'Zagreb', '10000')
) AS v(chain_code, code, lat, lon, city, zipcode)
JOIN public.chains c ON c.code = v.chain_code;

-- products (EAN-13 check digits valid; synthetic)
INSERT INTO public.products (ean, name, quantity, unit) VALUES
    ('3858001000003', 'Punomastno mlijeko', 1.0, 'L'),
    ('3858001000010', 'Kruh', 1.0, 'kg'),
    ('3858001000027', 'Jaja', 12.0, 'kom'),
    ('3858001000034', 'Ulje', 1.0, 'L'),
    ('3858001000041', 'Sol', 1.0, 'kg'),
    ('3858001000058', 'Šećer', 1.0, 'kg'),
    ('3858001000065', 'Sir', 0.5, 'kg'),
    ('3858001000072', 'Sabun', 1.0, 'kom'),
    ('3858001000089', 'Sok', 1.5, 'L'),
    ('3858881320017', 'Tost', 0.5, 'kg'),
    -- Filler products so keyset pagination has a second page (the
    -- test_products_list_keyset_pagination walk needs total > one page).
    -- Pure products rows on purpose: no chain_products/prices, so the
    -- search, basket and price fixtures above are untouched.
    ('3858001000102', 'Kava', 0.5, 'kg'),
    ('3858001000119', 'Čaj', 0.25, 'kg'),
    ('3858001000126', 'Voda', 1.5, 'L'),
    ('3858001000133', 'Toaletni papir', 8.0, 'kom'),
    ('3858001000140', 'Deterđent za veš', 1.0, 'L');

-- chain_products. The milk row's name is the trigram-band instrument:
-- similarity('mljeko', lower(unaccent(name || ' ' || coalesce(brand,''))))
-- must land in [0.15, 0.3) and similarity('mlijeko', ...) >= 0.3.
INSERT INTO public.chain_products (chain_id, product_id, code, brand, name, category, unit, quantity)
SELECT c.id, pr.id, v.code, v.brand, v.name, v.category, v.unit, v.quantity
FROM (VALUES
    ('lidl', 'L1001', '3858001000003', NULL, 'punomastno mlijeko', 'Mliječni proizvodi', 'L', '1'),
    ('lidl', 'L1002', '3858001000010', NULL, 'kruh', 'Bread', 'kg', '1'),
    ('lidl', 'L1003', '3858001000027', NULL, 'jaja', 'Mliječni proizvodi', 'kom', '12'),
    ('lidl', 'L1004', '3858001000034', NULL, 'ulje', 'Ulja', 'L', '1'),
    ('lidl', 'L1005', '3858001000041', NULL, 'sol', 'Prehrambeni proizvodi', 'kg', '1'),
    ('konzum', 'K2001', '3858001000058', NULL, 'Šećer', 'Prehrambeni proizvodi', 'kg', '1'),
    ('konzum', 'K2002', '3858001000065', NULL, 'Sir', 'Mliječni proizvodi', 'kg', '0.5'),
    ('konzum', 'K2003', '3858001000072', NULL, 'Sabun', 'Ostalo', 'kom', '1'),
    ('konzum', 'K2004', '3858001000089', NULL, 'Sok', 'Pića', 'L', '1.5'),
    ('konzum', 'K2005', '3858881320017', NULL, 'TOST 500 g ZP KLARA', 'Prehrambeni proizvodi', 'kg', '0.5'),
    ('konzum', 'K2006', '3858881320017', NULL, 'TOAST 500 g ZP KLARA', 'Prehrambeni proizvodi', 'kg', '0.5')
) AS v(chain_code, code, ean, brand, name, category, unit, quantity)
JOIN public.chains c ON c.code = v.chain_code
JOIN public.products pr ON pr.ean = v.ean;

-- prices. Every price_date <= 2026-12-06 (rig date 2026-12-08; the
-- CURRENT_DATE-dependent tests must see all of them).
INSERT INTO public.prices
    (chain_product_id, store_id, price_date, regular_price, special_price,
     available, anchor_price, anchor_price_date)
SELECT cp.id, s.id, v.price_date, v.regular, v.special, v.available,
       v.anchor_price, v.anchor_date
FROM (VALUES
    ('L1001', 'L1', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L2', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L3', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L4', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L5', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L6', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L7', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L8', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L9', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L10', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L11', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L12', DATE '2026-12-06', 1.39, NULL, TRUE, NULL, NULL),
    ('L1001', 'L13', DATE '2026-12-06', 1.19, NULL, TRUE, NULL, NULL),
    ('L1002', 'L1', DATE '2026-12-06', 1.59, 1.39, TRUE, 1.99, DATE '2026-12-06'),
    ('L1002', 'L2', DATE '2026-12-06', 1.59, 1.39, TRUE, 1.99, DATE '2026-12-06'),
    ('L1002', 'L3', DATE '2026-12-06', 1.59, 1.39, TRUE, 1.99, DATE '2026-12-06'),
    ('L1002', 'L4', DATE '2026-12-06', 1.59, 1.39, TRUE, NULL, NULL),
    ('L1002', 'L5', DATE '2026-12-06', 1.59, 1.39, TRUE, NULL, NULL),
    ('L1002', 'L14', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L15', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L16', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L17', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L18', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L19', DATE '2026-12-06', 1.59, NULL, TRUE, NULL, NULL),
    ('L1002', 'L1', DATE '2026-12-05', 1.49, NULL, TRUE, NULL, NULL),
    ('L1003', 'L6', DATE '2026-12-06', 3.50, NULL, TRUE, NULL, NULL),
    ('L1004', 'L6', DATE '2026-12-06', 2.99, NULL, TRUE, NULL, NULL),
    ('L1003', 'L7', DATE '2026-12-06', 3.50, NULL, TRUE, NULL, NULL),
    ('L1004', 'L7', DATE '2026-12-06', 2.99, NULL, TRUE, NULL, NULL),
    ('L1003', 'L8', DATE '2026-12-06', 3.50, NULL, TRUE, NULL, NULL),
    ('L1004', 'L8', DATE '2026-12-06', 2.99, NULL, TRUE, NULL, NULL),
    ('L1005', 'L4', DATE '2026-12-06', 0.79, NULL, FALSE, NULL, NULL),
    ('L1005', 'L5', DATE '2026-12-06', 0.79, NULL, FALSE, NULL, NULL),
    ('K2001', 'K1', DATE '2026-12-06', 1.79, NULL, TRUE, NULL, NULL),
    ('K2003', 'K1', DATE '2026-12-06', 1.29, NULL, TRUE, NULL, NULL),
    ('K2001', 'K2', DATE '2026-12-06', 1.79, NULL, TRUE, NULL, NULL),
    ('K2003', 'K2', DATE '2026-12-06', 1.29, NULL, TRUE, NULL, NULL),
    ('K2002', 'K3', DATE '2026-12-06', 2.49, NULL, TRUE, NULL, NULL),
    ('K2004', 'K3', DATE '2026-12-06', 1.19, NULL, TRUE, NULL, NULL),
    ('K2002', 'K4', DATE '2026-12-06', 2.49, NULL, TRUE, NULL, NULL),
    ('K2004', 'K4', DATE '2026-12-06', 1.19, NULL, TRUE, NULL, NULL),
    ('K2005', 'K5', DATE '2026-12-06', 2.49, NULL, TRUE, NULL, NULL),
    ('K2005', 'K6', DATE '2026-12-06', 2.49, NULL, TRUE, NULL, NULL)
) AS v(cp_code, store_code, price_date, regular, special, available, anchor_price, anchor_date)
JOIN public.chain_products cp ON cp.code = v.cp_code
JOIN public.stores s ON s.code = v.store_code
    AND s.chain_id = cp.chain_id;

-- chain_stats: one row per chain at 2026-12-06 (the v1 search chains_dates
-- CTE resolves every chain's latest stats date to this day).
INSERT INTO public.chain_stats (chain_id, price_date, price_count, store_count)
SELECT c.id, DATE '2026-12-06', v.price_count, v.store_count
FROM (VALUES
    ('lidl', 33, 20),
    ('konzum', 10, 21),
    ('ntl', 0, 10),
    ('studenac', 0, 4),
    ('tommy', 0, 5),
    ('boso', 0, 2)
) AS v(chain_code, price_count, store_count)
JOIN public.chains c ON c.code = v.chain_code;

-- chain_prices at 2026-12-06 for every chain_product that has prices
-- (v1 search EXISTS gate) plus the second demo row (no prices rows, but the
-- v1 gate needs its chain_prices row too).
INSERT INTO public.chain_prices (chain_product_id, price_date, min_price, max_price, avg_price)
SELECT cp.id, DATE '2026-12-06', v.min_price, v.max_price, v.avg_price
FROM (VALUES
    ('L1001', 1.19, 1.39, 1.37),  -- milk: 12x1.39 Zagreb + 1x1.19 Virovitica
    ('L1002', 1.39, 1.59, 1.50),  -- kruh: 5x1.39 (special) + 6x1.59 rings
    ('L1003', 3.50, 3.50, 3.50),
    ('L1004', 2.99, 2.99, 2.99),
    ('L1005', 0.79, 0.79, 0.79),
    ('K2001', 1.79, 1.79, 1.79),
    ('K2002', 2.49, 2.49, 2.49),
    ('K2003', 1.29, 1.29, 1.29),
    ('K2004', 1.19, 1.19, 1.19),
    ('K2005', 2.49, 2.49, 2.49),
    ('K2006', 2.49, 2.49, 2.49)
) AS v(cp_code, min_price, max_price, avg_price)
JOIN public.chain_products cp ON cp.code = v.cp_code;

-- towns. name_norm is GENERATED. orahovica deliberately has NO coords and
-- NO mapping rows (stores_radius_181 AC3); the four storeless ring towns
-- have coords and zero mapping rows (AC2 + plan_radius_130).
INSERT INTO cjena.towns (slug, name, municipality, county, lat, lon, source) VALUES
    ('zagreb', 'Zagreb', 'Grad Zagreb', 'Grad Zagreb', 45.8150, 15.9819, 'fixture-seed'),
    ('varazdin', 'Varaždin', 'Grad Varaždin', 'Varaždinska županija', 46.3080, 16.3390, 'fixture-seed'),
    ('virovitica', 'Virovitica', 'Grad Virovitica', 'Virovitičko-podravska županija', 45.5544, 17.3820, 'fixture-seed'),
    ('apsevci', 'Apsevci', NULL, 'Varaždinska županija', 45.8875, 17.3650, 'fixture-seed'),
    ('arapovac', 'Arapovac', NULL, 'Zagrebačka županija', 45.7000, 17.4500, 'fixture-seed'),
    ('begluci', 'Begluci', NULL, 'Zagrebačka županija', 45.6000, 16.7000, 'fixture-seed'),
    ('gornji-bogicevci', 'Gornji Bogicevci', NULL, 'Zagrebačka županija', 45.9500, 16.9000, 'fixture-seed'),
    ('orahovica', 'Orahovica', NULL, 'Virovitičko-podravska županija', NULL, NULL, 'fixture-seed');

-- store_town: Zagreb strictly largest (51 rows), Virovitica 2, Varazdin 1.
-- boso is unmapped everywhere (AC1 chain filter); the ring stores are
-- unmapped (plan_radius / AC2 fallback).
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, city, zipcode, town_slug, town_name,
     method, confidence)
SELECT v.chain_code || ':' || v.store_code, v.chain_code, v.store_code,
       v.city, v.zipcode, v.town_slug, v.town_name, 'geocode', 0.900
FROM (VALUES
    ('lidl', 'L1', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L2', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L3', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L4', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L5', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L6', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L7', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L8', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L9', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L10', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L11', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L12', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K1', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K2', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K3', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K4', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K5', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K6', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K7', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K8', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K9', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K10', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K11', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K12', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K13', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K14', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K15', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K16', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K17', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K18', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K19', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('konzum', 'K20', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N1', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N2', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N3', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N4', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N5', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N6', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N7', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N8', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N9', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('ntl', 'N10', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('tommy', 'T1', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('tommy', 'T2', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('tommy', 'T3', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('tommy', 'T4', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('tommy', 'T5', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('studenac', 'S1', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('studenac', 'S2', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('studenac', 'S3', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('studenac', 'S4', 'Zagreb', '10000', 'zagreb', 'Zagreb'),
    ('lidl', 'L13', 'Virovitica', '33000', 'virovitica', 'Virovitica'),
    ('konzum', 'K21', 'Virovitica', '33000', 'virovitica', 'Virovitica'),
    ('lidl', 'L20', 'Varaždin', '42000', 'varazdin', 'Varaždin')
) AS v(chain_code, store_code, city, zipcode, town_slug, town_name)
ON CONFLICT DO NOTHING;

-- price_spans mirror public.prices: one OPEN span per latest row per
-- (chain_product, store); superseded rows get CLOSED spans (valid_to = the
-- next price date; the CHECK valid_to > valid_from forces a >= 2-day span).
-- The town-history endpoint expands these via cjena.spans_to_days, so they
-- must reproduce the public.prices computation for the data day exactly.
INSERT INTO cjena.price_spans
    (chain_product_id, store_id, chain_id, valid_from, valid_to,
     regular_price, special_price, unit_price, best_price_30, anchor_price,
     available, special_sale_type, anchor_price_date)
SELECT pr.chain_product_id, pr.store_id, cp.chain_id, pr.price_date,
       CASE WHEN pr.rn = pr.total THEN NULL ELSE pr.next_date END,
       pr.regular_price, pr.special_price, NULL, NULL, pr.anchor_price,
       pr.available, NULL, pr.anchor_price_date
FROM (
    SELECT p.chain_product_id, p.store_id, p.price_date, p.regular_price,
           p.special_price, p.anchor_price, p.anchor_price_date, p.available,
           row_number() OVER (
               PARTITION BY p.chain_product_id, p.store_id
               ORDER BY p.price_date ASC) AS rn,
           count(*) OVER (
               PARTITION BY p.chain_product_id, p.store_id) AS total,
           lead(p.price_date) OVER (
               PARTITION BY p.chain_product_id, p.store_id
               ORDER BY p.price_date ASC) AS next_date
    FROM public.prices p
) pr
JOIN public.chain_products cp ON cp.id = pr.chain_product_id;

-- fold_runs: every chain folded at 2026-12-06 (the data day). gate_reason
-- NULL => the freshness endpoint reports gate_verified true.
INSERT INTO cjena.fold_runs (chain_id, price_date, verdict, gate_reason)
SELECT c.id, DATE '2026-12-06', 'folded', NULL
FROM public.chains c;

-- Materialise the weekly rollup for the ISO week containing the data day
-- (2026-12-06 is a Sunday; the week starts Monday 2026-11-30). The national
-- history test asserts chain_weekly is non-empty for the fixture EAN.
SELECT cjena.compute_chain_weekly(DATE '2026-11-30');

COMMIT;
