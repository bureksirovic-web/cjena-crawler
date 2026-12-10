"""Registration endpoint — the project's FIRST unauthenticated WRITE surface.

Design constraints (issues #66/#67; auth-threat-report §4.1/§4.2; basket-plan
D1/D2):

- **Display name + OPTIONAL contact details.** Name stays required. Email
  and phone are optional (owner decision, issue #68 comment 7471803187:
  "registration collects CONTACT DETAILS, not just name+town" — the minimal
  set the owner approved is optional email + optional phone; town stays
  client-side per plan D3). Both fields are bounded, format-validated, and
  stored verbatim (stripped) in the columns the #68 migration adds
  (users.email VARCHAR(320), users.phone VARCHAR(32)); a pre-migration
  schema still accepts name-only registrations (backwards compatible —
  service/db/reg.py drops the contact details with a warning, never errors).
  Retention: forever (owner decision, issue #21 comment 7471803458); the
  GDPR surface is documented in reg-contacts-report.md.
- **Server-generated CSPRNG api_key.** ``secrets.token_urlsafe(32)`` = 256
  bits, fits the schema's ``VARCHAR(64)``; never sequential, never derived
  from name/town/time (#67). The key is returned ONCE, in the creating
  response, and is never logged: log lines carry a SHA-256 hash prefix
  (first 8 hex chars) instead (#67, auth-threat-report §5).
- **Bounded writes (#67/#605/#83).** The endpoint reuses the existing v2
  per-IP sliding-window rate limiter (imported from service.routers.v2 —
  the same instance guarding every /v2 route) AND adds a five-per-hour
  per-IP registration budget; both are accounted for only after body
  validation passes (#132: 422s do not consume the budget), and ``name``
  is capped at the
  schema's own VARCHAR(255) bound; ``email`` at 320 (RFC 5321) and
  ``phone`` at 32 (the migration's own column bound).
- **PII discipline in logs (#66/#67 allowances).** Log lines carry lengths
  and boolean flags only — never name, email, phone, or the key. Error
  details name the RULE ("email is not a valid address"), never the
  submitted value; the response may echo the contact details back to the
  same client that submitted them (same channel, same bytes), but nothing
  else may see them.
- **Fail-closed DB path (#66/#54 pattern).** Writes go through
  RegisterDatabase (service/db/reg.py): INSERT-only pool, ``cjena_reg``
  role, post-connect ``current_user`` guard, and NO fallback to the writer
  ``DB_DSN``. Registration errors return a generic 503; the failure
  details (exception type, SQLSTATE, message) are logged server-side
  only — never in the public JSON (#614).
- **Header-only key posture kept.** The response carries the key; clients
  send it as an Authorization bearer header. Nothing here accepts or echoes
  a key from a query parameter.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets

import asyncpg
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from service.config import settings
from service.ratelimit import SlidingWindowRateLimiter
from service.routers.v2 import check_rate_limit, enforce_rate_limit

logger = logging.getLogger("service.register")
# Bounded key map with eviction (PR #83 review): when the map is full the
# coldest key is dropped, never the NEW key rejected — a full map must not
# lock out fresh registrants for the hour-long window.
_registration_limiter = SlidingWindowRateLimiter(max_requests=5, window_seconds=3600)
_UNAVAILABLE = "Registration is temporarily unavailable."


async def enforce_registration_rate_limit(request: Request) -> None:
    check_rate_limit(request, _registration_limiter)


# The schema's own bound: users.name VARCHAR(255) (upstream psql.sql).
# #67: "cap name length at the schema's 255" — the column is the contract.
MAX_NAME_LEN = 255
# #68 bounds: email at RFC 5321's path limit, phone at the migration's
# own VARCHAR(32). Both are storage-side contracts, like name's 255.
MAX_EMAIL_LEN = 320
MAX_PHONE_LEN = 32

# Lenient-but-honest email shape: one @, a dot in the domain, no spaces or
# control characters, local part ≤64 and domain labels 1–63 chars. This is
# NOT a deliverability check (no MX lookup — registration must not do DNS
# I/O); it only refuses values that are obviously not addresses.
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@"
    r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)
# Phone: keep the letters/spaces/punctuation the user typed (display), but
# require that at least MIN_PHONE_DIGITS … MAX_PHONE_DIGITS actual digits
# survive, separators being space/hyphen/parens/dot. E.164 bounds the digit
# count (≤15); the floor (6) refuses "1" and "12" typos while staying
# tolerant of national formats with trunk prefixes.
MIN_PHONE_DIGITS = 6
MAX_PHONE_DIGITS = 15
_PHONE_SEPARATORS = re.compile(r"[ \-().]")

router = APIRouter(
    tags=["Registration (Cjena.hr)"],
    # Per-IP limiter accounting happens INSIDE the handler, after body
    # validation (#132): a malformed POST (422) must not consume the
    # budget, so the check cannot be a route dependency evaluated before
    # validation. Same per-IP limiter instance as every /v2 route (#67
    # "reuse the existing v2 limiter"): registration spam also consumes
    # the read budget, and read spam also consumes the registration
    # budget.
)


class RegisterRequest(BaseModel):
    """Name (required) + optional email, phone and consent (#68/#634).

    Absent email/phone keys, empty strings, and whitespace-only strings all
    mean "not provided" — old clients that post only ``name`` keep working
    (backwards compatibility). Issue #634: an absent ``consent`` key (or
    false) means "consent not recorded" — persisted as NULL, never
    fabricated; only an explicit true is stored, with a server-side
    consent_at timestamp.
    """

    name: str = Field(min_length=1, max_length=MAX_NAME_LEN)
    email: str | None = Field(default=None, max_length=MAX_EMAIL_LEN)
    phone: str | None = Field(default=None, max_length=MAX_PHONE_LEN)
    # Issue #634 (GDPR Art. 7): optional consent flag. None (absent) and
    # False both mean "consent not recorded" — persisted as NULL, never
    # fabricated as true. Only True is stored, with a server-side
    # consent_at timestamp (service/db/reg.py).
    consent: bool | None = Field(default=None)


class RegisterResponse(BaseModel):
    id: int
    name: str
    # The contact details as stored (None when not provided). Echoed back to
    # the submitting client only — the same channel that carried them in.
    email: str | None = None
    phone: str | None = None
    # Review of PR #150 (S2 #4): honest persistence flag. False when contact
    # details were sent but the pre-migration schema dropped them, so the
    # client can tell the user instead of echoing values that were not stored.
    contacts_stored: bool = True
    # Issue #634: the consent state AS STORED (None = not recorded, never a
    # fabricated false/true) plus the honest persistence flag: False when
    # consent=true was sent but the pre-#634 migration schema dropped it.
    consent: bool | None = None
    consent_stored: bool = True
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


def _normalize_optional(value: str | None) -> str | None:
    """Trim and collapse "not provided": None, "" and whitespace → None."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _validate_email(email: str | None) -> str | None:
    """Return the trimmed email or None; raise 422 on a bad format.

    The error detail names the RULE, never the submitted value (#66/#67:
    error responses go to the client, but the same text may land in
    server-side error tracking — a submitted email must not leak there).
    """
    if email is None:
        return None
    if len(email) > MAX_EMAIL_LEN:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"email must be at most {MAX_EMAIL_LEN} characters",
        )
    if not _EMAIL_RE.match(email) or len(email.split("@", 1)[0]) > 64:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="email is not a valid address",
        )
    # Consecutive dots are a classic typo ("ana..b@…", "ex..hr"); the regex
    # above allows dots in local parts, so refuse ".." anywhere explicitly.
    if ".." in email:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="email is not a valid address",
        )
    return email


def _validate_phone(phone: str | None) -> str | None:
    """Return the trimmed phone or None; raise 422 on a bad shape.

    Same discipline as _validate_email: the detail names the rule, not the
    input. The stored value keeps the user's separators (display form);
    validation counts digits after removing them.
    """
    if phone is None:
        return None
    # One optional leading "+" (country code); separators may appear anywhere
    # after it. The digit count is what the bound applies to.
    body = phone[1:] if phone.startswith("+") else phone
    digits = _PHONE_SEPARATORS.sub("", body)
    if not digits.isdigit():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="phone must contain digits (optionally spaces, hyphens, dots or parentheses)",
        )
    if not MIN_PHONE_DIGITS <= len(digits) <= MAX_PHONE_DIGITS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"phone must contain {MIN_PHONE_DIGITS} to {MAX_PHONE_DIGITS} digits",
        )
    return phone


@router.post(
    "/users/",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a display name (+ optional email/phone); returns a "
    "one-time api_key (Cjena.hr)",
)
async def register_user(request: Request, payload: RegisterRequest) -> RegisterResponse:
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

    # Contact details: absent / empty / whitespace-only all mean "not
    # provided". Validation errors name the rule, never the input.
    email = _validate_email(_normalize_optional(payload.email))
    phone = _validate_phone(_normalize_optional(payload.phone))

    # Rate-limit accounting (#132 + #83/#605): only requests that PASSED
    # body validation and are about to make a meaningful DB attempt
    # consume a budget. As route dependencies these ran before pydantic
    # validation, so malformed POSTs (422) burned the budget and five
    # typo'd submissions could lock a shared CGNAT/office IP out for up
    # to an hour. Both budgets are accounted for here, after every
    # 422-raising check above and before the DB path: the five-per-hour
    # per-IP registration budget (#83) and the shared v2 per-IP limiter
    # (#67). A request that fails validation (422) increments neither; a
    # request that reaches the DB consumes both.
    await enforce_registration_rate_limit(request)
    await enforce_rate_limit(request)

    if not settings.reg_db_dsn.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_UNAVAILABLE,
        )

    try:
        db = settings.get_reg_db()
        await db.connect()
        api_key = generate_api_key()
        try:
            row = await db.insert_user(
                name, api_key, email=email, phone=phone, consent=payload.consent
            )
        except asyncpg.UniqueViolationError:
            # Retry a key collision once with a fresh key.
            api_key = generate_api_key()
            row = await db.insert_user(
                name, api_key, email=email, phone=phone, consent=payload.consent
            )
    except (
        RuntimeError,
        OSError,
        asyncpg.PostgresError,
        asyncpg.InterfaceError,
    ) as exc:
        # Issue #614 (S2): the public 503 body is ALWAYS the generic
        # _UNAVAILABLE string — exception messages may name internal env
        # vars (REG_DB_DSN/DB_DSN), the cjena_reg role, or even carry a
        # DSN, so they must never reach the client. Full details are
        # logged server-side only (log files stay on the host).
        logger.error(
            "Registration database failure: %s (SQLSTATE %s): %s",
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_UNAVAILABLE
        ) from exc

    # Log the hash prefix and the user id — NEVER the key (#67,
    # auth-threat-report §5). A log file is world-readable to anything
    # with host access; the key is a bearer credential. Contact details
    # appear as LENGTHS and presence flags only: name_len follows the #67
    # pattern (lengths, not content), and email_len/phone_len are None
    # when the field was not provided — no value ever reaches a log.
    # consent appears as the boolean flag only (a bool is not PII; #66/#67
    # discipline: lengths and presence flags, never values).
    logger.info(
        "registered user_id=%s name_len=%d email_len=%s phone_len=%s consent=%s key_sha256_8=%s",
        row["id"],
        len(name),
        len(email) if email is not None else None,
        len(phone) if phone is not None else None,
        payload.consent,
        key_log_prefix(api_key),
    )

    stored = bool(row.get("contacts_stored", True))
    consent_stored = bool(row.get("consent_stored", True))
    return RegisterResponse(
        id=row["id"],
        name=name,
        # When contacts were sent but dropped (pre-migration schema), echo
        # None rather than values that were never persisted (#150 S2 #4).
        email=email if stored else None,
        phone=phone if stored else None,
        contacts_stored=stored,
        # #634 data-honesty: echo the consent state AS STORED — True only
        # when an explicit true was persisted; None (never a fabricated
        # false) when consent was absent, false, or dropped pre-migration.
        consent=True if payload.consent is True and consent_stored else None,
        consent_stored=consent_stored,
        api_key=api_key,
        created_at=row["created_at"],
    )
