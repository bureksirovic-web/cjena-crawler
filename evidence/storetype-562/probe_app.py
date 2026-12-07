"""E2E probe for cjena-hr#562: mounts the real v2 router (this worktree's
code, WITH the store_type addition) against the SAME read-only live DB
(cjena, cjena_ro) that the deployed :8123 service uses. Run from the
worktree root with V2_DB_DSN set; serves on :8201 — :8123 is never
restarted or touched (same pattern as evidence/v2-search-251/probe_app.py)."""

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
