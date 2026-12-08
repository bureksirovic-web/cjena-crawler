# HTTP probes against the running demo (:8123), read-only GETs — 2026-12-08

The demo process (uvicorn :8123, started 18:59:38 from
/home/tomi/Research/jobs/2026-12-06-cjena-hr/fork at HEAD 8eeb25a) was probed
with httpx (exact UTF-8 query encoding) and with curl.

## httpx probes (correctly encoded queries)

| q | status | n | slugs |
|---|--------|---|-------|
| ČEPIN | 200 | 2 | cepin, cepinski-martinci |
| ČEPINSK | 200 | 1 | cepinski-martinci |
| ČEP | 200 | 5 | cepelis, cepidlak, cepelovac, cepikuce, cepin |
| Č | 200 | 5 | cabraji, cabuna, cage, caginec, cancini |
| CEPIN | 200 | 2 | cepin, cepinski-martinci |
| Čepin | 200 | 2 | cepin, cepinski-martinci |
| ŠIBENIK | 200 | 4 | sibenik, sibenik-2, dubrava-kod-sibenika, radonic-sibenik |
| ĐAKOVO | 200 | 2 | djakovo, radakovo |
| Čepin␣ (trailing space) | 200 | **0** | — (dead-end) |
| cepin␣ (trailing space) | 200 | **0** | — (dead-end) |

=> Properly-encoded all-uppercase accented queries RESOLVE on the live demo.
   The whitespace-padded queries dead-end (the real server-side bug, #868
   "while there" item, same class as #820).

## The issue's literal repro strings are mis-encoded (client-side)

    $ curl -s "...?q=%C4%8CPIN&limit=3"      -> {"towns":[]}
    $ curl -s -G ... --data-urlencode "q=ČEPIN" -d limit=3
                                             -> cepin, cepinski-martinci

Request lines captured with `curl -sv`:

    > GET /v2/towns/?q=%C4%8CPIN&limit=3 HTTP/1.1     -> 0 results
    > GET /v2/towns/?q=%C4%8CEPIN&limit=3 HTTP/1.1    -> 2 results

`%C4%8CPIN` percent-decodes to **ČPIN** (U+010C + "PIN" — the E is missing;
no town contains "cpin", so 0 is the CORRECT answer). The issue's table
copied a truncated encoding. Likewise the comment's `%C8%8CA` contains
U+020C (LATIN CAPITAL LETTER O WITH DOUBLE GRAVE), not Č (U+010C = %C4%8C);
`POPOVAȌA` correctly folds to "popovaoa" and matches nothing.

## NFD (decomposed) input also folds

    SELECT cjena.f_unaccent(lower('C' || U&'\030C' || 'EPIN'))  ->  cepin

The unaccent rules file carries the combining marks (U+0301, U+030C), so
decomposed input folds identically.
