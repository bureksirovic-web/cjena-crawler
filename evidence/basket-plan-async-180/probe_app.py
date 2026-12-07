"""Minimal probe app for cjena-hr#180 evidence: the real v2 router on the
real read-only live DB, without the writer-pool lifespan of service.main.

Run (read-only credentials from the systemd credential store):

    pw=$(sudo systemd-creds decrypt /etc/cjena/ro-db-password.cred)
    enc=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1],safe=""))' "$pw")
    V2_DB_DSN="postgresql://cjena_ro:${enc}@127.0.0.1:5432/cjena" \
      PYTHONPATH=evidence/basket-plan-async-180 \
      uv run --frozen uvicorn probe_app:app --host 127.0.0.1 --port 8199
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI

import service.routers.v2 as v2mod
from service.config import settings
from service.db.ro import ReadOnlyDatabase


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = ReadOnlyDatabase(
        settings.v2_db_dsn,
        min_size=1,
        max_size=4,
    )
    await pool.connect()
    # Per-request resolution goes through settings.get_v2_db() (_v2db()),
    # which returns the cached _v2_db when set — seed it with our pool.
    settings._v2_db = pool
    yield
    await pool.close()


app = FastAPI(lifespan=lifespan)
app.include_router(v2mod.router, prefix="/v2")
