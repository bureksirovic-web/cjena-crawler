# Ljekarna Kremić (#446) — address reconciliation and geocoding evidence

Captured 2026-12-12 by lane impl-446-kremic. The DECISION on #446 requires
the Posedarje house-number conflict and the Privlaka street-type variant to
be recorded here, and the census address (13A) to be geocoded.

## Census records (pharmacies-20261211/pharmacies.csv — authority on outlet identity)

| Outlet | Census address | Census coords | Source |
|---|---|---|---|
| Nin | Ulica Jurja Barakovića 5, 23232 Nin | 44.237603 / 15.180444 | hzzo2023; OSM a928350200 |
| Posedarje | Ante Starčevića 13A, 23242 Posedarje | (none) | hzzo2023 |
| Privlaka | Mustaća ulica 4, 23233 Privlaka | 44.261190 / 15.120431 | hzzo2023; OSM n2168926639 |
| Zadar (sjedište — NO store row) | V.Novaka 6, 23000 Zadar | (none) | hzzo2023 |

## Publisher page (ljekarna-kremic.hr/ljekarna_kremic.html — geocoding aid, not identity)

- Ljekarnička jedinica I Nin, Jurja Barakovića 5, 23232 Nin, tel: 023 264 491
- Ljekarnička jedinica II Posedarje, Ante Starčevića 3, 23242 Posedarje, tel: 023 266 555
- Ljekarna podružnica Privlaka, Put Mustaća 4, 23233 Privlaka, tel: 023 366 643

Publisher variants recorded per the DECISION:
- Posedarje: publisher says house number **3**; census says **13A**. Same
  street. No OSM node, no census coords. Census is the authority: the store
  row carries 13A; the publisher variant 3 is recorded here only. No second
  store was invented from the variant.
- Privlaka: publisher says "Put Mustaća 4"; census says "Mustaća ulica 4".
  Same street (Mustaća), street-type variant. Census address and census
  coordinates are used; the variant is recorded here only.
- Nin: census "Ulica Jurja Barakovića 5" == publisher "Jurja Barakovića 5".
  Match; census coordinates used (DECISION: USE THESE).

## Posedarje geocoding (the DECISION's blocked item)

Geocoded with the repo's self-hosted Nominatim client
(crawler/store/geocoder_client.py, 127.0.0.1:8220) and cross-checked against
public Nominatim (two polite requests, ≥1 s apart, descriptive UA):

- Query "Ante Starčevića 13A, 23242 Posedarje" (self-hosted, city hint
  Posedarje) → lat 44.2122289, lon 15.4732364, quality=street,
  display_name "Ulica Ante Starčevića, Gajine, Posedarje, Općina Posedarje,
  Zadarska županija, 23242, Hrvatska".
- Public Nominatim, same query → identical lat/lon 44.2122289 / 15.4732364
  (type=tertiary, same display name). The two sources agree.
- Sanity: the Posedarje settlement centroid is 44.2120856 / 15.4632179 and
  the Gajine hamlet is 44.2067674 / 15.4664806 (public Nominatim); the
  geocoded street point is ~1 km from the settlement centre — plausible for
  a street-level result in a small coastal village. No house-number-level
  match exists in either source; the coordinate is recorded at street level
  (geo quality "street"), never as an exact pin.

## Store rows written (enrichment/stores.csv, ids above the reserved range)

Main max id was 10680 at implement time; open PR #505 (ljekarna_sb) reserves
10681–10690, so kremic was allocated consecutively above it per the DECISION:

- 10691,kremic,nin,pharmacy,Ulica Jurja Barakovića 5,Nin,23232,44.237603,15.180444,+38523264491
- 10692,kremic,posedarje,pharmacy,Ante Starčevića 13A,Posedarje,23242,44.2122289,15.4732364,+38523266555
- 10693,kremic,privlaka,pharmacy,Mustaća ulica 4,Privlaka,23233,44.261190,15.120431,+38523366643

Phones are the publisher's, in E.164 form (the file convention).