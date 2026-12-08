# Lane key-grep-68 report — test_key_not_in_git_tracked_files flaky ~1.7%

Issue: bureksirovic-web/cjena-crawler#68 (same repo as this PR).

## Root cause

`tests/test_users_register.py::test_key_not_in_git_tracked_files` generated a key
via `secrets.token_urlsafe(32)` (urlsafe alphabet includes `-`) and passed it to
`git grep -c --fixed-strings <key>` as a bare positional argument. On the ~1.7%
of draws where the key starts with `-`, git parsed it as an option → exit 129
(usage error) instead of the expected 1 (no match), and the test's
`assert result.returncode == 1` failed randomly.

Measured flake rate locally: 32/2000 = 1.60%.

## Fix

One-line change: pass the pattern with an explicit `-e` separator:

```python
["git", "grep", "-c", "--fixed-strings", "-e", key],
```

`-e` binds the following argument as the pattern, so a leading `-` is never
parsed as an option. No behaviour change for keys not starting with `-`.
(An earlier PR #74 added a `--` terminator for the same issue; `-e` is the
canonical, version-robust form requested by issue #68 and behaves identically
here — both yield exit 1 for leading-dash keys, exit 129 without either.)

## Test output

- `uv run pytest tests/test_users_register.py::test_key_not_in_git_tracked_files -q`
  → `1 passed` ×3 consecutive runs.
- Deterministic leading-dash-key proof (`evidence/key-grep-68/proof.txt`):
  old invocation → returncode 129; new `-e` invocation → returncode 1.
- Positive control: `git grep -c --fixed-strings -e "def generate_api_key" service/`
  → matches with exit 0, so `-e` still greps file contents (the invocation is
  not vacuous).

## Owned files

- `tests/test_users_register.py` (the fix)
- `key-grep-68-report.md`, `evidence/key-grep-68/*` (this report + proof)
