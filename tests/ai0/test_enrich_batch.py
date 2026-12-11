"""Tests for scripts/ai0/enrich_batch.py — cjena-crawler#330 (AI0-ENRICH#2).

The AI-0 batch runner talks to a FAKE HTTP server (never the live SGLang on
:8001 — the ticket forbids touching it during development). The fake server
can return valid JSON, malformed JSON, slow responses, or branch names, and
it records every request payload plus the observed peak concurrency. The
clock and the engine-load gate are monkeypatched, so the off-peak gate
(00:30-05:30 AND ``engine-load`` exit 0) is tested without waiting for the
window and without running the real command.

The [B24] cache-key formula is recomputed INDEPENDENTLY here (hashlib +
json), pinning the contract rather than echoing the implementation: a change
in ANY of the nine parts must invalidate the cached proposal.

Queue rows follow the schema of crawler#329 (branch ai0-extract-329r2,
PR #357): chain, raw_name, ean, unit, quantity, unit_quantity_pairs, brand,
category, key, work_key, source_row_hash, prompt_version, validator_version,
model_id. This runner consumes that shape but does not import #329's module
(the branch is not merged into main yet — coupling noted in the PR body).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from scripts.ai0 import enrich_batch

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

VALID_PROPOSAL: dict[str, Any] = {
    "normalised_name": "mlijeko 2,8% 1 l",
    "brand": "Dalekovo",
    "category": "mliječni proizvodi",
    "pack": {"qty": 1.0, "unit": "l", "multipack": None},
    "variant": {
        "fat_pct": 2.8,
        "uht": True,
        "size": "1 l",
        "count": None,
        "washes": None,
        "sheets": None,
        "pieces": None,
    },
    "staple_bucket_tag": "milk",
    "synonyms": ["mlijeko 2,8", "trajno mlijeko 2,8"],
    "brand_aliases": ["dalekovo"],
    "product_kind": "dairy",
    "search_exclusions": ["juice", "flavoured", "scented"],
    "confidence": 0.95,
}


def make_row(**over: Any) -> dict[str, Any]:
    """One queue row in the #329 output shape (fields per PR #357)."""
    row: dict[str, Any] = {
        "chain": "konzum",
        "raw_name": "MLIJEKO 2,8% 1L",
        "ean": "3850001234567",
        "unit": "l",
        "quantity": "1.000",
        "unit_quantity_pairs": [["l", "1.000"]],
        "brand": "Dalekovo",
        "category": "mliječni proizvodi",
        "key": "0" * 64,
        # Deliberately BOGUS: the runner must compute the [B24] key itself
        # from the row parts, never trust a pre-filled work_key field.
        "work_key": "f" * 64,
        "source_row_hash": "a" * 64,
        "prompt_version": "1",
        "validator_version": "1",
        "model_id": "qwen",
    }
    row.update(over)
    return row


def expected_work_key(row: dict[str, Any]) -> str:
    """Independent recomputation of the [B24] key (amendment formula).

    sha256 over the ordered nine parts chain|ean|raw_name|quantity|unit|
    source_row_hash|prompt_version|validator_version|model_id, rendered as
    canonical JSON of the ordered parts (collision-free pipe notation).
    """
    parts = [
        row.get("chain"),
        row.get("ean"),
        row.get("raw_name"),
        row.get("quantity"),
        row.get("unit"),
        row.get("source_row_hash"),
        row.get("prompt_version", "1"),
        row.get("validator_version", "1"),
        row.get("model_id", "qwen"),
    ]
    canonical = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class FakeEngine:
    """Fake OpenAI-compatible :8001 server on an ephemeral loopback port."""

    def __init__(self) -> None:
        # ``content`` may be a string (same reply for every request) or a
        # callable taking the request body (per-row replies).
        self.content: str | Any = json.dumps(VALID_PROPOSAL, ensure_ascii=False)
        self.delay: float = 0.0
        self.requests: list[dict[str, Any]] = []
        self.max_concurrent = 0
        self._current = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass  # silence stderr (signature pinned by ty: LSP)

            def do_POST(self) -> None:  # noqa: N802 (http.server naming)
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = {}
                with outer._lock:
                    outer.requests.append({"path": self.path, "body": body})
                    outer._current += 1
                    outer.max_concurrent = max(outer.max_concurrent, outer._current)
                try:
                    if outer.delay:
                        time.sleep(outer.delay)
                    content = (
                        outer.content(body)
                        if callable(outer.content)
                        else outer.content
                    )
                    payload = {
                        "choices": [
                            {"message": {"role": "assistant", "content": content}}
                        ]
                    }
                    data = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                finally:
                    with outer._lock:
                        outer._current -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def reset(self) -> None:
        self.requests.clear()
        self.max_concurrent = 0

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def engine():
    fake = FakeEngine()
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture
def open_gate(monkeypatch: pytest.MonkeyPatch):
    """Monkeypatch the clock into the off-peak window; engine-load OK."""
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: True)
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 12, 2, 0, 0)
    )


def read_cache(cache_dir: Path) -> list[dict[str, Any]]:
    path = cache_dir / "proposals.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# Off-peak gate: BOTH engine-load AND the clock, with boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hour", "minute", "engine_ok", "expected"),
    [
        (0, 29, True, False),  # one minute before the window
        (0, 30, True, True),  # window start, inclusive
        (2, 0, True, True),  # mid-window
        (5, 29, True, True),  # last minute
        (5, 30, True, False),  # window end, exclusive
        (12, 0, True, False),  # daytime
        (0, 0, True, False),  # midnight
        (2, 0, False, False),  # engine-load fails even inside the window
    ],
)
def test_offpeak_ok_requires_engine_and_clock(
    monkeypatch: pytest.MonkeyPatch,
    hour: int,
    minute: int,
    engine_ok: bool,
    expected: bool,
) -> None:
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 12, hour, minute)
    )
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: engine_ok)
    assert enrich_batch.offpeak_ok() is expected


def test_run_makes_no_requests_when_gate_closed(
    engine: FakeEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Clock outside the window, engine-load fine -> batch must not run.
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 12, 12, 0)
    )
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: True)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["gate"] == "closed"
    assert engine.requests == []
    # Engine-load failing inside the window closes the gate too.
    monkeypatch.setattr(
        enrich_batch, "_local_now", lambda: datetime(2026, 12, 12, 2, 0)
    )
    monkeypatch.setattr(enrich_batch, "_engine_load_ok", lambda: False)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["gate"] == "closed"
    assert engine.requests == []


# ---------------------------------------------------------------------------
# propose(): single row, valid response
# ---------------------------------------------------------------------------


def test_propose_returns_proposal_with_full_provenance(
    engine: FakeEngine, open_gate: None
) -> None:
    row = make_row()
    proposal = asyncio.run(enrich_batch.propose(row, base_url=engine.base_url))
    assert proposal["status"] == "proposed"
    assert proposal["review_status"] == "proposed"
    prov = proposal["provenance"]
    assert prov["source"] == "ai_proposal"
    assert prov["model_id"] == "qwen"
    assert prov["prompt_version"] == "1"
    assert prov["validator_version"] == "1"
    assert prov["reviewed_by"] is None  # awaiting human review
    assert prov["reviewed_at"] is None
    assert isinstance(proposal["batch_id"], str) and proposal["batch_id"]
    body = proposal["proposal"]
    assert body["normalised_name"] == "mlijeko 2,8% 1 l"
    assert body["pack"] == {"qty": 1.0, "unit": "l", "multipack": None}
    assert body["variant"]["fat_pct"] == 2.8
    assert body["staple_bucket_tag"] == "milk"
    assert "trajno mlijeko 2,8" in body["synonyms"]
    assert body["product_kind"] == "dairy"
    assert body["search_exclusions"] == ["juice", "flavoured", "scented"]
    assert body["confidence"] == 0.95


def test_request_payload_is_strict_json_schema_and_thinking_off(
    engine: FakeEngine, open_gate: None
) -> None:
    asyncio.run(enrich_batch.propose(make_row(), base_url=engine.base_url))
    assert len(engine.requests) == 1
    req = engine.requests[0]
    assert req["path"] == "/v1/chat/completions"
    body = req["body"]
    rf = body["response_format"]
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["strict"] is True
    assert isinstance(rf["json_schema"]["schema"], dict)
    # Thinking/reasoning OFF (Qwen3 chat template flag on SGLang).
    assert body["chat_template_kwargs"]["enable_thinking"] is False
    # The raw name must reach the model.
    user_text = json.dumps(body["messages"], ensure_ascii=False)
    assert "MLIJEKO 2,8% 1L" in user_text


# ---------------------------------------------------------------------------
# Cache resume + [B24] key invalidation
# ---------------------------------------------------------------------------


def test_run_caches_and_resumes_without_second_request(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    cache = tmp_path / "cache"
    rows = [make_row(raw_name="MLIJEKO 2,8% 1L"), make_row(raw_name="ŠEĆER 1KG")]
    first = asyncio.run(enrich_batch.run(rows, cache, 4, base_url=engine.base_url))
    assert first["processed"] == 2
    assert first["proposed"] == 2
    assert len(engine.requests) == 2
    assert len(read_cache(cache)) == 2
    # Second run: everything cached -> zero requests, same results.
    engine.reset()
    second = asyncio.run(enrich_batch.run(rows, cache, 4, base_url=engine.base_url))
    assert second["processed"] == 0
    assert second["cached_skipped"] == 2
    assert engine.requests == []


def test_run_partial_resume_skips_only_cached_rows(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    cache = tmp_path / "cache"
    cached_row = make_row(raw_name="MLIJEKO 2,8% 1L")
    asyncio.run(enrich_batch.run([cached_row], cache, 4, base_url=engine.base_url))
    engine.reset()
    rows = [cached_row, make_row(raw_name="KAVA 0,5KG"), make_row(raw_name="ULJE 1L")]
    summary = asyncio.run(enrich_batch.run(rows, cache, 4, base_url=engine.base_url))
    assert summary["processed"] == 2
    assert summary["cached_skipped"] == 1
    assert len(engine.requests) == 2


def test_runner_computes_work_key_ignoring_bogus_row_field(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    cache = tmp_path / "cache"
    row = make_row()  # carries work_key "f"*64 on purpose
    asyncio.run(enrich_batch.run([row], cache, 4, base_url=engine.base_url))
    keys = {rec["work_key"] for rec in read_cache(cache)}
    assert keys == {expected_work_key(row)}
    assert "f" * 64 not in keys


@pytest.mark.parametrize(
    "part",
    [
        "chain",
        "ean",
        "raw_name",
        "quantity",
        "unit",
        "source_row_hash",
        "prompt_version",
        "validator_version",
        "model_id",
    ],
)
def test_any_work_key_part_change_invalidates_cache(
    engine: FakeEngine,
    tmp_path: Path,
    open_gate: None,
    part: str,
) -> None:
    cache = tmp_path / "cache"
    base = make_row()
    asyncio.run(enrich_batch.run([base], cache, 4, base_url=engine.base_url))
    assert len(engine.requests) == 1
    changed = make_row(**{part: f"changed-{part}"})
    assert expected_work_key(changed) != expected_work_key(base)
    engine.reset()
    summary = asyncio.run(
        enrich_batch.run([changed], cache, 4, base_url=engine.base_url)
    )
    # Cache miss -> exactly one new request; new key stored alongside.
    assert summary["processed"] == 1
    assert len(engine.requests) == 1
    keys = {rec["work_key"] for rec in read_cache(cache)}
    assert keys == {expected_work_key(base), expected_work_key(changed)}


# ---------------------------------------------------------------------------
# Reject path: malformed JSON, never retried more than twice
# ---------------------------------------------------------------------------


def test_malformed_json_is_rejected_after_at_most_two_retries(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.content = "{not json at all"
    cache = tmp_path / "cache"
    summary = asyncio.run(
        enrich_batch.run([make_row()], cache, 4, base_url=engine.base_url)
    )
    assert summary["rejected"] == 1
    # "never retried more than twice": 1 initial attempt + at most 2 retries.
    assert len(engine.requests) == 3
    records = read_cache(cache)
    assert len(records) == 1
    rec = records[0]
    assert rec["status"] == "rejected"
    assert rec["review_status"] == "rejected"
    assert rec["attempts"] == 3
    assert rec["reason"]
    prov = rec["provenance"]
    assert prov["source"] == "ai_proposal"
    assert prov["model_id"] == "qwen"


def test_rejects_are_cached_and_not_retried_on_rerun(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.content = "truncated {"
    cache = tmp_path / "cache"
    asyncio.run(enrich_batch.run([make_row()], cache, 4, base_url=engine.base_url))
    engine.reset()
    summary = asyncio.run(
        enrich_batch.run([make_row()], cache, 4, base_url=engine.base_url)
    )
    assert summary["processed"] == 0
    assert summary["cached_skipped"] == 1
    assert engine.requests == []  # reject record is terminal, not retried


def test_timeout_counts_as_attempt_and_rejects(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.delay = 1.0  # slower than the request timeout below
    cache = tmp_path / "cache"
    summary = asyncio.run(
        enrich_batch.run(
            [make_row()], cache, 4, base_url=engine.base_url, request_timeout=0.25
        )
    )
    assert summary["rejected"] == 1
    assert len(engine.requests) == 3  # 1 initial + at most 2 retries
    assert read_cache(cache)[0]["attempts"] == 3


# ---------------------------------------------------------------------------
# Max in-flight
# ---------------------------------------------------------------------------


def test_max_inflight_caps_concurrency(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.delay = 0.4
    rows = [make_row(raw_name=f"ARTIKL {i}") for i in range(8)]
    asyncio.run(enrich_batch.run(rows, tmp_path / "cache", 4, base_url=engine.base_url))
    assert engine.max_concurrent <= 4
    assert engine.max_concurrent >= 2  # concurrency actually happened


def test_max_inflight_two_is_respected(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.delay = 0.4
    rows = [make_row(raw_name=f"ARTIKL {i}") for i in range(6)]
    asyncio.run(enrich_batch.run(rows, tmp_path / "cache", 2, base_url=engine.base_url))
    assert engine.max_concurrent <= 2


def test_invalid_max_inflight_rejected(tmp_path: Path, open_gate: None) -> None:
    with pytest.raises(ValueError):
        asyncio.run(
            enrich_batch.run(
                [make_row()], tmp_path / "cache", 0, base_url="http://127.0.0.1:1"
            )
        )


# ---------------------------------------------------------------------------
# Owner final review: product kind, quarantine, search exclusions
# ---------------------------------------------------------------------------


def test_ambiguous_product_kind_is_quarantined_not_published(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    proposal = dict(VALID_PROPOSAL, product_kind="ambiguous")
    engine.content = json.dumps(proposal, ensure_ascii=False)
    cache = tmp_path / "cache"
    summary = asyncio.run(
        enrich_batch.run([make_row()], cache, 4, base_url=engine.base_url)
    )
    assert summary["quarantined"] == 1
    assert summary["proposed"] == 0
    rec = read_cache(cache)[0]
    assert rec["review_status"] == "quarantined"
    assert rec["status"] == "quarantined"
    assert rec["provenance"]["reviewed_by"]  # machine reviewer recorded
    assert rec["provenance"]["reviewed_at"]


def test_unknown_product_kind_is_quarantined(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    proposal = dict(VALID_PROPOSAL, product_kind="banana")
    engine.content = json.dumps(proposal, ensure_ascii=False)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["quarantined"] == 1
    assert read_cache(tmp_path / "cache")[0]["review_status"] == "quarantined"


def test_unknown_staple_bucket_tag_is_quarantined(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    proposal = dict(VALID_PROPOSAL, staple_bucket_tag="yogurt")
    engine.content = json.dumps(proposal, ensure_ascii=False)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["quarantined"] == 1


def test_confidence_out_of_range_is_quarantined(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    proposal = dict(VALID_PROPOSAL, confidence=1.5)
    engine.content = json.dumps(proposal, ensure_ascii=False)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["quarantined"] == 1


# Luna FIX (#330 follow-up): pack/variant inner fields must be validated
# against the schema, not just "is this a dict".
@pytest.mark.parametrize(
    ("pack", "variant", "reason_part"),
    [
        # pack.qty wrongly typed (string instead of number|null).
        ({"qty": "abc", "unit": "l", "multipack": None}, None, "qty"),
        # pack missing a required key.
        ({"qty": 1.0, "unit": "l"}, None, "missing"),
        # pack with an extra key (additionalProperties: false).
        ({"qty": 1.0, "unit": "l", "multipack": None, "extra": 1}, None, "extra"),
        # pack.unit wrongly typed (number instead of string|null).
        ({"qty": 1.0, "unit": 5, "multipack": None}, None, "unit"),
        # pack.multipack wrongly typed (bool is not an int).
        ({"qty": 1.0, "unit": "l", "multipack": True}, None, "multipack"),
        # variant with a wrong type (fat_pct as string).
        (
            None,
            {
                "fat_pct": "2.8",
                "uht": True,
                "size": None,
                "count": None,
                "washes": None,
                "sheets": None,
                "pieces": None,
            },
            "fat_pct",
        ),
        # variant missing a required key.
        (
            None,
            {
                "fat_pct": 2.8,
                "uht": True,
                "size": None,
                "count": None,
                "washes": None,
                "sheets": None,
            },
            "missing",
        ),
        # variant with an extra key.
        (
            None,
            {
                "fat_pct": 2.8,
                "uht": True,
                "size": None,
                "count": None,
                "washes": None,
                "sheets": None,
                "pieces": None,
                "extra": 1,
            },
            "extra",
        ),
    ],
)
def test_invalid_pack_or_variant_is_quarantined(
    engine: FakeEngine,
    tmp_path: Path,
    open_gate: None,
    pack: dict[str, Any] | None,
    variant: dict[str, Any] | None,
    reason_part: str,
) -> None:
    proposal = dict(VALID_PROPOSAL)
    if pack is not None:
        proposal["pack"] = pack
    if variant is not None:
        proposal["variant"] = variant
    engine.content = json.dumps(proposal, ensure_ascii=False)
    summary = asyncio.run(
        enrich_batch.run([make_row()], tmp_path / "cache", 4, base_url=engine.base_url)
    )
    assert summary["quarantined"] == 1
    assert summary["proposed"] == 0
    rec = read_cache(tmp_path / "cache")[0]
    assert rec["status"] == "quarantined"
    assert rec["review_status"] == "quarantined"
    assert reason_part in rec["reason"]


# Luna FIX round 2 (#330 follow-up on head 8a9e4bb): brand/category were
# never type-checked, and a list/dict product_kind or staple_bucket_tag
# raised TypeError inside the frozenset membership test, aborting the whole
# batch without a terminal record. Both must quarantine, never abort.
@pytest.mark.parametrize(
    ("over", "reason_part"),
    [
        # brand must be string|null per schema — an int is invalid.
        ({"brand": 123}, "brand"),
        # category must be string|null per schema — a dict is invalid.
        ({"category": {"a": 1}}, "category"),
        # product_kind as a list must quarantine, not raise TypeError.
        ({"product_kind": ["dairy"]}, "product_kind"),
        # staple_bucket_tag as a dict must quarantine, not raise TypeError.
        ({"staple_bucket_tag": {"id": "milk"}}, "staple_bucket_tag"),
    ],
)
def test_invalid_field_types_quarantine_and_never_abort(
    engine: FakeEngine,
    tmp_path: Path,
    open_gate: None,
    over: dict[str, Any],
    reason_part: str,
) -> None:
    proposal = dict(VALID_PROPOSAL, **over)
    broken_content = json.dumps(proposal, ensure_ascii=False)

    def content_for(body: dict[str, Any]) -> str:
        # The runner embeds the queue row in the user message; reply with the
        # invalid proposal only for the BROKEN row, valid for the rest.
        user = body["messages"][1]["content"]
        if "BROKEN" in user:
            return broken_content
        return json.dumps(VALID_PROPOSAL, ensure_ascii=False)

    engine.content = content_for
    cache = tmp_path / "cache"
    rows = [make_row(raw_name="BROKEN"), make_row(raw_name="FINE")]
    summary = asyncio.run(enrich_batch.run(rows, cache, 4, base_url=engine.base_url))
    # The broken row quarantined; the batch completed with a terminal record.
    assert summary["quarantined"] == 1
    assert summary["processed"] == 2
    recs = {rec["raw_name"]: rec for rec in read_cache(cache)}
    broken = recs["BROKEN"]
    assert broken["status"] == "quarantined"
    assert broken["review_status"] == "quarantined"
    assert reason_part in broken["reason"]
    # No TypeError escaped: the record exists and the other row proposed.
    assert recs["FINE"]["status"] == "proposed"


def test_search_exclusions_preserved_on_valid_proposal(
    engine: FakeEngine, open_gate: None
) -> None:
    proposal = asyncio.run(enrich_batch.propose(make_row(), base_url=engine.base_url))
    assert proposal["proposal"]["search_exclusions"] == [
        "juice",
        "flavoured",
        "scented",
    ]


# ---------------------------------------------------------------------------
# Second prompt mode: clean branch names from the store queue
# ---------------------------------------------------------------------------


def test_branch_mode_proposes_branch_names(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.content = json.dumps({"branch_names": ["kauflin-zagreb", "kauflin-split"]})
    store_rows = [
        {"chain": "kauflin", "store": "ZAG-01", "address": "Ilica 1", "city": "Zagreb"},
        {"chain": "kauflin", "store": "SPL-02", "address": "Riva 2", "city": "Split"},
    ]
    summary = asyncio.run(
        enrich_batch.run(
            store_rows,
            tmp_path / "cache",
            4,
            mode="branch",
            base_url=engine.base_url,
        )
    )
    # Two distinct store rows -> two distinct work keys -> two requests.
    assert summary["processed"] == 2
    assert summary["proposed"] == 2
    assert len(engine.requests) == 2
    records = read_cache(tmp_path / "cache")
    assert len(records) == 2
    for rec in records:
        assert rec["status"] == "proposed"
        assert rec["proposal"]["branch_names"] in (["kauflin-zagreb", "kauflin-split"],)
    # Branch-mode cache resumes like product mode.
    engine.reset()
    again = asyncio.run(
        enrich_batch.run(
            store_rows, tmp_path / "cache", 4, mode="branch", base_url=engine.base_url
        )
    )
    assert again["processed"] == 0
    assert engine.requests == []


def test_branch_mode_invalid_slug_is_quarantined(
    engine: FakeEngine, tmp_path: Path, open_gate: None
) -> None:
    engine.content = json.dumps({"branch_names": ["Kauflin Zagreb!!"]})
    store_rows = [
        {"chain": "kauflin", "store": "ZAG-01", "address": "", "city": "Zagreb"}
    ]
    summary = asyncio.run(
        enrich_batch.run(
            store_rows, tmp_path / "cache", 4, mode="branch", base_url=engine.base_url
        )
    )
    assert summary["quarantined"] == 1
    rec = read_cache(tmp_path / "cache")[0]
    assert rec["review_status"] == "quarantined"
    assert rec["reason"]


# ---------------------------------------------------------------------------
# schema.json contract
# ---------------------------------------------------------------------------


def test_schema_file_is_strict_and_complete() -> None:
    schema = json.loads(
        (Path(enrich_batch.__file__).parent / "schema.json").read_text(encoding="utf-8")
    )
    assert schema["additionalProperties"] is False
    required = set(schema["required"])
    assert set(schema["properties"]) == required  # strict json_schema: all required
    assert {
        "normalised_name",
        "brand",
        "category",
        "pack",
        "variant",
        "staple_bucket_tag",
        "synonyms",
        "brand_aliases",
        "product_kind",
        "search_exclusions",
        "confidence",
    } <= required
    kinds = schema["properties"]["product_kind"]["enum"]
    assert "dairy" in kinds and "ambiguous" in kinds
    assert len(kinds) == len(set(kinds))  # fixed list, no duplicates
    tags = schema["properties"]["staple_bucket_tag"]["enum"]
    assert "milk" in tags and None in tags
    conf = schema["properties"]["confidence"]
    assert conf["minimum"] == 0 and conf["maximum"] == 1
