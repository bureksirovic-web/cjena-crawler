import heapq
import logging
import os
import stat as stat_mod
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from service.config import settings
from service.ratelimit import SlidingWindowRateLimiter
from service.routers.v2 import check_rate_limit

router = APIRouter(tags=["ZIP archives"])

logger = logging.getLogger(__name__)

# Issue #614 (S2, DoS vector): /v0/list was unauthenticated and
# un-rate-limited, and its synchronous iterdir()/stat() ran ON the event
# loop, so one client could stall the whole single-process API. The
# cheapest safe guards, all in-process (no infra change required):
#   1. a per-IP sliding-window rate limiter (same implementation as the
#      public v2 API, its own budget so v2 traffic is unaffected);
#   2. a cap on the number of archives listed per response (a directory
#      of thousands of zips must not turn one request into thousands of
#      stat() calls);
#   3. the filesystem scan moved off the event loop via run_in_threadpool,
#      so a slow/large archive directory cannot block other requests;
#   4. a hard entry-scan budget (V0_LIST_SCAN_BUDGET, default 20000)
#      bounds the scandir loop ITSELF (Luna FIX round 4): the heap and
#      stat() ceiling bound memory and later stats, but not scan work —
#      a very large archive directory could still make every allowed
#      request walk every entry. The scan stops at the budget and the
#      truncation is logged.
# Legitimate internal callers (cron pollers, the web schema docs) issue
# occasional single requests and are unaffected; only flood patterns hit
# the limiter. Blocking /v0/* at the edge (nginx/CDN) is the recommended
# hardening but is an operator step — see fix-614-report.md.
V0_LIST_RATE_LIMIT_PER_MIN = 30
# Bound on the number of archive entries one response may carry. The
# archive directory holds one zip per day; 500 covers years of history
# while keeping the per-request stat() count bounded.
MAX_ARCHIVES_LISTED = 500
# Hard ceiling on stat() calls per /v0/list scan, applied in phase 2
# (the candidate-set stat pass): the scan stops early once
# MAX_ARCHIVES_LISTED regular files are collected (the normal case:
# exactly 500 stats). It is ALSO the size cap of the bounded candidate
# heap built while streaming the directory (Luna FIX round 2), so
# candidate memory stays O(ceiling), never O(all names in the
# directory). Since Luna FIX round 3 the heap only ever holds regular
# files, so junk entries cannot grow or displace the candidate set at
# all; the ceiling remains as the phase-2 stat() bound.
MAX_ARCHIVES_SCANNED = 5000

_list_limiter = SlidingWindowRateLimiter(
    max_requests=V0_LIST_RATE_LIMIT_PER_MIN, window_seconds=60.0
)


def format_datetime_with_timezone(dt: datetime) -> str:
    """
    Format a datetime object with proper timezone information.

    Args:
        dt: A naive datetime object (assumed to be in the configured timezone)

    Returns:
        ISO 8601 formatted datetime string with timezone offset
    """
    # Assume the naive datetime is in the configured timezone
    timezone = ZoneInfo(settings.timezone)
    dt_with_tz = dt.replace(tzinfo=timezone)

    # Remove microseconds and format as ISO string
    return dt_with_tz.replace(microsecond=0).isoformat()


def find_archives() -> list[tuple[str, int, datetime]]:
    """
    Find all ZIP archive files in the archive directory and return their metadata.

    Assumes the filename pattern is `YYYY-MM-DD.zip`.

    Issue #614 / PR #231 (Luna FIX round 4): the directory scan is
    bounded by a hard entry-scan budget (settings.v0_list_scan_budget,
    V0_LIST_SCAN_BUDGET, default 20000 entries). At most that many
    directory entries are examined per call — the scandir loop stops
    once the budget is exhausted, so a very large archive directory
    cannot make one request proportional to the full directory size.
    The budget counts EVERY entry examined (readdir yield + suffix
    check), bounding the walk itself; the file-only filter and the
    bounded candidate heap below are unchanged. When the budget is
    exhausted with entries remaining, the scan is truncated and a
    warning is logged; the response then lists the valid archives found
    within the scanned prefix (newest-first, same shape as always).
    Legitimate directories hold one zip per day and stay far below the
    budget.

    Returns:
        List of tuples containing the date (filename without extension),
        size, and modification time of each archive.
    """

    archive_path = Path(settings.archive_dir)
    if not archive_path.is_dir():
        return []

    # Issue #614 / PR #231 (Luna FIX): the scan must stay bounded in
    # MEMORY as well as in stat() calls. The previous round sorted and
    # stored EVERY suffix-filtered .zip name before the ceiling applied,
    # so a directory holding a huge number of *.zip entries still made
    # one request materialize and sort the full name list (unbounded
    # memory and sort time). Instead, stream the directory ONCE into a
    # min-heap that never grows past MAX_ARCHIVES_SCANNED stems: only
    # the newest candidates are kept, so memory and comparison cost are
    # O(MAX_ARCHIVES_SCANNED) regardless of directory size, and the
    # full name list is never built.
    # Luna FIX round 3: the regular-file check now runs DURING the
    # bounded scan, BEFORE a name enters the heap. The previous round
    # kept the newest MAX_ARCHIVES_SCANNED *names* and filtered
    # non-regular entries only afterwards (phase 2), so more than
    # MAX_ARCHIVES_SCANNED junk entries (e.g. directories) with newer
    # names still filled the heap and evicted every valid archive from
    # the candidate set. Now only entries that pass DirEntry.is_file()
    # (the readdir d_type where the filesystem provides it, stat()
    # otherwise) become candidates: junk can never displace a valid
    # archive, and the heap still never exceeds MAX_ARCHIVES_SCANNED
    # entries. os.scandir() reads the directory once, as iterdir() did.
    # Luna FIX round 4: the heap and the stat() ceiling bound MEMORY
    # and later stats, but NOT scan work — the loop above still walked
    # EVERY directory entry (readdir yield + suffix check, plus
    # is_file() on each .zip), so a very large archive directory made
    # every allowed request proportional to the full directory size.
    # The entry-scan budget now bounds the scandir loop itself: at most
    # settings.v0_list_scan_budget entries are examined per call, and
    # the loop stops as soon as the budget is exhausted. The one extra
    # pull past the budget is the loop's single-entry lookahead that
    # detects "more remain" — O(1), no per-entry scan work. The
    # file-only filter and the bounded heap are unchanged.
    scan_budget = settings.v0_list_scan_budget
    candidates: list[str] = []
    examined = 0
    truncated = False
    with os.scandir(archive_path) as entries:
        for entry in entries:
            if examined >= scan_budget:
                # Budget exhausted: stop scanning; do NOT examine (and
                # in particular do not is_file()) any further entry.
                truncated = True
                break
            examined += 1
            if not entry.name.endswith(".zip"):
                continue
            if not entry.is_file():
                # Not a regular file (directory, socket, vanished or
                # unstatable name): never a candidate, so it cannot
                # displace a valid archive from the bounded heap.
                continue
            stem = entry.name[: -len(".zip")]
            if len(candidates) < MAX_ARCHIVES_SCANNED:
                heapq.heappush(candidates, stem)
            elif stem > candidates[0]:
                # Bounded top-N: the min-heap root is the smallest kept
                # stem; a newer candidate replaces it. The heap never
                # exceeds MAX_ARCHIVES_SCANNED entries.
                heapq.heapreplace(candidates, stem)

    if truncated:
        # Record the truncation server-side: the response still carries
        # the valid archives found within the scanned prefix, newest-
        # first, but the directory may hold more entries than were
        # examined. Operators can raise V0_LIST_SCAN_BUDGET if a
        # legitimate directory ever exceeds the default.
        logger.warning(
            "/v0/list archive directory scan truncated at the "
            "%d-entry budget (V0_LIST_SCAN_BUDGET): %d entries "
            "examined, more remain in %s",
            scan_budget,
            examined,
            archive_path,
        )

    # Phase 2: stat ONLY the bounded candidate set (regular files only,
    # guaranteed by the scan-phase filter), newest name first, stopping
    # as soon as MAX_ARCHIVES_LISTED regular files are collected (the
    # normal case: exactly MAX_ARCHIVES_LISTED stat() calls) or the
    # MAX_ARCHIVES_SCANNED stat() ceiling is reached. The S_ISREG check
    # here is defence in depth: an entry that changed type between the
    # scan and this stat() is skipped. The candidate set can never
    # exceed the ceiling, so the scan semantics are unchanged from the
    # sorted-list round.
    archives = []
    scanned = 0
    for date in sorted(candidates, reverse=True):
        if scanned >= MAX_ARCHIVES_SCANNED:
            break
        scanned += 1
        file_path = archive_path / f"{date}.zip"
        try:
            st = file_path.stat()
        except OSError:
            # Entry vanished between iterdir() and stat(), or is an
            # unstatable link: not a valid archive, skip it.
            continue
        if stat_mod.S_ISREG(st.st_mode):
            archives.append((date, st.st_size, datetime.fromtimestamp(st.st_mtime)))
            if len(archives) == MAX_ARCHIVES_LISTED:
                break

    # Newest name first, so the result is reverse chronological
    # (same ordering as before).
    return archives


@router.get("/list", summary="List available ZIP archives")
async def list_archives(request: Request) -> Dict[str, List[Dict[str, Any]]]:
    """
    List all available archive files with their metadata.

    Issue #614 (S2): the endpoint stays unauthenticated for internal
    callers, but its work is now bounded — a per-IP rate limit (429 with
    Retry-After beyond it), a cap on the number of entries per response
    (MAX_ARCHIVES_LISTED), a hard entry-scan budget on the directory
    walk itself (V0_LIST_SCAN_BUDGET; truncated scans are logged), and
    the filesystem scan runs in a worker thread instead of on the event
    loop.

    Response format:
    ```json
    {
        "archives": [
            {
                "date": "YYYY-MM-DD",
                "url": "https://api.cijene.dev/v0/archive/YYYY-MM-DD.zip",
                "size": 123456,
                "updated": "YYYY-MM-DDTHH:MM:SS+00:00"
            },
            ...
        ]
    }
    ```
    """

    archives = []
    # Issue #614: per-IP rate limit first (cheap, bounds request flood),
    # then the filesystem scan off the event loop (bounds event-loop
    # blocking); the entry count is capped inside find_archives().
    check_rate_limit(request, _list_limiter)
    for date, size, mtime in await run_in_threadpool(find_archives):
        url = f"{settings.base_url}/v0/archive/{date}.zip"
        updated = format_datetime_with_timezone(mtime)
        archives.append({"date": date, "url": url, "size": size, "updated": updated})

    return {"archives": archives}
