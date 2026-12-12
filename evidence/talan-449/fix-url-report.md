# Fix report — Luna FIX on PR #466: `_is_chain_url` port/userinfo rejection (issue #449)

**Lane:** fix-466-chain-url · **Branch:** `lane/talan-449` · **Pre-fix head:** b6146fa

## Finding (verified real, code-path evidence)

`crawler/store/talan.py` `_is_chain_url` (line 364 at b6146fa) gated which resolved
index URLs get fetched (called at line 281 in `get_index_page`):

```python
def _is_chain_url(self, url: str) -> bool:
    """True when the URL is HTTPS on the chain's own exact host."""
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and host in self.ALLOWED_HOSTS
```

`ALLOWED_HOSTS = {"ljekarnatalan.hr"}`. The check constrains scheme + hostname but
NOT port or userinfo: `https://ljekarnatalan.hr:8443/x` and
`https://user:pass@ljekarnatalan.hr/x` both PASS, so the crawler would connect to
a non-default port or with userinfo — an unexpected service on the chain's own host.

## Red-first test

`tests/test_talan.py::test_chain_url_rejects_non_default_ports_and_userinfo` asserts:
- True for `https://ljekarnatalan.hr/...` (canonical) and
  `https://ljekarnatalan.hr:443/...` (443 is the default HTTPS port);
- False for `https://ljekarnatalan.hr:8443/...` (non-default port),
  `https://user@ljekarnatalan.hr/...` and `https://user:pass@ljekarnatalan.hr/...`
  (userinfo).

Proven RED against pre-change code (b6146fa):

```
E       AssertionError: assert not True
E        +  where True = _is_chain_url('https://ljekarnatalan.hr:8443/cjenici/...csv')
1 failed in 0.25s
```

Raw output: `evidence/talan-449/red-before-fix.txt`.

## Fix

`_is_chain_url` now keeps the scheme + exact-host checks and additionally rejects:
- userinfo: `parts.username is not None or parts.password is not None`;
- any port other than None/443 (`parts.port in (None, 443)`); a malformed port
  (`ValueError` from `parts.port`) fails closed.

Docstring updated to mention port/userinfo rejection. `ALLOWED_HOSTS` and all other
behavior unchanged. No prod config, `/etc/cjena`, units, ports, live site or
`service/basket_opt.py` touched; no DB connections; no new Croatian display strings.

## Green

- New test: `1 passed` (`evidence/talan-449/green-after-fix.txt`).
- `tests/test_talan.py` full file: `23 passed`.
- Full suite `uv run pytest -q`: `3299 passed, 471 skipped, 0 failed` (194.53s).
- `ruff check crawler/store/talan.py tests/test_talan.py`: All checks passed.
- `ruff format --check` on the same files: already formatted.

## CHANGELOG

Entry added under [Unreleased] (top), following the repo's Luna-FIX entry pattern.
The lane pre-commit hook's `lane-owners` globs do not include `CHANGELOG.md`; the
commit follows the documented precedent (b6146fa, f973855) for the shared-file
exception and is noted on the PR.

## Push protocol

PR head re-fetched and re-checked immediately before push (`git fetch gh` +
`gh pr view 466 --json headRefOid`); pushed via `gh` remote only; verified with
`git ls-remote gh lane/talan-449` and `gh pr view 466 --json headRefOid`. No merge.
Head changed by this fix → Luna must re-review.