"""Tests for the OFF product-page parsing in scripts/photo_store_dryrun.py.

Luna FIX round 5 (PR #395) finding 2: the old code matched the ``x:image``
meta with two hand-rolled REGEXES that only recognised DOUBLE-quoted,
lower-case attributes. A valid single-quoted or differently-cased HTML
attribute silently appeared to have "no image", so the dry run skipped
products OFF actually had. The fix parses the page with an HTML parser and
matches attributes case-insensitively; these tests pin that behaviour.

No test touches the live network (httpx.MockTransport).
"""

from __future__ import annotations

import sys
from pathlib import Path

import httpx

from crawler.store.locator import LocatorHttp

EAN = "9008700124195"
OFF_PAGE_URL = f"https://world.openfoodfacts.org/product/{EAN}"


def _page_transport(body: str):
    """MockTransport serving ``body`` for the OFF product page and an
    allow-all robots.txt for the host."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if str(request.url) == OFF_PAGE_URL:
            return httpx.Response(200, text=body)
        return httpx.Response(404, text="not found")

    return httpx.MockTransport(handler)


def _http(body: str) -> LocatorHttp:
    return LocatorHttp(log_path=None, transport=_page_transport(body), min_interval=0)


# ---------------------------------------------------------------------------
# Finding 2 — the REAL bug: single-quoted / differently-cased attributes.
# These fail against the old double-quoted-only regexes.
# ---------------------------------------------------------------------------


def test_single_quoted_x_image_is_found():
    """``name='x:image'`` (single quotes) must be found — the old regex only
    matched double quotes and silently returned no image."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        "<meta name='x:image' content='https://images.openfoodfacts.org/a.jpg'>"
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/a.jpg"


def test_uppercase_meta_tag_and_attrs_are_found():
    """``<META NAME="X:IMAGE" CONTENT=...>`` (upper-case tag + attribute
    names) must be found — HTML attribute names are case-insensitive."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<META NAME="X:IMAGE" CONTENT="https://images.openfoodfacts.org/b.jpg">'
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/b.jpg"


def test_content_before_name_is_found():
    """Attribute ORDER must not matter (content attr listed before name)."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<meta content="https://images.openfoodfacts.org/c.jpg" name="x:image">'
        "</head></html>"
    )
    url = dryrun.resolve_off_image_url(EAN, _http(body))
    assert url == "https://images.openfoodfacts.org/c.jpg"


def test_no_image_meta_returns_none():
    """A page with no x:image meta yields None (regression guard)."""
    from scripts import photo_store_dryrun as dryrun

    body = "<html><head><title>no image here</title></head></html>"
    assert dryrun.resolve_off_image_url(EAN, _http(body)) is None


# ---------------------------------------------------------------------------
# Finding 1 (dry-run side) — the licence version must come from the page's
# actual <meta itemprop="license">, not a hardcoded string.
# ---------------------------------------------------------------------------


def test_parse_off_meta_extracts_image_and_licence():
    """The HTML parser returns BOTH the image URL and the licence URL from
    the page's actual metadata."""
    from scripts.photo_store_dryrun import parse_off_meta

    body = (
        "<html><head>"
        '<meta name="x:image" content="https://images.openfoodfacts.org/a.jpg">'
        '<meta itemprop="license" content="https://creativecommons.org/licenses/by-sa/4.0/">'
        "</head></html>"
    )
    image_url, licence_url = parse_off_meta(body)
    assert image_url == "https://images.openfoodfacts.org/a.jpg"
    assert licence_url == "https://creativecommons.org/licenses/by-sa/4.0/"


def test_parse_off_meta_case_insensitive_licence():
    """The licence meta is matched case-insensitively too."""
    from scripts.photo_store_dryrun import parse_off_meta

    body = (
        "<html><head>"
        '<meta ITEMPROP="LICENSE" CONTENT="https://creativecommons.org/licenses/by-sa/3.0/">'
        "</head></html>"
    )
    _image, licence_url = parse_off_meta(body)
    assert licence_url == "https://creativecommons.org/licenses/by-sa/3.0/"


def test_parse_off_meta_missing_licence_is_none():
    from scripts.photo_store_dryrun import parse_off_meta

    body = '<html><head><meta name="x:image" content="https://x/a.jpg"></head></html>'
    image_url, licence_url = parse_off_meta(body)
    assert image_url == "https://x/a.jpg"
    assert licence_url is None


def test_resolve_off_metadata_returns_image_and_licence():
    """End-to-end: resolve_off_metadata returns the (image, licence) pair
    from a real-shaped OFF page."""
    from scripts import photo_store_dryrun as dryrun

    body = (
        "<html><head>"
        '<meta name="x:image" content="https://images.openfoodfacts.org/a.jpg">'
        '<meta itemprop="license" content="https://creativecommons.org/licenses/by-sa/4.0/">'
        "</head></html>"
    )
    result = dryrun.resolve_off_metadata(EAN, _http(body))
    assert result is not None
    image_url, licence_url = result
    assert image_url == "https://images.openfoodfacts.org/a.jpg"
    assert licence_url == "https://creativecommons.org/licenses/by-sa/4.0/"


# ---------------------------------------------------------------------------
# Luna FIX round 6 (PR #395): the --root guard must reject ANY root inside
# /tmp (resolved prefix), not just /tmp itself (string equality). The old
# guard let ``--root /tmp/photos`` through and wrote images under /tmp.
# ---------------------------------------------------------------------------


def _main_rc(monkeypatch, tmp_path: Path, root: str) -> int:
    """Run the dry-run CLI against an empty CSV with --dry-db so no
    network, DB or photo bytes are involved; return its exit code."""
    from scripts import photo_store_dryrun as dryrun

    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("barcode\n")
    monkeypatch.setattr(
        sys,
        "argv",
        ["photo_store_dryrun.py", "--root", root, "--csv", str(empty_csv), "--dry-db"],
    )
    return dryrun.main()


def test_dryrun_main_rejects_root_inside_tmp(monkeypatch, tmp_path):
    """--root /tmp/photos must be rejected (Luna round 6): the old guard
    compared strings and only rejected /tmp itself."""
    assert _main_rc(monkeypatch, tmp_path, "/tmp/photos") == 2


def test_dryrun_main_rejects_tmp_root_itself(monkeypatch, tmp_path):
    """/tmp itself stays rejected (keep covered)."""
    assert _main_rc(monkeypatch, tmp_path, "/tmp") == 2


def test_dryrun_main_rejects_repo_root(monkeypatch, tmp_path):
    """A root inside the repository stays rejected (issue #388 item 1)."""
    repo_root = str(Path(__file__).resolve().parents[1])
    assert _main_rc(monkeypatch, tmp_path, repo_root) == 2
