# Operations, reliability and deployment
Status: Proposed

Local: Docker Compose, PostgreSQL with pgvector, API and worker; separate optional observability profile. WSL2 Linux filesystem recommended. Secrets via local ignored env or secret manager. No exposed default credentials. Health endpoints separate liveness from readiness; readiness checks required dependencies. Worker heartbeat, leases, graceful shutdown and bounded concurrency. Use migration job, not concurrent automatic schema mutation from workers.

Telemetry: OpenTelemetry spans for run/step/tool/model/DB, correlation IDs, workflow/prompt/model versions, normalized errors, usage/cost (nullable), approval wait and active duration. Metrics: run outcomes, p95 latency, queue depth/age, retries, unknown outcomes, duplicate attempts, unauthorized attempts, token/cost per successful task, retrieval quality. Avoid run ID as metric label; redact payloads; traces restricted. Langfuse optional after core stable; pin supported semantic conventions.

Recovery drills: worker crash before action, after commit before checkpoint, lost response, duplicate dispatch, stale approval, DB outage, provider timeout. Reconcile via durable action key; never blindly retry an ambiguous mutation. Quarantine unknown states; operator runbook requires inspection and evidence, not direct DB edits. Test restore with synthetic backup. Proposed candidate RPO <=15min and RTO <=60min only after measured drill; otherwise NOT VERIFIED.

Candidate AWS: ECS Fargate API/worker, RDS PostgreSQL with supported pgvector, S3, ECR, ALB, Secrets Manager, IAM least privilege, private networking, CloudWatch/OTel; Redis/ElastiCache only when justified. Bedrock optional approved provider. Terraform plan and cost estimate before deployment; no paid resources without owner approval. Rollback image and compatible schema; destructive migrations require backup and separate plan. Cloud blueprint is not deployment evidence.
