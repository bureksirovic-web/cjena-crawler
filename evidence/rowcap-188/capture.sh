#!/bin/bash
# Capture demo-town responses from a given base URL for before/after diff.
# Usage: capture.sh <outdir> <base_url>
set -u
OUT="$1"; BASE="$2"; mkdir -p "$OUT"
cap() { # cap <name> <method> <path> [json-body]
  local name="$1" method="$2" path="$3" body="${4:-}"
  local args=(-s -m 30 -o "$OUT/$name.json" -w "%{http_code} %{time_total}" -X "$method" "$BASE$path")
  [ -n "$body" ] && args+=(-H 'content-type: application/json' -d "$body")
  local meta; meta=$(curl "${args[@]}")
  echo "$name: HTTP $meta ($(wc -c < "$OUT/$name.json") bytes)"
}
cap stores-virovitica GET "/v2/stores/?town=virovitica"
cap stores-zagreb GET "/v2/stores/?town=zagreb"
cap towns-zagreb-stores GET "/v2/towns/zagreb/stores/"
cap towns-virovitica-stores GET "/v2/towns/virovitica/stores/"
cap search-mlijeko-virovitica GET "/v2/search/?q=mlijeko&town=virovitica"
cap search-mlijeko-zagreb GET "/v2/search/?q=mlijeko&town=zagreb"
cap search-kruh-virovitica GET "/v2/search/?q=kruh&town=virovitica"
cap basketplan-virovitica POST "/v2/basket/plan/" '{"town":"virovitica","items":[{"ean":"3850108020656","qty":1},{"ean":"3858881320017","qty":1},{"ean":"3858882213011","qty":1},{"ean":"3859888155114","qty":1},{"ean":"9001414040522","qty":1}]}'
cap basketplan-zagreb POST "/v2/basket/plan/" '{"town":"zagreb","items":[{"ean":"3850108020656","qty":1},{"ean":"3858881320017","qty":1},{"ean":"4750456005079","qty":1}]}'
cap product-milk GET "/v2/products/3850108020656/"
cap product-egg GET "/v2/products/4750456005079/"
