# Work item standards gate
Status: Proposed for owner acceptance. Required by AGENTS.md after approval.

## Definition of Ready (before coding)
For each work item record:
- ID, base SHA, objective, dependency status, PRD/ADR/contract references, permitted paths and explicit non-goals.
- Applicable STD control IDs, exact official source URL/version/section, date checked, applicability and required implementation behavior. Record N/A with reason; distinguish external requirement, official recommendation and local choice.
- Simpler alternatives and rationale; identify compatibility, security, privacy, concurrency, cost and operational impacts proportionate to risk.
- Acceptance tests with expected outcomes, command list, negative cases and test environment. No paid/live execution without owner approval.
- Unresolved questions and proposed deviations, owner decision, and GO/HOLD/NO-GO. Unavailable mandatory source/evidence is BLOCKED.

## Definition of Done (after coding)
Review actual diff against planned controls and accepted scope. Run relevant tests/checks at reviewed head, capture command exit codes, actual counts and evidence references. Inspect idiomatic APIs and failure paths, dependency lock, secret exposure, security and traceability. Record actual outcomes per control (PASS/FAIL/NOT RUN/BLOCKED or N/A with rationale). Do not equate lint PASS with security or standard compliance. No required gate may remain failed, not run or blocked. Do not claim certification or measured performance without evidence. Owner reviews deviations and accepts work item; never auto-merge or start the next item.

## Copyable report
```text
Work item / base SHA / reviewed HEAD:
Objective / permitted paths / non-goals:
Requirements / ADRs / dependencies:
Control ID | Source URL + version/section | Applicability | Planned behavior | Test/evidence | Status
Alternatives / compatibility / security / risks:
RED / GREEN / REFACTOR evidence:
Commands + exit codes + actual counts:
Scope/diff review:
Deviations / unresolved risks / owner decisions:
Verdict GO / HOLD / NO-GO:
Next item (not started):
```
## Escalation
External law/security requirements and explicit owner constraints cannot be bypassed by project rules. Applicable standards and official conventions inform design; an accepted ADR may justify a documented deviation from non-mandatory guidance, never silently overwrite a mandatory requirement. Agent-invented rules are proposals only. Reuse existing controls rather than creating a new process or dependency on every item. Do not change this gate without explicit owner approval.
