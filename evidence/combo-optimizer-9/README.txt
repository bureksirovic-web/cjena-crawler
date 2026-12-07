evidence/combo-optimizer-9 — exact commands used (run from the worktree root)

Demo-basket payload (both towns, 5 EANs qty 1 — the DEMO.md basket):
  {"town":"<town>","items":[{"ean":"3850108020656","qty":1},{"ean":"3858881320017","qty":1},{"ean":"3858882213011","qty":1},{"ean":"3859888155114","qty":1},{"ean":"9001414040522","qty":1}]}

BEFORE (live :8123, pre-change):
  curl -sL -X POST http://127.0.0.1:8123/v2/basket/plan/ -H 'content-type: application/json' \
    -d '{"town":"virovitica","items":[...]}' > evidence/combo-optimizer-9/before-virovitica.json
  (same for zagreb)

AFTER (live :8123, post-change — byte-identical to BEFORE):
  same curls > evidence/combo-optimizer-9/after-<town>-live.json

AFTER (worktree code via probe app, same read-only DB):
  pw=$(sudo -n systemd-creds decrypt /etc/cjena/ro-db-password.cred)
  enc=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$pw")
  V2_DB_DSN="postgresql://cjena_ro:${enc}@127.0.0.1:5432/cjena" \
    PYTHONPATH=evidence/basket-plan-async-180 \
    .venv/bin/uvicorn probe_app:app --host 127.0.0.1 --port 8199 &
  curl -sL -X POST http://127.0.0.1:8199/v2/basket/plan/ ... > evidence/combo-optimizer-9/after-<town>-probe.json
  (probe_app.py is the prior lane's evidence file, reused unmodified)

Comparisons:
  cmp evidence/combo-optimizer-9/before-virovitica.json evidence/combo-optimizer-9/after-virovitica-live.json
  cmp evidence/combo-optimizer-9/before-zagreb.json     evidence/combo-optimizer-9/after-zagreb-live.json
  cmp evidence/combo-optimizer-9/after-virovitica-probe.json evidence/combo-optimizer-9/after-virovitica-live.json
  cmp evidence/combo-optimizer-9/after-zagreb-probe.json     evidence/combo-optimizer-9/after-zagreb-live.json
All four cmp pass (byte-identical).

Note: before-*.json originally captured with -w trailer; the trailer line
("HTTP:200 TIME:...") was stripped before the cmp so only response bodies
are compared.

Tests:
  .venv/bin/python -m pytest tests/test_basket_opt_multi.py -q
  .venv/bin/python -m pytest tests/ -q
  .venv/bin/ruff check && .venv/bin/ruff format --check && .venv/bin/ty check