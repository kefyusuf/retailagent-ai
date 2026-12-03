# Evaluation and benchmark strategy
Status: Proposed; no measured results

Separate deterministic tests (pytest, real PostgreSQL integration, contract, security, E2E, crash tests) from stochastic model evaluation. CI uses scripted fake, no paid calls. Paid evaluation is explicitly triggered with approved cap, records model/prompt/tool versions and uses held-out test set. Never tune on held-out set; version changes and dataset splits. Human review calibration for subjective rubric; LLM judges supplementary, not sole authority.

Start with 30 golden cases in M3-M5; expand to 200 before MVP gate: tool 40, retrieval 40, business 40, security 30, recovery 30, ambiguity 20. Tag locale, scope, expected tool/result/invariant, policy version, expected refusal, dataset split. Security/recovery cases have deterministic oracle. Store raw test outcome metadata and aggregate denominators; failures/timeouts count as failures.

| Metric | Proposed target / definition |
|---|---|
| Critical deterministic tests | 100% pass; no skipped required cases |
| Core domain branch coverage | >=90%, measured on domain package |
| Task success | >=90% of held-out valid tasks satisfy oracle |
| Tool selection | >=95% expected required/forbidden tool criteria |
| Structured output | >=99% first model response requiring structured output is schema-valid (include malformed, missing and timed-out responses in denominator) (report retries separately) |
| Recall@5 | >=90% mean relevant chunk recall on labeled queries |
| Grounded answers | >=95% supported claims per adjudicated answer rubric; report denominator |
| Unauthorized effect / duplicate effect | zero in tested cases |
| Recovery | 100% tested required scenarios reach safe reconciled outcome |
| p95 read / workflow | <=10s / <=45s active execution; report provider and concurrency |
| p95 non-LLM API | <=300ms under declared load profile |

Run fixed input snapshots, warm/cold profiles, report p50/p95 and sample count; repeated stochastic trials (>=3 per selected case) with configuration and confidence caveats. Cost per successful task includes failed/retried calls; unknown pricing not zero. Compare rule-based baseline, single-agent and multi-agent on same task suite; justify added agents only if benefit measured. Framework comparison: checkpoint recovery, human approval, contracts, complexity, latency and cost. Publish actual numerator/denominator, dataset split, locale breakdown, uncertainty and failure categories; do not claim 99% confidence from a small sample. Establish an explicit evaluation sample size per metric before the run and report confidence intervals where meaningful. Thresholds are project hypotheses, not external standards. M6 compares the two orchestration designs/frameworks on a fixed representative subset; no requirement to deploy a second framework. Store reports under evals/experiments when run. No benchmark invented or claimed before evidence.
