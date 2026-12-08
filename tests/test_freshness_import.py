"""Issue #129 regression tests: the import path must write a freshness row.

GET /v2/freshness/ (service/routers/v2.py, Demand 6) answers "what is the
newest price date I can trust for this chain?" exclusively from
``cjena.fold_runs`` rows with ``verdict='folded'``. The coverage/f11
overnight loads ran ``service.db.import`` and never wrote such a row, so
33 of 36 chains reported ``latest_price_date: null`` even though millions
of price rows were committed to ``public.prices`` (measured 2026-12-07,
see evidence/freshness-129/report.md).

These tests are OFFLINE: they monkeypatch ``importer.db`` with a fake that
records ``fold_runs`` upserts, exactly like tests/service/db/test_import.py.
No live DB, no network. The central regression test is
``test_every_loaded_chain_has_a_freshness_date``: it fails if ANY chain
directory in an import run ends up without a dated ``fold_runs`` row —
the property the issue asked for ("a test that every chain has a date").
"""

import asyncio
import importlib
from contextlib import asynccontextmanager
from datetime import date, datetime

import pytest

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

# Same header the pre-2026-12 archives carry (tests/service/db/test_import.py
# calls this OLD_HEADER); process_prices requires the best_price_30 column.
PRICE_HEADER = (
    "store_id,product_id,price,unit_price,best_price_30,anchor_price,special_price"
)


class _FakeConn:
    """Stands in for the asyncpg connection inside ``_atomic()``."""

    def __init__(self, fake):
        self._fake = fake

    async def fetchrow(self, sql, chain_id, price_date):
        assert "cjena.fold_runs" in sql
        row = self._fake.fold_runs.get((chain_id, price_date))
        return None if row is None else dict(row)

    async def execute(self, sql, *args):
        if "INSERT INTO cjena.fold_runs" in sql:
            assert "ON CONFLICT (chain_id, price_date) DO UPDATE" in sql
            chain_id, price_date, verdict, gate_reason, prices_in, n_stores = args
            self._fake.upsert_calls += 1
            self._fake.fold_runs[(chain_id, price_date)] = {
                "verdict": verdict,
                "gate_reason": gate_reason,
                "prices_in": prices_in,
                "n_stores": n_stores,
            }
        elif "INSERT INTO cjena.chain_latest_price" in sql:
            # Issue #168: the O(1) summary upsert. Emulate the SQL
            # GREATEST so the monotonicity is testable offline.
            assert "ON CONFLICT (chain_id) DO UPDATE" in sql
            assert "GREATEST(cjena.chain_latest_price.latest_price" in sql
            chain_id, latest_price = args
            self._fake.summary_calls += 1
            cur = self._fake.chain_latest_price.get(chain_id)
            if cur is None or latest_price > cur:
                self._fake.chain_latest_price[chain_id] = latest_price
        else:
            raise AssertionError(f"unexpected execute: {sql}")


class _FakeDatabase:
    """Minimal offline stand-in for PostgresDatabase (issue #129 scope)."""

    def __init__(self):
        self.prices = []
        self.eans = []
        self.chain_products = []
        self.stores = []
        self.next_chain_id = 1
        # fold_runs stand-in: (chain_id, price_date) -> row dict
        self.fold_runs = {}
        self.upsert_calls = 0
        self.atomic_raises = False
        # Issue #168: cjena.chain_latest_price stand-in (chain_id -> date)
        self.chain_latest_price = {}
        self.summary_calls = 0

    @asynccontextmanager
    async def _atomic(self):
        if self.atomic_raises:
            raise RuntimeError("connection lost")
        yield _FakeConn(self)

    async def add_chain(self, chain):
        chain_id = self.next_chain_id
        self.next_chain_id += 1
        return chain_id

    async def add_store(self, store):
        self.stores.append(store)
        return len(self.stores)

    async def add_many_prices(self, prices):
        self.prices.extend(prices)
        return len(prices)

    async def get_product_barcodes(self):
        return {}

    async def get_chain_product_map(self, chain_id):
        return {p.code: i for i, p in enumerate(self.chain_products, 1)}

    async def get_chain_products(self, chain_id):
        return {
            p.code: p.to_dict() for p in self.chain_products if p.chain_id == chain_id
        }

    async def add_ean(self, ean):
        self.eans.append(ean)
        return len(self.eans)

    async def add_many_chain_products(self, products):
        self.chain_products.extend(products)
        return len(products)


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def _write_chain_dir(tmp_path, code, n_price_rows=2):
    """Create a minimal but valid chain directory (stores/products/prices)."""
    chain_dir = tmp_path / code
    chain_dir.mkdir()
    (chain_dir / "stores.csv").write_text(
        "store_id,type,address,city,zipcode,lat,lon\n"
        "S1,market,Testna 1,Zagreb,10000,,\n"
        "S2,market,Testna 2,Split,21000,,\n",
        encoding="utf-8",
    )
    (chain_dir / "products.csv").write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "P1,3182550728102,Prvi,,,,\n"
        "P2,4006381333931,Drugi,,,,\n",
        encoding="utf-8",
    )
    lines = [PRICE_HEADER]
    for i in range(n_price_rows):
        lines.append(f"S{i % 2 + 1},P{i % 2 + 1},{1 + i}.99,{1 + i}.99,,,,")
    (chain_dir / "prices.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return chain_dir


def _endpoint_latest_folded(fake, chain_id):
    """Replica of the /v2/freshness/ per-chain query semantics.

    service/routers/v2.py takes, per chain, the most recent row with
    ``verdict='folded'`` and computes ``gate_verified`` as
    ``NOT (gate_reason LIKE '%A1 NOT enforced%')`` (NULL gate_reason ->
    verified). This replica keeps the test honest about what the endpoint
    will see; the live endpoint itself is verified by the curl evidence in
    evidence/freshness-129/report.md.
    """
    folded = [
        (key, row)
        for key, row in fake.fold_runs.items()
        if key[0] == chain_id and row["verdict"] == "folded"
    ]
    if not folded:
        return None, None
    (chain_id_key, price_date), row = max(folded, key=lambda kv: kv[0][1])
    gate_verified = row["gate_reason"] is None or (
        importer.UNGATED_TOKEN not in row["gate_reason"]
    )
    return price_date, gate_verified


# ---------------------------------------------------------------------------
# The gate-label contract with service/routers/v2.py
# ---------------------------------------------------------------------------


def test_gate_label_carries_the_ungated_token():
    """v2.py computes gate_verified as NOT (gate_reason LIKE '%A1 NOT
    enforced%'). The label the importer writes MUST contain that exact
    token, or ungated rows would masquerade as gate-verified (issue #61).
    """
    assert importer.UNGATED_TOKEN in importer.FRESHNESS_GATE_LABEL
    # Endpoint replica: our label => NOT LIKE matches => gate_verified False.
    _, gate_verified = _endpoint_latest_folded(
        _FakeDatabaseWithRow(importer.FRESHNESS_GATE_LABEL), 1
    )
    assert gate_verified is False


class _FakeDatabaseWithRow(_FakeDatabase):
    def __init__(self, gate_reason):
        super().__init__()
        self.fold_runs[(1, date(2026, 12, 6))] = {
            "verdict": "folded",
            "gate_reason": gate_reason,
            "prices_in": 1,
            "n_stores": 1,
        }


def test_upsert_sql_keeps_the_race_guard():
    """The SQL-level guard is the second layer for concurrent importers
    (the Python guard in record_freshness cannot see a row another
    transaction commits between SELECT and UPSERT). Pin the three clauses
    that make the upsert safe to re-run."""
    sql = importer.FRESHNESS_UPSERT_SQL
    assert "ON CONFLICT (chain_id, price_date) DO UPDATE" in sql
    # Only rows the gate never validated may be replaced.
    assert "LIKE '%A1 NOT enforced%'" in sql
    # A published date is never downgraded to no_data by a later empty file.
    assert "EXCLUDED.verdict = 'folded'" in sql
    assert "cjena.fold_runs.verdict <> 'folded'" in sql


# ---------------------------------------------------------------------------
# _freshness_row_replaceable unit tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("existing_verdict", "existing_gate_reason", "incoming", "expected"),
    [
        # Ungated rows (token present) are replaceable...
        ("folded", importer.FRESHNESS_GATE_LABEL, "folded", True),
        ("no_data", importer.FRESHNESS_GATE_LABEL, "folded", True),
        ("no_data", importer.FRESHNESS_GATE_LABEL, "no_data", True),
        # ...except an ungated 'folded' row is never downgraded to no_data.
        ("folded", importer.FRESHNESS_GATE_LABEL, "no_data", False),
        # Gated rows are the gate's verdicts and stand (issue #61).
        ("folded", None, "folded", False),
        ("folded", "advisory prose, no token", "folded", False),
        ("blocked", "error: import_row_count_mismatch batch", "folded", False),
        ("aborted_close_ratio", "close ratio 0.91 > 0.5", "folded", False),
    ],
)
def test_replaceable(existing_verdict, existing_gate_reason, incoming, expected):
    assert (
        importer._freshness_row_replaceable(
            existing_verdict, existing_gate_reason, incoming
        )
        is expected
    )


# ---------------------------------------------------------------------------
# record_freshness behaviour
# ---------------------------------------------------------------------------


def test_record_freshness_writes_a_folded_row(db):
    ok = asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 100, 3))
    assert ok is True
    row = db.fold_runs[(7, date(2026, 12, 6))]
    assert row["verdict"] == "folded"
    assert row["prices_in"] == 100
    assert row["n_stores"] == 3
    assert importer.UNGATED_TOKEN in row["gate_reason"]


def test_record_freshness_zero_prices_is_no_data(db):
    asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 0, 0))
    assert db.fold_runs[(7, date(2026, 12, 6))]["verdict"] == "no_data"


def test_record_freshness_leaves_gated_rows_alone(db):
    db.fold_runs[(7, date(2026, 12, 6))] = {
        "verdict": "folded",
        "gate_reason": None,  # gated: no ungated token
        "prices_in": 5,
        "n_stores": 1,
    }
    ok = asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 999, 9))
    assert ok is True
    assert db.upsert_calls == 0, "importer overwrote a gate-validated row"
    assert db.fold_runs[(7, date(2026, 12, 6))]["prices_in"] == 5


def test_record_freshness_never_downgrades_a_published_date(db):
    db.fold_runs[(7, date(2026, 12, 6))] = {
        "verdict": "folded",
        "gate_reason": importer.FRESHNESS_GATE_LABEL,
        "prices_in": 100,
        "n_stores": 3,
    }
    # A later re-import of an empty file must not erase the date.
    asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 0, 0))
    assert db.upsert_calls == 0
    assert db.fold_runs[(7, date(2026, 12, 6))]["verdict"] == "folded"


def test_record_freshness_refreshes_its_own_ungated_row(db):
    db.fold_runs[(7, date(2026, 12, 6))] = {
        "verdict": "no_data",
        "gate_reason": importer.FRESHNESS_GATE_LABEL,
        "prices_in": 0,
        "n_stores": 0,
    }
    asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 42, 2))
    assert db.upsert_calls == 1
    row = db.fold_runs[(7, date(2026, 12, 6))]
    assert (row["verdict"], row["prices_in"], row["n_stores"]) == ("folded", 42, 2)


def test_record_freshness_is_best_effort_without_atomic(db, monkeypatch):
    # A database that cannot do transactional writes (no _atomic at all).
    monkeypatch.delattr(type(db), "_atomic")
    assert asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 1, 1)) is False
    assert db.fold_runs == {}


def test_record_freshness_swallows_database_errors(db):
    db.atomic_raises = True
    assert asyncio.run(importer.record_freshness(7, date(2026, 12, 6), 1, 1)) is False
    assert db.fold_runs == {}


# ---------------------------------------------------------------------------
# Issue #168 (S2 Speed): the O(1) cjena.chain_latest_price summary
# ---------------------------------------------------------------------------


def test_process_chain_updates_the_summary(db, tmp_path):
    """Issue #168: a chain load advances cjena.chain_latest_price for that
    chain to the imported date, so /v2/freshness/ can answer from the
    summary (a PK lookup) instead of rescanning public.prices."""
    chain_dir = _write_chain_dir(tmp_path, "konzum", n_price_rows=2)
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    # The chain got id 1 (the fake's first add_chain).
    assert db.chain_latest_price == {1: date(2026, 12, 6)}
    assert db.summary_calls == 1


def test_reimport_older_date_does_not_regress_the_summary(db, tmp_path):
    """The summary upsert is monotone GREATEST: importing an OLDER date
    after a newer one must not pull the served date backwards."""
    chain_dir = _write_chain_dir(tmp_path, "spar", n_price_rows=1)
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    assert db.chain_latest_price[1] == date(2026, 12, 6)
    # A later import of an older file must not regress the summary.
    asyncio.run(importer.process_chain(date(2026, 12, 1), chain_dir, barcodes={}))
    assert db.chain_latest_price[1] == date(2026, 12, 6)


def test_quiet_day_does_not_advance_the_summary(db, tmp_path):
    """A chain directory with no price rows (declared == 0) publishes
    nothing, so the summary must not claim a date the chain never
    published (NN 132/2026: a quiet day is lawful, not a new date)."""
    chain_dir = _write_chain_dir(tmp_path, "lidl", n_price_rows=0)
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    assert db.chain_latest_price == {}
    assert db.summary_calls == 0


def test_update_chain_latest_price_is_best_effort_without_atomic(db, monkeypatch):
    monkeypatch.delattr(type(db), "_atomic")
    assert (
        asyncio.run(importer.update_chain_latest_price(7, date(2026, 12, 6))) is False
    )
    assert db.chain_latest_price == {}


def test_update_chain_latest_price_swallows_database_errors(db):
    db.atomic_raises = True
    assert (
        asyncio.run(importer.update_chain_latest_price(7, date(2026, 12, 6))) is False
    )
    assert db.chain_latest_price == {}


# ---------------------------------------------------------------------------
# The end-to-end regression the issue asked for
# ---------------------------------------------------------------------------


def test_every_loaded_chain_has_a_freshness_date(db, tmp_path, monkeypatch):
    """Issue #129: after an import run, EVERY chain must have a dated
    ``fold_runs`` row, or /v2/freshness/ reports null for it. This test
    fails if any chain directory ends up without a date.

    Falsification: on the pre-fix code process_chain never calls
    record_freshness, fold_runs stays empty and the assertion below fails
    for every chain.
    """
    chains = ["bipa", "dm", "spar", "zoocity"]
    for code in chains:
        _write_chain_dir(tmp_path, code)

    async def compute_stats(price_date):
        pass

    monkeypatch.setattr(importer, "compute_stats", compute_stats)

    failed = asyncio.run(importer._import(tmp_path, datetime(2026, 12, 6)))
    assert failed == []

    # The authoritative check: exactly one folded row per chain_id on the
    # import date — as many rows as chains, no chain left undated.
    # (_import passes a datetime; normalise to date for the comparison.)
    import_date = date(2026, 12, 6)
    folded_rows = [
        (key, row)
        for key, row in db.fold_runs.items()
        if row["verdict"] == "folded" and key[1].date() == import_date
    ]
    assert len(folded_rows) == len(chains), (
        f"expected one folded freshness row per chain ({len(chains)}), "
        f"got {len(folded_rows)}: {db.fold_runs!r}"
    )
    # And the endpoint replica must find a date for every chain id.
    for (chain_id, _), _row in folded_rows:
        latest, gate_verified = _endpoint_latest_folded(db, chain_id)
        # .date() normalises datetime (from _import) and date alike.
        assert latest.date() == import_date, f"chain {chain_id}: latest is {latest}"
        assert gate_verified is False, (
            f"chain {chain_id}: importer rows are ungated and must not "
            "claim gate_verified"
        )


def test_chain_load_writes_the_row_with_real_counts(db, tmp_path):
    """The freshness row must carry the publication's real numbers:
    prices_in = rows the file declared, n_stores = distinct stores among
    them — not the ON CONFLICT-inserted count (which is 0 on a re-import).
    """
    chain_dir = _write_chain_dir(tmp_path, "konzum", n_price_rows=4)
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    assert len(db.fold_runs) == 1
    row = next(iter(db.fold_runs.values()))
    assert row["verdict"] == "folded"
    assert row["prices_in"] == 4  # declared rows, stable across re-imports
    assert row["n_stores"] == 2  # S1 and S2 both appear in the file
    assert importer.UNGATED_TOKEN in row["gate_reason"]


def test_reimport_does_not_change_the_freshness_row(db, tmp_path):
    """add_many_prices is ON CONFLICT DO NOTHING: a re-import of unchanged
    data inserts nothing. The freshness row's prices_in must stay at the
    declared count (the publication itself), not drop to the inserted count.
    """
    chain_dir = _write_chain_dir(tmp_path, "spar", n_price_rows=3)
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    first = next(iter(db.fold_runs.values()))["prices_in"]

    # Simulate the rows already being present: add_many_prices inserts 0.
    async def zero_inserts(prices):
        return 0

    db.add_many_prices = zero_inserts
    asyncio.run(importer.process_chain(date(2026, 12, 6), chain_dir, barcodes={}))
    second = next(iter(db.fold_runs.values()))["prices_in"]
    assert first == second == 3


def test_process_prices_returns_a_summary(db, tmp_path):
    path = tmp_path / "prices.csv"
    path.write_text(
        PRICE_HEADER + "\n"
        "S1,P1,1.99,1.99,,,,\n"
        "S2,P2,2.99,2.99,,,,\n"
        "S1,P1,3.99,3.99,,,,\n",  # duplicate (store, product): last row wins
        encoding="utf-8",
    )
    summary = asyncio.run(
        importer.process_prices(
            date(2026, 12, 6),
            path,
            chain_id=1,
            store_map={"S1": 10, "S2": 11},
            chain_product_map={"P1": 20, "P2": 21},
        )
    )
    # Prices are NOT deduped within the file (the DB's ON CONFLICT handles
    # duplicate (store, product) pairs); declared counts accepted rows.
    assert summary.inserted == 3
    assert summary.declared == 3
    assert summary.stores == 2  # S1 and S2
