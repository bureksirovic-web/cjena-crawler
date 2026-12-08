# Geocoder verification (issue #177 lane 2)

- timestamp (UTC): 2026-12-08T20:59:46Z
- service: http://127.0.0.1:8220 (self-hosted Nominatim 5.3.3)
- Croatia bbox: lat 42.4-46.6, lon 13.4-19.5
- **7/10 addresses geocoded inside the bbox**

| chain | address, city | lat | lon | quality | in bbox |
|---|---|---|---|---|---|
| 4 | Bartola Kašića 70, Osijek | — | — | — | MISS |
| 4 | Eugen Kumičića 51, Slavonski Brod | — | — | — | MISS |
| 4 | Kralja Zvonimira 128 A, Vinkovci | 45.30320 | 18.81194 | street | yes |
| 5 | Ulica Franje Glada 13, Prelog | 46.34363 | 16.61045 | street | yes |
| 5 | Ulica Benkovačke Bojne 1A, Benkovac | 44.02498 | 15.61726 | street | yes |
| 6 | Frana Galovica 11A, Krapina | 46.15251 | 15.87393 | street | yes |
| 6 | Augusta Senoe 12, Varaždin | 46.30986 | 16.33876 | street | yes |
| 6 | Alojzija Stepinca 8B, Zaprešić | 45.85398 | 15.80637 | street | yes |
| 6 | P.Preradovića 35, Đakovo | — | — | — | MISS |
| 6 | Sime Kurelica 28, Pazin | 45.24072 | 13.91514 | street | yes |
