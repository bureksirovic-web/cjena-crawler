"""Registration endpoint — the project's FIRST unauthenticated WRITE surface.

Design constraints (issues #66/#67; auth-threat-report §4.1/§4.2; basket-plan
D1/D2):

- **Display name only.** No password, no email, no OAuth. Contact data
  (email/phone) is a GDPR surface awaiting the owner's decision on issue
  #68; the safe default built here is name + town only, and town stays
  client-side (plan D3). Adding contact data later is a small extension
  (one column + one form field + a retention decision), not a rebuild.
- **Server-generated CSPRNG api_key.** ``secrets.token_urlsafe(32)`` = 256
  bits, fits the schema's ``VARCHAR(64)``; never sequential, never derived
  from name/town/time (#67). The key is returned ONCE, in the creating
  response, and is never logged: log lines carry a SHA-256 hash prefix
  (first 8 hex chars) instead (#67, auth-threat-report §5).
- **Bounded writes (#67).** The endpoint reuses the existing v2 per-IP
  sliding-window rate limiter (imported from service.routers.v2 — the same
  instance guarding every /v2 route), and ``name`` is capped at the
  schema's own VARCHAR(255) bound.
- **Fail-closed DB path (#66/#54 pattern).** Writes go through
  RegisterDatabase (service/db/reg.py): INSERT-only pool, ``cjena_reg``
  role, post-connect ``current_user`` guard, and NO fallback to the writer
  ``DB_DSN`` — an unconfigured registration answers 503 naming REG_DB_DSN.
- **Header-only key posture kept.** The response carries the key; clients
  send it as an Authorization bearer header. Nothing here accepts or echoes
  a key from a query parameter.
"""

from __future__ import annotations

import hashlib
import logging
import secrets

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from service.config import settings
from service.db.reg import RegisterDatabase
from service.routers.v2 import enforce_rate_limit  # reuse the v2 limiter (#67)

logger = logging.getLogger("service.register")

# The schema's own bound: users.name VARCHAR(255) (upstream psql.sql).
# #67: "cap name length at the schema's 255" — the column is the contract.
MAX_NAME_LEN = 255

router = APIRouter(
    tags=["Registration (Cjena.hr)"],
    # Same per-IP limiter instance as every /v2 route (#67 "reuse the
    # existing v2 limiter"): registration spam also consumes the read
    # budget, and read spam also consumes the registration budget.
    dependencies=[Depends(enforce_rate_limit)],
)


class RegisterRequest(BaseModel):
    """Name only. No email/phone fields until the owner decides #68."""

    name: str = Field(min_length=1, max_length=MAX_NAME_LEN)


class RegisterResponse(BaseModel):
    id: int
    name: str
    # Returned ONCE, in the creating response. Clients store it and send it
    # as an Authorization bearer header only — never a query parameter.
    api_key: str
    created_at: str


def generate_api_key() -> str:
    """CSPRNG key: 32 random bytes, urlsafe-encoded (43 chars, 256 bits).

    Separated from the handler so tests can exercise the generation path
    directly (uniqueness, entropy, non-derivability from name/town/time).
    """
    return secrets.token_urlsafe(32)


def key_log_prefix(api_key: str) -> str:
    """Hash prefix for log lines — the key itself never reaches a log (#67)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:8]


@router.post(
    "/users/",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a display name; returns a one-time api_key (Cjena.hr)",
)
async def register_user(payload: RegisterRequest) -> RegisterResponse:
    name = payload.name.strip()
    if not name:
        # min_length=1 lets a whitespace-only string through pydantic; the
        # stored name must not be blank. 422, same class as the length bound.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="name must not be blank",
        )
    # Defensive re-check: strip() can only shorten, so this is unreachable
    # while pydantic's max_length holds — kept so the bound is visible at
    # the point of use and survives any future relaxation of the model.
    if len(name) > MAX_NAME_LEN:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"name must be at most {MAX_NAME_LEN} characters",
        )

    if not settings.reg_db_dsn.strip():
        # Fail closed, naming the variable — the #54/#66 pattern. Never
        # reaches for db_dsn/DB_DSN: that would put the writer credential
        # behind a public form.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Registration is not configured: REG_DB_DSN is not set. "
                "The endpoint never falls back to the writer DB_DSN "
                "(issue #66). Set REG_DB_DSN to a cjena_reg DSN."
            ),
        )

    db: RegisterDatabase = settings.get_reg_db()
    try:
        await db.connect()
    except RuntimeError as exc:
        # Empty/writer-role/mismatched-role DSN or a failed current_user
        # guard: fail closed with the configured error, which names the
        # variable or role.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc

    api_key = generate_api_key()
    try:
        row = await db.insert_user(name, api_key)
    except asyncpg.exceptions.UniqueViolationError:
        # The UNIQUE constraint on api_key is the schema's backstop; a
        # collision is ~2^-256 per pair, but retry once with a fresh key
        # rather than surfacing a 500 for bad luck.
        api_key = generate_api_key()
        try:
            row = await db.insert_user(name, api_key)
        except asyncpg.exceptions.UniqueViolationError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Registration failed on a repeated key; retry.",
            ) from exc

    # Log the hash prefix and the user id — NEVER the key (#67,
    # auth-threat-report §5). A log file is world-readable to anything
    # with host access; the key is a bearer credential.
    logger.info(
        "registered user_id=%s name_len=%d key_sha256_8=%s",
        row["id"],
        len(name),
        key_log_prefix(api_key),
    )

    return RegisterResponse(
        id=row["id"],
        name=name,
        api_key=api_key,
        created_at=row["created_at"],
    )
