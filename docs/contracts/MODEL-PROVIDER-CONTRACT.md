# Model provider contract
Status: Proposed

Provider port accepts typed messages, tool schemas, structured output schema, model config, deadline and budget context. Returns structured content/tool requests, provider/model version, finish status, usage (nullable if unavailable), latency, request ID and normalized error. Streaming is optional and never a commit signal. Explicit capabilities: tool calling, schema adherence, streaming, context limit, embedding (separate port), data residency approval. Reject unsupported required capabilities.

Implement scripted deterministic fake first; one real provider after owner configuration. Additional providers only after shared contract tests. Route by capability, privacy, configured budget, quality and latency. Fallback only to approved providers meeting same policy; never weaken data boundary or schema. Reserve budget before dispatch, reconcile actual usage; unknown cost remains unknown. Log metadata, not raw prompts by default. Retry transient failures with bounds; do not duplicate mutating tool calls. Provider-specific SDK types remain inside adapters.

Benchmark same versioned dataset, prompts, tool schemas, seed where supported, and scoring rubric. Record model/version/date/configuration, failures, repetitions, cost source and latency distribution. Compare LangGraph against OpenAI Agents SDK on a small isolated workflow; neither framework is accepted before evidence and owner decision.
