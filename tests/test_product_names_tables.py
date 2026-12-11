"""RC7-T1a (cjena-crawler#294): name-tables loader contract.

Red-pin discipline: these tests are written BEFORE
``service/product_names_tables.py`` exists; they fail at import and go
green with the loader. They pin the contract the ticket mandates:

* duplicate keys → clear error (ValueError);
* empty expansions/fields → clear error (ValueError);
* a missing file → empty table + exactly one WARNING log line, never a
  crash (``chain_tags.tsv`` is intentionally absent until a later epic
  part of #268 owns it);
* a valid TSV parses correctly: ``#`` comment lines are skipped, and a
  header row whose first field matches the column name is skipped;
* caching: a second load returns the SAME object (module-level cache
  keyed by path + file size + mtime; size is in the key because a file
  can be rewritten while retaining its mtime — Luna FIX on #361).

Fixtures are inline ``tmp_path`` files (ticket rule: the tests must NOT
depend on the real ``service/data/hr/`` files). No database, no network,
no crawl.
"""

import logging
import os
from pathlib import Path

import pytest

import service.product_names_tables as ntt

#: Table file names the loader reads, in contract order.
TABLE_FILES = ("abbrev_hr", "diacritics_hr", "keep_case", "chain_tags")


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Isolate every test from the process-level cache."""
    ntt.reset_cache()
    yield
    ntt.reset_cache()


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _valid_dir(tmp_path: Path) -> Path:
    """A directory holding all four tables in a valid form."""
    data = tmp_path / "hr"
    data.mkdir()
    _write(
        data / "abbrev_hr.tsv",
        "# comment line — skipped\n"
        "abbrev\texpansion\texample\n"
        "kikir.\tkikiriki\tKIKIR.MASL.CREA.350g\n"
        "det.\tdeterdžent\n",
    )
    _write(
        data / "diacritics_hr.tsv",
        "# comment line — skipped\n"
        "ascii\tcorrect\n"
        "maslac\tmaslač\n"
        "suncokretovo\tsuncokretovo\n",
    )
    _write(
        data / "keep_case.tsv",
        "# comment line — skipped\nUHT\nPET\nBIO\n",
    )
    _write(
        data / "chain_tags.tsv",
        "# tentative two-column shape (a later epic part owns this file)\n"
        "tag\tvalue\n"
        "promo\tAKCIJA\n",
    )
    return data


# ---------------------------------------------------------------------------
# Missing file → empty table + exactly one WARNING, never a crash
# ---------------------------------------------------------------------------


def test_missing_chain_tags_is_empty_with_single_warning(tmp_path, caplog):
    """chain_tags.tsv is intentionally absent until a later epic part."""
    data = _valid_dir(tmp_path)
    (data / "chain_tags.tsv").unlink()
    caplog.set_level(logging.WARNING)
    tables = ntt.load_tables(data)
    assert tables.chain_tags == {}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "chain_tags" in warnings[0].getMessage()


def test_missing_every_file_is_empty_tables_with_warnings(tmp_path, caplog):
    """An absent directory never crashes: every table degrades to empty."""
    caplog.set_level(logging.WARNING)
    tables = ntt.load_tables(tmp_path / "does-not-exist")
    assert tables.abbrev == {}
    assert tables.diacritics == {}
    assert set(tables.keep_case) == set()
    assert tables.chain_tags == {}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == len(TABLE_FILES)


# ---------------------------------------------------------------------------
# Duplicate keys / empty fields → clear errors
# ---------------------------------------------------------------------------


def test_duplicate_abbrev_key_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(
        data / "abbrev_hr.tsv",
        "abbrev\texpansion\texample\nkikir.\tkikiriki\nkikir.\tkikiriki drugacije\n",
    )
    with pytest.raises(ValueError, match="kikir"):
        ntt.load_tables(data)


def test_duplicate_diacritics_key_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(
        data / "diacritics_hr.tsv",
        "ascii\tcorrect\nmaslac\tmaslač\nmaslac\tkrivo\n",
    )
    with pytest.raises(ValueError, match="maslac"):
        ntt.load_tables(data)


def test_duplicate_keep_case_token_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(data / "keep_case.tsv", "UHT\nPET\nUHT\n")
    with pytest.raises(ValueError, match="UHT"):
        ntt.load_tables(data)


def test_empty_abbrev_expansion_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(data / "abbrev_hr.tsv", "abbrev\texpansion\texample\nkikir.\t\tx\n")
    with pytest.raises(ValueError, match="kikir"):
        ntt.load_tables(data)


def test_empty_diacritics_correct_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(data / "diacritics_hr.tsv", "ascii\tcorrect\nmaslac\t\n")
    with pytest.raises(ValueError, match="maslac"):
        ntt.load_tables(data)


def test_empty_chain_tag_value_is_rejected(tmp_path):
    data = tmp_path / "hr"
    data.mkdir()
    _write(data / "chain_tags.tsv", "tag\tvalue\npromo\t\n")
    with pytest.raises(ValueError, match="promo"):
        ntt.load_tables(data)


# ---------------------------------------------------------------------------
# Valid parse
# ---------------------------------------------------------------------------


def test_valid_tables_parse_correctly(tmp_path):
    data = _valid_dir(tmp_path)
    tables = ntt.load_tables(data)
    assert tables.abbrev == {"kikir.": "kikiriki", "det.": "deterdžent"}
    assert tables.abbrev_examples == {"kikir.": "KIKIR.MASL.CREA.350g"}
    assert tables.diacritics == {"maslac": "maslač", "suncokretovo": "suncokretovo"}
    # keep_case tokens are preserved verbatim (case included).
    assert tables.keep_case == frozenset({"UHT", "PET", "BIO"})
    assert tables.chain_tags == {"promo": "AKCIJA"}


def test_comments_and_headers_are_skipped_but_body_is_kept(tmp_path):
    """Only the FIRST non-comment line may be a header; it is skipped."""
    data = tmp_path / "hr"
    data.mkdir()
    _write(
        data / "diacritics_hr.tsv",
        "# leading comment\n"
        "ascii\tcorrect\n"  # header row: first field matches the column name
        "kikiriki\tkikiriki\n"
        "# a comment BETWEEN rows is also skipped\n"
        "deterdžent\tdeterđent\n",
    )
    tables = ntt.load_tables(data)
    assert tables.diacritics == {
        "kikiriki": "kikiriki",
        "deterdžent": "deterđent",
    }


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------


def test_cache_returns_the_same_object(tmp_path):
    data = _valid_dir(tmp_path)
    first = ntt.load_tables(data)
    second = ntt.load_tables(data)
    assert first is second


# ---------------------------------------------------------------------------
# Luna FIX on PR #361 (findings 2 and 3)
# ---------------------------------------------------------------------------


def test_cache_key_includes_size_not_only_mtime(tmp_path):
    """A file rewritten with its mtime restored must NOT serve stale rows.

    Luna finding 2: the cache stamp used only ``st_mtime_ns``, so a file
    changed while retaining its timestamp returned the stale parse. The
    key now includes the file size, so the rewritten (differently sized)
    file is a cache miss and re-parsed.
    """
    data = tmp_path / "hr"
    data.mkdir()
    keep = data / "keep_case.tsv"
    keep.write_text("UHT\nPET\n", encoding="utf-8")
    stat = keep.stat()
    assert ntt.load_tables(data).keep_case == frozenset({"UHT", "PET"})
    # Rewrite with DIFFERENT content, then restore the original mtime.
    keep.write_text("UHT\nPET\nBIO\n", encoding="utf-8")
    os.utime(keep, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    tables = ntt.load_tables(data)
    assert tables.keep_case == frozenset({"UHT", "PET", "BIO"})


def test_indented_comment_line_is_skipped(tmp_path):
    """A comment line with leading whitespace is a comment, not data.

    Luna finding 3: ``line.startswith("#")`` let "  # note" through as a
    data row (it leaked into keep_case as the token "# note"). Leading
    whitespace is stripped before the '#' check.
    """
    data = tmp_path / "hr"
    data.mkdir()
    _write(
        data / "keep_case.tsv",
        "  # indented comment — skipped\n"
        "UHT\n"
        "\t# tab-indented comment — skipped\n"
        "PET\n",
    )
    tables = ntt.load_tables(data)
    assert tables.keep_case == frozenset({"UHT", "PET"})


# ---------------------------------------------------------------------------
# Luna VERDICT FIX on PR #361 (head cd33a06): relative data_dir cache key
# ---------------------------------------------------------------------------


def test_relative_data_dir_cache_key_survives_cwd_change(tmp_path):
    """A relative ``data_dir`` must not serve a stale parse after a CWD change.

    Luna finding: ``load_tables`` used the caller-supplied ``data_dir``
    verbatim inside the cache key. Two different directories reachable
    through the SAME relative string, whose files share byte size and
    mtime, produce identical cache keys — so changing the working
    directory between two calls returned the stale object parsed from
    the first directory. The directory is now resolved to an absolute
    path before it keys the cache (and before any file read), making
    the key stable against CWD changes.

    Red-pin: against cd33a06 the second load returns the FIRST
    directory's object (identical key); after the fix it is a cache
    miss that parses the second directory.
    """
    base_a = tmp_path / "baseA"
    base_b = tmp_path / "baseB"
    for base, expansion in ((base_a, "VALUE"), (base_b, "OTHER")):
        subdir = base / "dirA"
        subdir.mkdir(parents=True)
        abbrev = subdir / "abbrev_hr.tsv"
        # Same byte length in both dirs (VALUE/OTHER are both 5 chars)
        # and the same mtime — only the parsed content differs.
        abbrev.write_text(f"kiki.\t{expansion}\tx\n", encoding="utf-8")
        os.utime(abbrev, ns=(1000, 1000))

    ntt.reset_cache()
    original_cwd = os.getcwd()
    try:
        os.chdir(base_a)
        first = ntt.load_tables(Path("dirA"))
        assert first.abbrev["kiki."] == "VALUE"

        os.chdir(base_b)
        second = ntt.load_tables(Path("dirA"))
        assert second.abbrev["kiki."] == "OTHER"
        assert second is not first
    finally:
        os.chdir(original_cwd)


# ---------------------------------------------------------------------------
# Luna VERDICT FIX on PR #361 (head ca4bd75): cached tables must be immutable
# ---------------------------------------------------------------------------


def test_cached_mappings_are_read_only_and_mutation_does_not_leak(tmp_path):
    """A caller must not be able to mutate a cached table in place.

    Luna finding: ``NameTables`` is ``@dataclass(frozen=True)``, which
    prevents attribute REBINDING but not dict mutation — the mapping
    fields were plain ``dict``s, so ``t.abbrev["HACK"] = "yes"`` mutated
    the cached object and leaked into every later ``load_tables()`` cache
    hit for the same key. The mappings are now read-only proxies
    (``types.MappingProxyType``): mutation raises ``TypeError`` and a
    later load is unaffected.

    Red-pin: against ca4bd75 the mutation succeeds silently (plain dict),
    ``pytest.raises(TypeError)`` fails, and the leaked key would show up
    in a subsequent cache hit.
    """
    data = _valid_dir(tmp_path)
    ntt.reset_cache()
    t1 = ntt.load_tables(data)

    # (a) every mapping field rejects mutation with TypeError.
    for field in ("abbrev", "abbrev_examples", "diacritics", "chain_tags"):
        mapping = getattr(t1, field)
        with pytest.raises(TypeError):
            mapping["HACK"] = "yes"  # type: ignore[index]

    # (b) a later load is unaffected: no leaked key, cache identity kept.
    t2 = ntt.load_tables(data)
    assert t2 is t1
    assert "HACK" not in t1.abbrev
    assert "HACK" not in t2.abbrev
