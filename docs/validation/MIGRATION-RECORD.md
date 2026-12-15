# V2 baseline migration record (Phase 0 closeout)

Purpose: pin the reproducible V2 deployment artifact per
`docs/design/migration-validation.md` §2. Rollback and equivalence work during
the refactor uses this record, not a moving branch. No production cutover is
authorized (ADR 0001 Amendment A.4); Ninox remains operational on this pinned
deployment throughout development.

Recorded: 2026-12-15.

## Source identity

- Commit: `62decf73ca081838edf8d545d21f2134133fc4cf` (main)
- Tag: `v2-final`
- Source snapshot: `codicil-2.0.0-src-62decf7.tar.gz` (git archive of the commit)
  - sha256 `be2154d4f90a01dd1bbbd959d5ef9cea767cfb7834e29c8861496d73d91bf539`

## Deployment artifacts

Location: `~/codicil-baseline/v2-final/` (maintainer host; move to the
designated backup volume before any cutover rehearsal).

- `codicil-2.0.0-py3-none-any.whl`
  - sha256 `927504fabd3200757a244ea5ce5cedaab6f0d83180ec24cf0e847ceff89bfa70`
  - built from the `lib/` tree of the pinned commit (`pip wheel`, no deps)
- `codicil-2.0.0-src-62decf7.tar.gz` (source snapshot, hash above)
- `pip-freeze.txt` (build/verification environment, 184 packages)

## Environment

- Python 3.14.10
- Git present on host; Herdr at `/usr/bin/herdr`
- Codicil requires Python >= 3.11 per `pyproject.toml`; runtime stdlib only

## Configuration scaffold identity (`codic init` output, shipped defaults)

- `capacity.toml` sha256 `bbefabef1b1913707f53b8b04ce628c6a5e5820122270a023130d29c7434a50f`
- `policy.toml` sha256 `6e636031ca8d551d1e47b228b3866631c1f716390003b471a55709c1cc46c1c2`
- `objectives.toml` sha256 `121f64eee7ac7216015150d505b480e97fe3780b9e32d99c57dd872949c34605`

## Policy identity note

The shipped defaults above are the artifact's configuration identity. The
live Ninox fleet's actual `capacity.toml`, `policy.toml`, and laws revisions
are captured at cutover rehearsal time on the live-state copy, per
`migration-validation.md` §3, and appended to this record then. They are not
copied here.

## Baseline test evidence

- `baseline-v2-final-tests.txt` (this directory): all 69 standalone test
  scripts executed against the pinned commit; 69 exit 0, zero failures.
  Captured 2026-12-15 on the build host.

## Usage

- Install for rehearsal/rollback: `python3 -m venv <dir> && pip install
  --no-deps ~/codicil-baseline/v2-final/codicil-2.0.0-py3-none-any.whl`
- Verify artifact: `sha256sum -c` against the hashes above before use.
