# Engineering playbook
Status: Proposed

Use product owner + Tech Lead + backend + AI + quality/platform responsibilities; one person may fill roles for portfolio, but do not claim team leadership exercised by this project. Work items carry business purpose, bounded scope, dependency, acceptance, verification and risk. Review architecture with C4 context/container views, threat model and ADR. RFC for cross-cutting or breaking changes, owner accepts ADR after evidence.

Every work item follows the [standards gate](WORK-ITEM-STANDARD-GATE.md); use the [reference register](STANDARDS-AND-CONVENTIONS.md) as a starting point, not an exhaustive compliance checklist. Record applicable control IDs and test evidence at the reviewed commit. Unavailable mandatory evidence blocks acceptance. Standards changes trigger impact review, not automatic dependency upgrades.

Python: src layout, uv lock, Ruff format/lint, mypy strict where practical, pytest, clear boundaries, async only for actual concurrent I/O, timeouts, explicit cancellation. Use stable schema versions, backward-compatible APIs and expand/contract migrations. Review official framework docs before selecting versions; no premature abstraction.

PR gates: lint, type check, unit, integration, contract, security and relevant eval regressions; required tests cannot silently skip. CI cheap deterministic checks first; expensive integration/evals explicit or scheduled when budget allows. Pin CI actions, scan dependencies/images, avoid secrets on untrusted PRs. Use one work item/branch and review risk-based diff. Human merge approval; do not assert branch protection configured until verified.

PoC -> MVP -> candidate gates in roadmap. Mentoring artifacts: short design walkthrough, review examples, onboarding notes, pair-programming checklist and incident postmortem template; actual mentoring outcomes not claimed. Weekly planning: clarify hypothesis, acceptance and risks; demo evidence, review failures and decide GO/HOLD/NO-GO. Vibe coding may explore disposable PoCs; no unchecked generated code in release.
