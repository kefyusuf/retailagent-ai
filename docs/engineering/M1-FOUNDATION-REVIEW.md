# M1 foundation review

Status: **M1 closed** — owner accepted M1 and the `foundation-gate` push run on merged `main` passed (see Main-branch closure below). Nothing here claims full OWASP ASVS, SLSA or production readiness.

Sources checked 2026-12-04. Work item: issue #14, PR #15. Base: `main` at `d00ed6f1009dc4788177d203bf8712ad265fc2b3`.

## Work item traceability

| Item | Acceptance (WORK-ITEMS.md) | PR / merge | Evidence |
|---|---|---|---|
| M1-01 | lockfile and local check commands pass | #3 / `bf327df` | uv lock, pytest, ruff, mypy, build, isolated wheel import |
| M1-02 | endpoint and error contract tests | #5 / `bdb417e` | health probes, RFC 9457 problem details tests |
| M1-03 | migration from empty DB and integration test | #7 / `57765e1`, remediation #9 / `31aad40` | real PostgreSQL 17.12 integration, owned disposable project, container identity continuity |
| M1-04 | valid/invalid token and deny-by-default tests, no deployable test bypass | #11 / `b23281b` | RS256 JWT verification, strict scope and bearer syntax, deny-all policy, review round fixes |
| M1-03 follow-up | bounded cleanup when provisioning fails | #13 / `d00ed6f` (issue #12) | ownership-gated cleanup spies |
| M1-05 | actual CI evidence; owner M1 gate | #15 (issue #14) | this document; GitHub Actions runs below |

Counts reported in earlier PRs were measured on their own heads. They are not carried forward; the combined counts below were measured on the merged base and the M1-05 head.

## M1-05 verification

### Local combined baseline on `d00ed6f` (Windows, Python 3.13.15, uv 0.13.5)

| Command | Exit | Result |
|---|---|---|
| `uv lock --check` | 0 | lock current |
| `uv sync --locked` | 0 | |
| `uv run --locked pytest -q` | 0 | 276 passed, 5 deselected |
| `uv run --locked ruff check .` / `ruff format --check .` | 0 / 0 | clean |
| `uv run --locked mypy src` | 0 | no issues in 11 source files |
| `uv build` | 0 | wheel + sdist |
| `uv run --locked pytest -m integration -q` | 0 | 5 passed, real PostgreSQL 17.12 |

### Captured-container continuity gap (issue #14 prerequisite)

`provision()` passed the pre-capture target (empty container ID) to failure cleanup, so cleanup could adopt a different, correctly labelled container that replaced the captured one.

- RED: `test_captured_container_replaced_later_is_never_adopted_for_cleanup` (sequence spy: captured `CID`, later observations `OTHER_CID`) failed because `compose down` ran (1 failed, 49 passed in the fixture module).
- GREEN: cleanup now treats a captured ID as authoritative and never rebinds it; mismatch retains resources and reports both IDs. Full suite 277 passed, 5 deselected. The existing owned wrong-port cleanup test still passes.
- Before capture (failed `up`), ownership rests on the unique-project preflight plus project/service label and project-wide container checks. A time-of-check/time-of-use window remains between the check and `compose down`; it is acceptable for isolated local and hosted runners and is not general orchestration.

### GitHub Actions

Workflow `.github/workflows/ci.yml`, job/check `foundation-gate`, runner `ubuntu-24.04`, 15-minute job timeout.

| Run | Event | PR head | Tested (merge) SHA | Result |
|---|---|---|---|---|
| [47322922444](https://github.com/kefyusuf/retailagent-ai/actions/runs/47322922444) | pull_request | `ab16234` | `f409498` | success (first run) |
| [47323214764](https://github.com/kefyusuf/retailagent-ai/actions/runs/47323214764) | pull_request | `ff17ab4` | — | **success despite an intentionally failing test**: defect found |
| [47323499866](https://github.com/kefyusuf/retailagent-ai/actions/runs/47323499866) | pull_request | `bd1f3f5` | `358dff0` | failure, as intended: unit step failed (1 failed, 277 passed), later gates skipped, evidence still uploaded |
| [47323742640](https://github.com/kefyusuf/retailagent-ai/actions/runs/47323742640) | pull_request | `5b1d7e8` | `a3c5700` (tree `8fb0fb2`) | success after the probe was reverted |

Failure propagation finding: without an explicit shell, GitHub runs steps with `bash -e`, without `pipefail`, so `pytest ... | tee` hid a failing test (run 47323214764). The workflow now sets `defaults.run.shell: bash` (`bash --noprofile --norc -eo pipefail`), confirmed in the logs. The probe test was added only to prove this, then reverted. No real test was weakened.

Final green run (47323742640, attempt 1): uv 0.13.5, Python 3.13.15, Docker 28.0.4, Compose 2.38.2. Unit 277 passed, 5 deselected; integration 5 passed (real PostgreSQL, explicit marker); audit found no known vulnerabilities in 42 packages; wheel 0.1.0 imported from an isolated venv; `/health/live` 200 and `/health/ready` 503 (no database configured). Evidence artifact `foundation-evidence-a3c5700…` is 5.5 KB with 7-day retention and holds summary, test output, JUnit XML and the audit result. It contains no credentials, database URL or environment dump; this was checked by inspecting the downloaded artifact.

A `pull_request` run tests GitHub's merge commit, not the PR head; both SHAs are recorded. The `push` run on `main` after merge has not happened yet.

### Action pins (verified against upstream on 2026-12-04)

| Action | Release | Commit SHA | Signature |
|---|---|---|---|
| `actions/checkout` | v7.0.1 (latest) | `3d3c42e5aac5ba805825da76410c181273ba90b1` | GitHub-verified |
| `astral-sh/setup-uv` | v10.4.2 (latest) | `36300bab3f61b84e19f32b6bd26b7897f3c7e951` | GitHub-verified |
| `actions/upload-artifact` | v7.0.2 (latest) | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` | GitHub-verified |

Each SHA was resolved from the release tag (annotated tags dereferenced) through the GitHub API of the upstream repository.

### Dependency audit

Mechanism: `uv audit` (uv 0.13.5, OSV service), chosen over adding pip-audit because it needs no new dependency and audits `uv.lock` directly. It reads the locked runtime and dev dependencies resolved for `x86_64-unknown-linux-gnu`, Python 3.13 (`--locked`, no re-resolution, no `--ignore`). A local probe with a known-vulnerable package (`jinja2==2.10`) returned exit 1, so findings fail the gate. Result: 42 packages, no known vulnerabilities.

Not scanned: other platforms (Windows/macOS wheels), the build backend toolchain (uv_build), the uv and Python binaries, the PostgreSQL container image and the runner OS. `uv audit` is marked experimental in uv 0.13.5; its interface may change.

## Standards applicability (M1-05)

| Standard | Requirement / section | Evidence | Status |
|---|---|---|---|
| STD-01/02 uv | [GitHub integration guide](https://docs.astral.sh/uv/guides/integration/github/), [locking and syncing](https://docs.astral.sh/uv/concepts/projects/sync/) | `setup-uv` with pinned uv and Python, `uv lock --check`, `uv sync --locked`, `--locked` runs | PASS |
| STD-02 pytest | explicit marker selection | default excludes `integration`; CI runs `-m integration` explicitly; collecting no tests fails the step | PASS |
| STD-06 GitHub secure use | [secure use reference](https://docs.github.com/en/actions/reference/security/secure-use): full-SHA pins, least privilege, untrusted input | SHA pins, `contents: read` at workflow and job level, `persist-credentials: false`, PR fields passed via `env`, not interpolated in scripts; no `pull_request_target` or `workflow_run` | PASS |
| STD-06 OWASP CI/CD | [GitHub Actions cheat sheet](https://cheatsheetseries.owasp.org/cheatsheets/GitHub_Actions_Security_Cheat_Sheet.html) | as above; no secrets; no self-hosted runner; no caching | PASS |
| STD-06 NIST SSDF | PW.4/PW.7 (verify third-party components, test code), PS.3 (retain provenance data) | dependency audit, SHA-bound evidence artifact | PARTIAL: no signed provenance or attestation |
| STD-04/13 Docker | [compose down](https://docs.docker.com/reference/cli/docker/compose/down/) | ownership-gated cleanup, no `-v`, no prune; CI volumes vanish with the disposable VM | PASS (local/CI scope) |
| SLSA, signing, deployment | — | out of scope | N/A |
| [Billing](https://docs.github.com/en/actions/concepts/billing-and-usage) / [limits](https://docs.github.com/en/actions/reference/limits) | standard hosted runner use on a public repository | one standard Linux job, no larger runners; artifacts ~5.5 KB, 7 days | PASS as observed; the owner's plan settings were not inspected |

Local choices (not standards): `ubuntu-24.04`, 15-minute job timeout, 8-minute integration and 4-minute smoke step timeouts, 7-day artifact retention, no dependency cache.

## Security limitations carried into M2

- Identity: a single static RSA public key; no JWKS, rotation, revocation, external IdP, TLS or sender-constrained tokens. Runtime authorization policy is deny-all.
- Database: a single local owner role; least-privilege migration and runtime roles are not implemented. Readiness does not check schema or migration state.
- Everything is local only: no deployment and no production data.
- CI: `uv audit` is experimental and covers only the locked Linux/Python 3.13 set. Evidence is not signed. `foundation-gate` is not yet a required status check; the owner decides this in the repository settings or a ruleset.
- Fixture: TOCTOU window between the ownership check and `compose down`. A failed `up` that leaves only a network is retained for manual review.

## Main-branch closure

PR #15 was merged as `main` = `1f7427cb8b46b1b12867db7d0388d4e8466b33b2` (tree `ceeb96ecbee90ed430456e92976aa8d0f8f9fb47`, identical to the reviewed PR head `766de06`). Push run [47326386021](https://github.com/kefyusuf/retailagent-ai/actions/runs/47326386021) on that commit: conclusion success, every step success. Counts extracted from its log: unit 277 passed, 5 deselected; integration 5 passed (real PostgreSQL); audit no known vulnerabilities in 42 packages; `/health/live` 200, `/health/ready` 503 without a database. The owner accepted M1 when authorizing M2-01 (issue #16). `foundation-gate` is not verified here as an enforced required check; that remains an owner setting.

## Owner gate (completed)

1. Review and merge PR #15 (the PR is not merged by the agent).
2. Confirm the `push` run of `foundation-gate` on the merged `main` SHA succeeds.
3. Optionally make `foundation-gate` a required status check for `main`.
4. Accept M1. Only then may M2-01 start.
