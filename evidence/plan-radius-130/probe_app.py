"""E2E probe for plan-radius-130: mounts the real v2 router, read-only live DB."""

import os
from service.config import settings

settings.v2_db_dsn = os.environ["V2_DB_DSN"]
settings.db_dsn = os.environ["V2_DB_DSN"]
settings.skip_create_tables = True
settings.v2_rate_limit_per_min = 100_000
settings._v2_db = None

import service.main as main  # noqa: E402 - settings must be patched before import

main.v2_db = settings.get_v2_db()
app = main.app
