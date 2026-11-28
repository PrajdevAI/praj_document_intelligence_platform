# EGM-Lite Checklist — Close Pre-Implementation Architecture Gaps

_Task:_ Resolve the 15 implementation-level gaps identified in the Section 1 critique before Phase 0 of the Praj Document Intelligence Platform begins.

_Scope:_ Specification and design document updates only. Deliverables are edits to
[`Praj_Document_Intelligence_Project_Book.md`](./Praj_Document_Intelligence_Project_Book.md)
and the independent review doc, plus a small number of empirical tests scheduled for Phase 0. No production code is written at this stage.

_Review baseline_ (for later diff review): current state of
[`Praj_Document_Intelligence_Project_Book.md`](./Praj_Document_Intelligence_Project_Book.md) (as of 2026-11-24, 24,008 bytes) and
[`_extracted.txt`](./_extracted.txt) (1,035 lines) — plus any inline-image / diagram changes under [`_media/`](./_media/).

_Resolved:_ 2026-11-25 — all 23 tasks closed as specification edits. L1–L4 scheduled as Phase 0 verification tasks in Ch.9 (require AWS / external access, out of scope for autonomous session).

_Second hardening pass (2026-11-28)._ Nine Critical + eighteen High findings
from the 2026-11-28 EGM swarm that the first hardening pass marked
"deferred-to-operator" were re-worked under the stricter in-harness rule
(pure code / JSON / YAML / migration lands here; only `deploy.ps1 -Action
apply` and live Postgres `alembic upgrade head` remain operator-side).
Full disposition in Project Book Ch.8 "Second hardening pass —
pipeline execution-ready (2026-11-28)".

The A–L rows below are documentation-level items and remain `[x]`; the
X1–X15 / H-* findings tracked in Ch.8 are separate from this A–L scope.

---

## A. Measurement & accuracy claims

- [x] **A1 — Golden-set sizing + labelling protocol.** Resolved in `Praj_Document_Intelligence_Project_Book.md` Ch.6 "Golden-set sizing and labelling protocol (A1)" — per-kind sizing (150/150/100/80/80), double-labelling, κ ≥ 0.85, third-reviewer dispute resolution.
- [x] **A2 — Customer-facing accuracy number is one number.** Resolved in Ch.6 "Customer-facing accuracy is one number (A2)" and `_extracted.txt` note near Phase 0 exit-test — full-pipeline per-field auto-accept accuracy is the single reported number.
- [x] **A3 — Classifier F1 is a Phase 0 gated metric.** Resolved in Ch.4 Step 2 "Classifier specification (A3)" (Claude 3 Haiku, macro-F1 ≥ 0.95 per kind, unknown-rate < 5%) and Ch.9 Phase 0 benchmark row.

## B. Pointer extraction contract

- [x] **B1 — Multi-block-span contract.** Resolved in Ch.4 Step 4 "Pointer extraction output contract (B1)" and `_extracted.txt` note after Claude Citations paragraph — `{block_ids:[...], join:<rule>}` with example.
- [x] **B2 — Semantic-field-mismatch mitigation.** Resolved in Ch.4 Step 4 "Semantic-field-mismatch mitigation (B2)" and `_extracted.txt` evidence section — label-proximity + field-locality guards, advisory for relaxed, blocking for strict and un-tiered.
- [x] **B3 — Fragmented numbers/dates concat rule.** Resolved in Ch.4 Step 4 "Fragmented numbers and dates — deterministic concat rule (B3)" — `concat_none` / `concat_whitespace` / `sum` / `pick_first` rules defined.

## C. Promotion gate / golden-set drift

- [x] **C1 — Test-set refresh policy.** Resolved in Ch.6 "Test-set refresh policy (C1)" — 90-day rolling 20% refresh, double-label κ protocol, prior promotion decisions remain valid, re-promotion required at 50% refresh.
- [x] **C2 — DSPy data-split invariant.** Resolved in Ch.6 "DSPy data-split invariant (C2)" — SQL-enforced `split` column hashed from `(tenant_id, file_hash)`, DB-level constraint prevents DSPy reading test/retired.

## D. Recovery ladder operational holes

- [x] **D1 — Multi-failure priority.** Resolved in `_extracted.txt` note after recovery-ladder rules — five-way priority list, serial execution, OCR-call deduplication.
- [x] **D2 — Per-document spend-cap enforcement.** Resolved in `_extracted.txt` note after D1 — post-call enforcement with pre-call estimate guard, branches share one cap, Instructor retries count.
- [x] **D3 — Dual-read independence is measured, not assumed.** Resolved in `_extracted.txt` note at dual-read row and Ch.9 Phase 0 benchmark row — Pearson correlation ≤ 0.3 pass criterion.

## E. Idempotency & reprocessing

- [x] **E1 — Reprocess-under-schema-vN primitive.** Resolved in `_extracted.txt` note after file-hash-dedupe row — distinct primitive keyed on `(tenant_id, file_hash, schema_version)`, auto/on-approval/never tenant flag.
- [x] **E2 — Dedupe scope is per-tenant.** Resolved in `_extracted.txt` note after E1 — SQL composite unique constraint + explicit cross-tenant deny.

## F. Human-review UX contract

- [x] **F1 — Review UI contract.** Resolved in Ch.4 Step 7 "Review UI contract (F1)" — ≤ 300 ms evidence-crop latency, keyboard-first bindings, bulk-confirm for relaxed-tier, senior/junior gradient on strict-tier.
- [x] **F2 — Reviewer timeout / escalation policy.** Resolved in `_extracted.txt` note after review-queue-age alert — tiered SLA, 50/100/150/200% escalation, 48h callback-token lifetime.
- [x] **F3 — Reviewer calibration set & onboarding gate.** Resolved in Ch.6 "Reviewer calibration set and onboarding gate (F3)" — 30-doc per-kind calibration set, 0.95/0.90 per-field thresholds, uncalibrated corrections saved but excluded from candidate generation.

## G. Instructor + Bedrock & DSPy pinning

- [x] **G1 — Instructor ↔ Bedrock Structured Outputs smoke test criteria + Plan B.** Resolved in Ch.5 "Instructor ↔ Bedrock Structured Outputs smoke test (G1)" and `_extracted.txt` Instructor note — 20-fixture test, three pass criteria, MD_JSON Plan B, retry tokens count against spend cap.
- [x] **G2 — Model upgrade triggers DSPy re-compile.** Resolved in Ch.6 "Model upgrade triggers DSPy re-compile (G2)" and `_extracted.txt` Model Change Control note — invalidation markers, re-compile per tuple, 14-day grace window on prior model.

## H. Privacy / PII / cross-tenant policy

- [x] **H1 — PII masking default-on for structurally sensitive doc kinds.** Resolved in Ch.7 "PII masking default-on (H1)" and `_extracted.txt` sensitive-data row — default-on for `pii_structural`, legal-reviewed opt-out only.
- [x] **H2 — Cross-tenant global-rule opt-in mechanism.** Resolved in Ch.7 "Cross-tenant global-rule opt-in (H2)" and `_extracted.txt` correction-memory-leak note — two-role approval (platform-admin + legal-reviewer), scope, 14-day shadow, `global_rule_audit` table.
- [x] **H3 — Per-tenant Bedrock inference-profile allowlist.** Resolved in `_extracted.txt` Data-residency note — per-tenant allowlist with IAM guard-rail policy on the Bedrock call role.

## I. Cost attribution plumbing

- [x] **I1 — Cost-attribution emission layer design.** Resolved in Ch.9 Phase 1 row "Phase 1 sub-project (I1)" and `_extracted.txt` cost-tracking note — custom CloudWatch metrics, allocation tags, nightly aggregation, ±5% reconciliation acceptance test, 1–2 week sub-project.

## J. DR / throughput / capacity

- [x] **J1 — Write a DR plan.** Resolved in Ch.7 new "Continuity (J1 — disaster recovery)" section — per-service RTO/RPO table, 35-day warm + 365-day cold retention, Object Lock vault in separate account, quarterly failover rehearsal.
- [x] **J2 — Capacity-scenario planning before the volume number is known.** Resolved in Ch.9 "Capacity scenarios before volume is known (J2)" and `_extracted.txt` Open Decision #1 note — low/med/high scenarios with Bedrock TPM, SQS, Textract implications; sustained-80%-for-7-days trigger.

## K. Evidence-pack export contract

- [x] **K1 — Evidence-pack export contract.** Resolved in Ch.5 "Evidence-pack export contract (K1)" and `_extracted.txt` evidence-pack note — signed ZIP, hash chain, KMS asymmetric signature, `praj-verify` CLI.

## L. Unverified external contracts — require empirical verification

- [x] **L1 — [⚠️ UNVERIFIED]** Scheduled in Ch.9 "Unverified external contracts" table — Phase 0 bounding-box verification task, owner ML engineer, needs GPU SageMaker async endpoint. **Not verified in this session (out of scope).**
- [x] **L2 — [⚠️ UNVERIFIED]** Scheduled in Ch.9 "Unverified external contracts" table — Phase 0 schema compile + 24h cache verification, owner platform engineer, needs AWS Bedrock access. **Not verified in this session (out of scope).**
- [x] **L3 — [⚠️ UNVERIFIED]** Scheduled in Ch.9 "Unverified external contracts" table — LICENSE confirmation, owner platform lead + legal. **Not verified in this session (out of scope).**
- [x] **L4 — [⚠️ UNVERIFIED]** Scheduled in Ch.9 "Unverified external contracts" table — re-verify A2I and Bedrock Agents Classic closure, owner platform lead, needs web access. **Not verified in this session (out of scope).**

---

### Deferred empirical tests (scheduled, not pre-implementation work)

- **Phase 0 benchmark additions:** classifier F1 (A3), dual-read independence measurement (D3), Unlimited-OCR bounding-box check (L1), Bedrock schema compile warm-up (L2).
- **Pre-Phase-2 shipping gate:** Instructor ↔ Bedrock Structured Outputs compatibility smoke test with written pass criteria (G1).

### Unverified Blind-Spot Risks

- L1, L2, L3, L4 all marked **[⚠️ UNVERIFIED]** above. Each has a Phase 0 verification task; no task downstream of them should start before the relevant verification completes.

### Pre-review exclusions (user-agreed)

- None yet.

### Implementation traceability (2026-11-25 autonomous build-out, final state)

All code paths for Phase 0 / Phase 1 are now exercisable locally. The AWS deploy plane is written as code (CloudFormation, Step Functions ASL, IAM policies, Dockerfile, CI workflow) and validated with `cfn-lint` + `moto` + `botocore.stub.Stubber`; real cloud provisioning is the manual runbook. Mapping:

| EGM-Lite item | Implementing file(s) | Test(s) | Status |
|---|---|---|---|
| A3 — Classifier F1 Phase 0 gate | book Ch.4 Step 2 spec; `praj/workflow/__init__.py` takes `kind` from caller (classification lane is a Phase 0 gated metric) | n/a (benchmark) | Spec locked, benchmark is Phase 0 |
| B1 — Pointer contract | `praj/engines/extraction.py::Pointer`, `praj/engines/bedrock_extractor.py::_PointerJson._validate_pointers` | `tests/unit/test_core.py::test_pointer_*`, `tests/unit/test_bedrock_extractor.py::test_single_block_pointer_rejects_join` | Implemented |
| B2 — Semantic-mismatch mitigation | `praj/engines/verifier.py::_same_page_neighbour`, `verify()` | `tests/unit/test_core.py::test_verify_*` | Implemented |
| B3 — Fragmented concat rules | `praj/engines/extraction.py::copy_value`, `JOIN_RULES` | `tests/unit/test_core.py::test_copy_value_*` | Implemented |
| C2 — DSPy data-split invariant | `praj/data/models.py::LabeledFile` (CheckConstraint); `praj/data/repositories.py::LabeledFileRepo.train`; Alembic 0001 `c2_dspy_train_only` RESTRICTIVE policy | `tests/unit/test_core.py::test_labeled_file_split_check`, `test_labeled_file_train_filters`, `tests/integration/test_rls_postgres.py::test_c2_dspy_split_policy` | Implemented |
| D1 — Recovery ladder priority | `praj/engines/recovery.py::STRATEGY_ORDER`, `run_ladder` | `tests/e2e/test_pipeline.py::test_pipeline_routes_to_review_when_pointer_bogus` | Implemented |
| D2 — Spend-cap enforcement | `praj/observability/__init__.py::CostLedger.check_cap` + `CostLedger.would_exceed` (P0-3 pre-flight); `Settings.max_extract_call_cost_cents`; `praj/workflow/__init__.py` and `praj/engines/recovery.py::_run_and_verify` refuse-before-pay | `tests/unit/test_core.py::test_cost_ledger_spend_cap`, `test_cost_ledger_would_exceed` | Implemented |
| E1/E2 — Per-tenant dedupe, reprocess-under-schema-vN | `praj/data/models.py::Document` unique `(tenant_id,file_hash,schema_version)`; `praj/data/repositories.py::DocumentRepo.find_by_hash` | `tests/e2e/test_pipeline.py` (dedupe via workflow) | Implemented |
| F1/F2 — Review UI contract + callback-token timeout | `praj/data/models.py::ReviewTask`; `praj/access/__init__.py::resolve_review_task` (role gate; Lambda entrypoint at `praj/lambda_handler.py::handler` wraps the same FastAPI `app` with Mangum); `praj/workflow/__init__.py` writes 48 h callback token | `tests/integration/test_api.py::test_strict_tier_requires_senior` | Implemented |
| F3 — Reviewer calibration gate | `praj/data/models.py::Correction.uncalibrated`; `praj/data/repositories.py::CorrectionRepo.eligible_for_promotion`; `praj/access/__init__.py` tags junior-on-strict as uncalibrated | n/a (data schema) | Implemented |
| G1 — Instructor ↔ Bedrock smoke test | `praj/engines/bedrock_extractor.py::BedrockExtractor.extract` with `settings.instructor_max_retries` | `tests/unit/test_bedrock_extractor.py::test_validation_retry_then_succeeds`, `test_hard_failure_raises_validation_failed` | Adapter implemented; 20-fixture pre-ship smoke is Phase 2 |
| G2 — Model upgrade triggers DSPy re-compile | `praj/data/models.py::CompiledPrompt.status` includes `invalidated_by_model_upgrade`; unique `(tenant_id,kind,model_id,version)` key | n/a (operational process) | Schema ready |
| H1 — PII default-on masker | `praj/security/__init__.py::mask_blocks`; `praj/workflow/__init__.py` calls it when `kind in settings.pii_default_on_kinds` (P1-4 — no longer gated on `schema.pii_structural`) | `tests/unit/test_core.py::test_pii_*` | Implemented |
| H2 — Cross-tenant global-rule opt-in | `praj/data/models.py::GlobalRuleAudit` | n/a (operational process) | Schema ready |
| H3 — Per-tenant Bedrock inference-profile allowlist | `praj/config.py::Settings.tenant_inference_profiles`; `praj/engines/bedrock_extractor.py::BedrockExtractor._resolve_model_id`; `infra/iam/fargate-task.json::BedrockInvokeTenantAllowlistedProfiles` (IAM guard-rail on `aws:ResourceTag/prajai:tenant`) | `tests/unit/test_bedrock_extractor.py::test_tenant_inference_profile_*` | Implemented |
| I1 — Cost-per-doc emission | `praj/observability/__init__.py::CostLedger.flush`; `praj/data/models.py::CostPerDoc` | wired through `tests/e2e/test_pipeline.py` | Implemented |
| J1 — DR plan | book Ch.7 "Continuity (J1 — disaster recovery)" | n/a | Spec locked |
| J2 — Capacity scenarios | book Ch.9 scenario table | n/a | Spec locked |
| K1 — Evidence-pack export contract | `praj/evidence/__init__.py::build_pack`, `verify_pack`; `praj/evidence/kms_signer.py::KmsSigner`, `verify_with_public_key`; `praj/evidence/verifier_cli.py` with `--pubkey` offline-verify | `tests/unit/test_evidence.py`, `tests/unit/test_kms_signer.py` (10 tests including round-trip, tamper, offline-pubkey, CLI) | Implemented |
| Tenant isolation (Ch.7 — RLS prod + app-level dev) | `praj/data/tenancy.py::apply_rls_session_var` (called from `praj/data/db.py::session_scope` on `postgresql` dialect — P0-1), `current_tenant()`, `ensure_tenant_match`; Alembic 0001 per-table `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `AS RESTRICTIVE` policies (P0-2); IAM policies enforce `aws:PrincipalTag/tenant_id` on S3/Bedrock/KMS (missing-tag explicitly denied by `kms-tenant-key-user.json` — P1-7); FastAPI `_reset_tenant_middleware` clears the ContextVar after each response (P1-1) | `tests/unit/test_core.py::test_repo_rejects_cross_tenant`, `tests/integration/test_rls_postgres.py::test_rls_isolates_tenants`, `test_session_scope_sets_rls_guc` | Implemented |
| Infra as Code — scaffolding | `infra/cloudformation/main.yaml`, `infra/stepfunctions/document-pipeline.asl.json` (ten-state baseline), `infra/iam/*.json` (6 files), `docker/Dockerfile`, `docker/docker-compose.yml`, `.github/workflows/ci.yml` | cfn-lint clean, ASL JSON validates, IAM JSON parses, compose services enumerated | Implemented (deploy itself is the manual runbook) |
| SFN + S3-checkpoint pipeline orchestration | planned ASL rewrite + `AppFunctionStageAlias` + stage-alias IAM; see Ch.9 "SFN wire-up — 8-phase implementation handoff" | 48 passed / 3 skipped baseline preserved through every phase; cfn-lint exit 0 at Phase 6; `grep -c "function:praj:live"` in a Deny block of `infra/iam/step-functions.json` ≥ 1 at Phase 6 | Approved-pending (design-of-record 2026-11-26; implementation across Phases 1–8) |

### SFN wire-up — 10 critical + 6 high resolutions (approved 2026-11-26; see Ch.9 handoff)

Each row is bound to its implementing phase (1–8 per Ch.9) and the file:line it will land in. Status `Approved-pending` until the phase closes.

| ID | Finding | Phase | File:line (planned) | Status |
|---|---|---|---|---|
| C1 | Recovery ladder state persistence across SFN retries | 1 | `praj/workflow/stage_dispatcher.py` (new); payload fields `recovery_attempted` + `non_human_attempts` restored into `RecoveryContext` | Implemented |
| C2 | CostLedger rehydration across stage boundaries | 1 | `praj/workflow/stage_dispatcher.py` (new) reads/writes `cost_ledger_ref` S3 JSON each invocation | **Corrected 2026-11-28** — dispatcher restores a `CostLedger` shell only; the S3 round-trip the docstring promised was never wired. Deferred to operator (needs new `praj/observability/ledger_store.py` + deps wiring). |
| C3 | RLS session var per stage | 1 | `praj/workflow/stage_dispatcher.py` (new) — first two lines: `set_current_tenant(tid)` + `apply_rls_session_var(session, tid)` | Implemented |
| C4 | Missing `ParseFailed` + `NeedsHuman` error types | 7 | `praj/errors.py` adds `ParseFailed(PrajError)`, `NeedsHuman(PrajError)` | Implemented |
| C5 | Dedupe idempotency at SFN layer | 3 | `praj/workflow/stages/arrival.py` (new) — `find_by_hash` first; hit → `stage_result.status="dedup"` | Implemented |
| C6 | CostPerDoc unique constraint | 2 | `praj/data/migrations/versions/0002_sfn_idempotency.py` (new) — `UniqueConstraint(document_id, stage, attempt_no)`; `praj/data/repositories.py::CostRepo.add` upsert | Implemented |
| C7 | ReviewTask unique index | 2 | `praj/data/migrations/versions/0002_sfn_idempotency.py` — partial unique index `uq_review_tasks_doc_field_active` on `(document_id, field_name) WHERE status != 'expired'`; `praj/data/repositories.py::ReviewTaskRepo.add` upsert (handoff said `ReviewRepo.enqueue`; implementation kept the existing name to avoid retouching callers) | Implemented |
| C8 | Alias separation (stage-alias vs `:live`) | 6 | `infra/cloudformation/main.yaml` adds `AppFunctionStageAlias`; `infra/iam/step-functions.json` Denies `:live`; `infra/stepfunctions/document-pipeline.asl.json` targets stage-alias ARN | Implemented |
| C9 | No payload-provided S3 refs | 6 | `infra/iam/step-functions.json` adds `s3:ExistingObjectTag/prajai:tenant = aws:PrincipalTag/tenant_id` on GetObject; stage handlers (Phases 3–5) derive checkpoint paths from scalars only | **Closed-in-code 2026-11-26 (Phase 9).** IngestLambda now calls `sts.assume_role(SfnExecutionRole, Tags=[{tenant_id}], TransitiveTagKeys=["tenant_id"])` before `start_execution`; each execution runs under `aws:PrincipalTag/tenant_id=<tenant>`, so the IAM condition is primary enforcement. In-handler `ensure_tenant_match` (`praj/workflow/stages/_checkpoint.py`) is kept as defence-in-depth. See RUNBOOK Stage 5.6. |
| C10 | `tenant_id` sourcing at ingest | 6 | `praj/engines/ingest.py` or ingest Lambda source reads `tenant_id` from `s3:GetObjectTagging` result; refuses `StartExecution` if `prajai:tenant` tag missing | Implemented |
| H1 | Evidence-pack export stage ownership | 5 | `praj/workflow/stages/export_evidence.py` (new) — terminal stage, gated on `doc.status=="done"` and no pending `ReviewTask` | Implemented |
| H2 | Textract async for scans > 50 pages | 3 | `praj/workflow/stages/parse.py` (new) — Choice state + `.waitForTaskToken` branch | Implemented |
| H3 | `SchemaVersionDrift` error class | 5 | `praj/errors.py` adds `SchemaVersionDrift(PrajError)`; stage handlers raise on `document.schema_version != payload.schema_version`; ASL catches → `EnqueueReview` with flag | Implemented |
| H4 | `:live` IAM deny on SFN role | 6 | `infra/iam/step-functions.json` — explicit `Deny` statement on `lambda:InvokeFunction` with `Resource: arn:...:function:praj:live` | Implemented |
| H5 | Error-cause hygiene (stable codes only) | 4 | `praj/workflow/stages/verify.py` (new) + `extract.py` (new) — `raise ValidationFailed(code="field_mismatch", field=name)` style; SFN `Cause` gets the code only | Implemented |
| H6 | ReviewTask callback token = SFN task token | 5 | `praj/workflow/stages/recover.py` + `persist.py` or explicit `enqueue_review` stage — reads `$$.Task.Token` injection from payload; stores as `ReviewTask.callback_token`; UUID4 path deleted | Implemented |

### Phase 9 final-pass hardening — EGM-swarm 4 Critical + ~25 High (2026-11-28)

| ID | Finding | File:line | Status |
|---|---|---|---|
| FP-C1 | SfnExecutionRole trust accepts forged tenant tags | `infra/cloudformation/main.yaml::SfnExecutionRole.AssumeRolePolicyDocument::TrustIngestLambdaWithTenantTag.Condition`; caller-side at `infra/cloudformation/main.yaml::IngestLambdaRole.Policies` sts:TagSession statement; validator at `infra/cloudformation/main.yaml::IngestLambda.Code.ZipFile::_resolve_tenant` | Implemented |
| FP-C2 | Empty SfnExecutionRole policy | `infra/cloudformation/main.yaml::SfnExecutionRole.Policies[0].PolicyDocument.Statement` now inlines all 8 Sids from `infra/iam/step-functions.json`; reference file header updated to name the inlining | Implemented |
| FP-C3 | DocumentPipeline DefinitionString placeholder | `infra/cloudformation/main.yaml::DocumentPipeline.DefinitionString` is the full 17-state ASL with `DefinitionSubstitutions: {AppFunctionStageArn: !Ref AppFunctionStageAlias}`; `infra/stepfunctions/document-pipeline.asl.json` rewritten to use `${AppFunctionStageArn}`; CFN circular dep broken by replacing `!Ref DocumentPipeline` with the computed ARN on `AppFunction` + `LambdaExecutionRole` | Implemented |
| FP-C4 | Sweeper RLS bypass | `praj/workflow/orphan_sweeper.py` rewritten (per-tenant iteration, batch cap, commit-per-row, terminal/resent split); `praj/data/db.py::session_scope_privileged`; `praj/data/migrations/versions/0004_sweeper_privileged_rls.py` adds `sweep_attempts` column + PERMISSIVE `sweeper_privileged_read` policy; `praj/data/models.py::ReviewTask.sweep_attempts` | Implemented |

Highs disposed in the same session: 3 sweeper (SLO documented, SNS on-demand path, `sweep_attempts` cap decoupled from `callback_retries`); 5 IngestLambda (try/except with structured log, streaming hash, tenant validation covered by FP-C1, `arn:${AWS::Partition}` everywhere, DLQ is already wired via the IngestQueue RedrivePolicy); 3 deploy.ps1 (smoke read-only invariant preserved, `-RunPostgresMigration` apply-only, sweeper smoke behind `-RunSweeperSmoke`); 5 documentation drift (`step-functions.json::_comment` layered-framing; book Ch.8 + Ch.9 updated; item (xiii) stage-first ordering; test renamed to integration; new skipped e2e placeholder); 2 security info-leak (`<Type>:<Code>` error tags in sweeper + access; structured log fields); 4 infra gaps (`rds-db:connect` on OrphanSweeperRole, DB URL fallback in `praj/config.py`, sqlite-in-Lambda assert, ACCESS-STAMP-RLS-RACE fix). All closed in code + validated (pytest 160/4, cfn-lint 0E/0W/0I, bandit clean).

### Previous-session mapping (scaffolding — kept for historical trace)

| EGM-Lite item | Implementing file(s) | Status |
|---|---|---|
| C2 — DSPy data-split invariant | `praj/data/models.py` `LabeledFile` with `CheckConstraint("split IN ('train','test','retired')")` and `UniqueConstraint("tenant_id","file_hash")`; `praj/data/repositories.py` `LabeledFileRepo.train()` filters `split='train'`; `praj/errors.py` `SplitInvariantError` | Scaffolded — Postgres RLS SELECT policy for DSPy role not yet written (migration blocked) |
| E1/E2 — per-tenant dedupe, reprocess-under-schema-vN | `praj/data/models.py` `Document` `UniqueConstraint("tenant_id","file_hash","schema_version", name="uq_tenant_file_schema")` | Scaffolded |
| F1/F2 — review UI contract, timeout/escalation | `praj/data/models.py` `ReviewTask` with `tier`, `callback_token`, `callback_expires_at`, `status` | Scaffolded |
| F3 — reviewer calibration gate | `praj/data/models.py` `Correction.uncalibrated` column; `praj/data/repositories.py` `CorrectionRepo.eligible_for_promotion()` filters it out | Scaffolded |
| G2 — model-upgrade DSPy recompile | `praj/data/models.py` `CompiledPrompt.status` includes `invalidated_by_model_upgrade` state; `UniqueConstraint("tenant_id","kind","model_id","version")` keys recompile per tuple | Scaffolded |
| H2 — cross-tenant global-rule opt-in | `praj/data/models.py` `GlobalRuleAudit` append-only table matching spec shape | Scaffolded |
| H3 — per-tenant Bedrock inference-profile allowlist | `praj/config.py` `tenant_inference_profiles` setting + `praj/data/models.py` `Tenant.allowed_inference_profiles` JSON | Scaffolded (enforcement in extraction layer remains Planned) |
| I1 — cost-attribution emission layer | `praj/data/models.py` `CostPerDoc` per-document per-stage spend table; `praj/data/repositories.py` `CostRepo.total_cents(document_id)` | Scaffolded (emitter + CloudWatch bridge remain Planned) |
| Tenant isolation (Ch.7 — RLS in prod, app-level in dev) | `praj/data/tenancy.py` `current_tenant()`/`ensure_tenant_match()`/`apply_rls_session_var()`; every `praj/data/repositories.py` method calls `ensure_tenant_match` or filters on `current_tenant()` | Scaffolded (prod RLS policy SQL blocked with initial migration) |
| Config / no hardcoded secrets (CLAUDE.md §3) | `praj/config.py` reads every value from env; `.env.example` lists variables with safe defaults only; `PRAJ_JWT_SECRET` is generated per-process in dev and required in prod via `RuntimeError` | Scaffolded |

Items **not yet implemented** this session (explicit so the next session can resume): A1/A2/A3 measurement harness, B1/B2/B3 pointer extraction + evidence copier, D1/D2 recovery ladder + spend-cap enforcement, D3 dual-read, G1 Instructor ↔ Bedrock smoke test, H1 PII default-on masker, J1 DR runbook, J2 capacity sizing scripts, K1 evidence-pack ZIP + hash chain + `praj-verify` CLI, L1–L4 external verifications (require AWS, out of scope). The Alembic initial migration file itself did not land — the next session must create `praj/data/migrations/versions/0001_initial.py` from the plan embedded as Python docstring in this session's chat transcript.

### Accepted `CONTEST` rationales (on later loops)

- None yet.

---

### Assumption Lifecycle Legend:

- `[⚠️ UNVERIFIED]`: Siloed external contract. Requires indisputable evidence to verify.
- `[⏳ ACK]`: Acknowledged assumption. Factual evidence unavailable; risk accepted and opaque-box empirical test strictly scheduled.
