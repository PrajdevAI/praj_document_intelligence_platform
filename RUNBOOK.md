# Praj Document Intelligence — AWS Deployment Runbook

Authoritative manual deployment runbook for the Praj Document Intelligence
Platform. This supersedes any deployment text in prior session reports.

> This runbook is for a human operator with an active AWS session. The CI
> and autonomous Claude sessions **never** deploy to AWS — the project
> deny-list in `.claude/settings.local.json` and
> `.claude/hooks/deny-destructive.py` forbid every AWS surface, and local
> validation uses `moto`/`Stubber`/`localstack` only.

---

## 0. Prerequisites

Before Stage 1:

- **AWS account** with permissions to create: VPC/subnets, KMS CMKs, S3,
  SQS, Lambda, RDS Aurora, API Gateway HTTP API, CloudWatch Logs,
  Cognito, Step Functions, SNS, IAM roles/policies, ECR repositories.
- **Target region** supporting Bedrock + the Claude 3 Haiku inference
  profile named in `praj.config.Settings.bedrock_model_id`
  (default `anthropic.claude-3-haiku-20240307-v1:0`).
- **Existing VPC** with:
  - at least two private subnets in different AZs (Lambda ENIs + Aurora).
- **Pre-created Secrets Manager secret** holding the Aurora
  credentials and the JWT signing key, with these JSON fields:
  - `username`, `password` (Aurora master)
  - `db_url` (full `postgresql+psycopg://...` URL)
  - `jwt_secret` (random 48+ bytes)
  Secret name recorded as `DbSecretArn` below.
- **Tools on operator workstation:**
  - AWS CLI v2 configured for the target account/region
  - Docker + Docker Buildx
  - `jq`, `python 3.13` (for the pre-deploy lints)
- **Tags** — `prajai:env=<env>`, `prajai:tenant=<tenant_id>` must be
  present on tenant-scoped resources (KMS, S3 objects, Bedrock inference
  profiles). The task role policy conditions depend on these tags.
- **pip-audit exceptions** — the ignore list in
  `.github/workflows/ci.yml` lists nine CVEs with reachability analysis
  (see Chapter 8 "Final audit (2026-11-25)"). Operator should re-review
  on every quarterly deploy that no new paths in `praj/*` reach them.

**Pre-deploy lints (run locally):**

```bash
# From the repo root.
./.venv/Scripts/pytest.exe -v
./.venv/Scripts/bandit.exe -r praj/ -ll -q
./.venv/Scripts/cfn-lint.exe infra/cloudformation/*.yaml
./.venv/Scripts/python.exe -c "import json; [json.load(open(f)) for f in ['infra/stepfunctions/document-pipeline.asl.json']]"
```

All four must succeed before Stage 1.

---

## Alt path — BYO-RDS with `deploy.ps1`

> Stages 1, 2, 5 updated 2026-11-26 to reflect the SFN+S3-checkpoint
> orchestration design (Ch.3 line 62). Fargate / ECS / ALB references in
> the legacy Stages 1–7 below have been replaced with Lambda + API
> Gateway equivalents; the alt path is unchanged.

This is the **operator-recommended** path when a production Aurora cluster
already exists and the goal is a non-prod `praj_staging` database on the
same cluster (shared infrastructure, isolated logical DB + role). It
replaces Stages 1–3 with four shorter steps. Stages 4–7 still apply.

Pre-requisites:

- Windows laptop with PowerShell 5.1 or 7+, AWS CLI v2, Docker Desktop.
- `./.venv/Scripts/{python,alembic,pytest,cfn-lint}.exe` installed
  (standard project venv).
- An existing RDS cluster endpoint, cluster SG id, and a Secrets Manager
  secret whose JSON carries `{username, password, engine, host, port,
  dbname, db_url}`. The `jwt_secret` field is **no longer required** in
  the DB secret: CloudFormation now provisions a dedicated `JwtSecret`
  (`praj-<env>-jwt-secret`) that the app reads via
  `PRAJ_JWT_SECRET_ARN`, so write access to the DB secret alone cannot
  forge JWTs. A matching dedicated `MigrateTokenSecret`
  (`praj-<env>-migrate-token`) is also provisioned; the token lives
  only in Secrets Manager, is fetched at invoke time by `deploy.ps1
  Invoke-Migrations`, and must be present in the `auth_token` field of
  the migrate payload or the handler returns `{"status":"forbidden"}`.
- An ECR repository `praj-api` pre-created in the target account+region
  (`aws ecr create-repository --repository-name praj-api`).
- A Cognito user pool is created by CloudFormation — no pre-create
  needed.

**Lambda timeout.** `AppFunction.Timeout` is **300s** (up from 30s) to
cover alembic cold-start plus first-connection latency on a fresh RDS
cluster. Lambda bills only during the invocation — idle cost is zero.

**Lambda alias ownership.** The `live` alias is created in CFN pointing
at `$LATEST` so first-time CREATE succeeds; after that `deploy.ps1
Invoke-Apply` is the **single source of truth** for publishing versions
and moving the alias. Operators MUST run `deploy.ps1` (not `aws
cloudformation deploy` on its own), otherwise a stack UPDATE will reset
the alias back to `$LATEST` and the API will serve stale code until the
next `deploy.ps1 -Action apply`.

**First-use migrate token friction.** On the very first apply, the
`MigrateTokenSecret` is created with a fresh random token. `deploy.ps1
Invoke-Migrations` reads it via `secretsmanager:GetSecretValue` and
embeds it into the invoke payload — no operator action is required.
The handler ALSO refuses migrate events that arrive through the `:live`
qualifier (defense against API GW mis-routing), so `Invoke-Migrations`
invokes the function by its **unqualified** name.

### Stage 0 — Prepare the logical DB (one-time, operator-only)

Run `scripts/db/bootstrap-staging.sql` on the cluster writer endpoint as
the master user. The password placeholder is substituted from Secrets
Manager at runtime; nothing is written to the repo.

```powershell
# Retrieve the new praj_app password out of Secrets Manager.
$secret = aws secretsmanager get-secret-value `
    --secret-id <ExistingDbSecretArn> `
    --query SecretString --output text | ConvertFrom-Json

# Run the bootstrap script. -v passes variables into psql. The two new
# required variables -v target_endpoint and -v target_db let the SQL's
# safety guards refuse prod-looking endpoints and non-staging DB names.
psql "host=<cluster-endpoint> port=5432 dbname=postgres user=<master>" `
     -v "ON_ERROR_STOP=1" `
     -v target_endpoint='<cluster-endpoint>' `
     -v target_db='praj_staging' `
     -v "praj_app_password=$($secret.password)" `
     -f scripts/db/bootstrap-staging.sql
```

The script is idempotent: re-running rotates the `praj_app` password to
whatever is currently in Secrets Manager. It never grants `SUPERUSER` or
`BYPASSRLS`.

### Stage 1 — Fill in parameters

Copy `scripts/deploy/params.staging.json` and replace the four
`<fill-in>` fields.

### Stage 2 — Plan

```powershell
./deploy.ps1 -Action plan -ParamsPath scripts/deploy/params.staging.json
```

The script runs preflight (STS caller, region reachability, cfn-lint,
secret shape check), decides CREATE vs UPDATE via `describe-stacks`
(a first-time deploy auto-selects `--change-set-type CREATE`; otherwise
`UPDATE`), creates the change set via `create-change-set`, polls
`describe-change-set` until `CREATE_COMPLETE` or `FAILED`, prints the
full resource-change list, and writes `{changeSetName, changeSetArn,
changeSetType, stackStatus, createdAt}` to `.deploy/last-changeset.json`.
A FAILED change set whose reason matches "didn't contain changes" is
treated as a benign no-op. Docker build is **printed, not executed** in
plan mode.

### Stage 3 — Deploy Lambda + API Gateway (apply)

```powershell
# One-time per plan: review .deploy/last-changeset.txt and the stdout
# resource list carefully. The script refuses to execute a change set
# older than 24 hours.
./deploy.ps1 -Action apply -ParamsPath scripts/deploy/params.staging.json -ConfirmApply
```

Apply builds the Lambda container image via the `lambda` target of
`docker/Dockerfile` (arm64 base `public.ecr.aws/lambda/python:3.13`,
CMD = `praj.lambda_handler.handler`), pushes it to the `praj-api` ECR
repository, re-validates the stored change set (asserts
`ExecutionStatus=AVAILABLE` and executable `Status`; refuses a stale
record; prints "no changes, nothing to apply" and exits 0 on an empty
change set), executes it (which creates the `AWS::Lambda::Function`
with `PackageType: Image`, the `live` alias, the API Gateway HTTP API
with a `$default` route + explicit public `GET /health` route, the
Cognito JWT authorizer, the Lambda SG, the Lambda execution role with
VPC access + Bedrock + S3 + KMS + Secrets Manager + Step Functions
grants, and — when `CreateVpcEndpoints=true` — the S3 Gateway + 4
Interface endpoints (secretsmanager, kms, logs, bedrock-runtime)), waits
for `stack-create-complete` or `stack-update-complete` depending on the
recorded change-set type, writes outputs to `.deploy/outputs.json`, then
captures the current `CodeSha256` via `get-function-configuration`,
calls `update-function-code` (WITHOUT `--publish`), polls `get-function`
until `LastUpdateStatus=Successful` (max 60s; `Failed` → non-zero exit),
compares the new sha to the captured one, and only on a sha change calls
`publish-version --description "deploy <timestamp> sha=<short>"` →
`update-alias live --function-version <new>`. On an unchanged image sha
the alias is retained and the script logs "image sha unchanged; alias
retained at current version". The function reads `PRAJ_DB_SECRET_ARN`
at cold start and pulls the DB password from Secrets Manager inside
`praj.config` (secret values are **never** inlined into Lambda env vars).

**Migrations run inside the stack** by default. Since the RDS lives in
a private subnet the operator laptop cannot reach it directly;
`Invoke-Migrations` therefore invokes the deployed Lambda itself with
`aws lambda invoke --function-name <fn>:live --payload '{"action":"migrate"}'
--cli-binary-format raw-in-base64-out .deploy/migrate-response.json`.
The handler imports `alembic.command`, resolves `/var/task/alembic.ini`
(copied in the Dockerfile `lambda` stage), runs `command.upgrade(cfg,
"head")`, and returns `{"status":"ok","ran":<head-revision>}`. API
Gateway proxy events never carry an `action` key, so the migrate branch
is safe against accidental API-side hits. If the operator has a VPN or
port-forward to the RDS SG, `-MigrateVia local` falls back to running
`alembic upgrade head` on the operator laptop (`PRAJ_DB_URL` set only in
the child-process environment and scrubbed in the `finally` block).

**One-time DB SG ingress (operator-manual).** The template does NOT
mutate the existing RDS cluster SG. After `apply` completes, copy the
`DbIngressFromLambdaSgCommand` string from the stack outputs and run it:

```powershell
# Pulled verbatim from the stack output; example shape:
aws ec2 authorize-security-group-ingress `
    --group-id <ExistingDbSecurityGroupId> `
    --protocol tcp --port 5432 `
    --source-group <LambdaSecurityGroupId> `
    --region us-east-1
```

**Operator access.** The API Gateway `$default` stage is reachable from
any client that has a Cognito JWT. Smoke-test from the laptop:

```powershell
# Replace with the ApiEndpoint from the stack outputs.
Invoke-WebRequest https://<api-id>.execute-api.us-east-1.amazonaws.com/health
# Expected: 200 + {"status":"ok"}
```

All non-`/health` routes require `Authorization: Bearer <cognito-id-token>`;
the authorizer rejects with 401 if missing or invalid.

### Stage 4 — Smoke test (API Gateway HTTPS)

```powershell
./deploy.ps1 -Action smoke -ParamsPath scripts/deploy/params.staging.json
```

Reads `ApiEndpoint` from the outputs file and issues two GETs through
an allowlist helper (`Invoke-SmokeGet` refuses any verb or path not on
the explicit list `{GET /health, GET /openapi.json}`; second-line
defence rejects `/admin/`, `/documents`, `/review/*`): `/health` must
return 200 + `{"status":"ok"}`, `/openapi.json` must return either 200
(JWT not enforced on this route) or 401 (authorizer is correctly
attached — the expected production behaviour). After both requests a
one-line summary prints `GET /health=<status> (<latency>ms)
/openapi.json=<status> (<latency>ms)` so the operator sees cold-start
cost at a glance. Unless `-SkipTests`, `tests/integration/test_api.py`
then runs locally.

### Rollback

```powershell
./deploy.ps1 -Action rollback -ParamsPath scripts/deploy/params.staging.json
```

Prints the last 10 stack events and branches on current stack status:
`UPDATE_ROLLBACK_FAILED` → runs `continue-update-rollback`;
`ROLLBACK_COMPLETE` → prints the manual delete + re-create sequence
(operator-driven); otherwise prints a code-only rollback template that
lists Lambda versions and flips the `live` alias back to the previous
version:

```powershell
# List versions (most recent first).
aws lambda list-versions-by-function --function-name praj-staging-app `
    --region us-east-1 `
    --query 'reverse(sort_by(Versions,&Version))[].{Version:Version,ImageUri:Code.ImageUri,Modified:LastModified}' `
    --output table

# Roll alias back to the PRIOR version.
aws lambda update-alias --function-name praj-staging-app `
    --name live --function-version <prev-version> `
    --region us-east-1
```

### Teardown of the non-prod logical DB

`./deploy.ps1 -Action destroy-logical-db -Force -IAmSureThisIsNotProd`
**prints** the contents of `scripts/db/teardown-staging.sql` and refuses
to execute `psql`. **Three** switches are required, not one:

- `-Force` — gates even printing the SQL.
- `-IAmSureThisIsNotProd` — operator attestation. This is NOT a comment;
  it is a real PowerShell switch declared on `deploy.ps1`.
- `-ExistingDbClusterEndpoint '<non-prod-cluster>'` — must CONTAIN one
  of `staging`, `dev`, `test` and must NOT match `prod` / `production`
  (case-insensitive).

The action additionally refuses when `-Env prod` is set. The printed
`psql` template includes the `-v target_endpoint='<endpoint>' -v
target_db='<db>'` arguments that `teardown-staging.sql` requires.

The SQL itself defends in depth: a top-of-file `DO $$` block refuses on
prod-looking endpoints, refuses any `target_db` outside
`{praj_staging, praj_dev}`, refuses system DBs (`postgres`, `rdsadmin`,
`template0`, `template1`), and replaces the bare `\c praj_staging` with
`\connect :target_db` followed by a `current_database() = :target_db`
assert — a silent `\c` failure aborts before any REVOKE lands on the
wrong DB. Operator runs the printed command manually.

### Estimated monthly cost — small-tenant staging on BYO RDS (us-east-1)

```
ESTIMATED MONTHLY COSTS (Lambda container + API GW HTTP API, us-east-1, 10k docs/mo)
------------------------------------------------------------------------------------
Lambda (arm64, 1024 MB, 10k docs x 15s avg) .......... $2 — $4
Lambda (API GW requests, 10k/mo warm, 2k cold) ....... $1 — $3
API Gateway HTTP API (10k reqs) ...................... $0.10 — $1
ECR storage (single image, ~500 MB) .................. $0.05
VPC Interface Endpoints (4 endpoints, 1 AZ) .......... $29 — $33   **biggest fixed cost**
KMS CMKs (2 symmetric + 1 RSA sign) .................. $3 — $4
Secrets Manager (3 secrets) .......................... $1 — $2
S3 (ingest + evidence, versioned, Object Lock) ....... $5 — $20
CloudWatch (logs + metrics, 30-day retention) ........ $4 — $10
Step Functions (10k executions) ...................... $3 — $5
SQS + Lambda ingest trigger .......................... $1 — $2
RDS (REUSED — no incremental cost) ................... $0
Bedrock Claude-Haiku, 10k docs x 4k in + 1k out tok .. $20 — $200  **variable**
------------------------------------------------------------------------------------
TOTAL staging ........................................ $70 — $285 / mo
------------------------------------------------------------------------------------
Savings vs single-EC2 ................................ $45 — $50 / mo
(Lambda cold-start adds ~800ms–2s to first request after idle;
for a SaaS API with steady traffic this is acceptable. If cold starts
hurt your UX, add provisioned concurrency = 1 for ~$12/mo per fn.)
```

Bedrock dominates the variance. For Claude Haiku at $0.25/M input +
$1.25/M output tokens, 10k docs × 5k avg tokens is ~50M tokens →
**~$30/mo**. Switching to Sonnet multiplies this by ~10x; Opus ~50x.
Prompt caching cuts repeat-schema spend by 50–80%. Measure actual
spend in CloudWatch via the `Praj/Pipeline/cost_cents` metric before
extrapolating.

---

## 1. Stage 1 — Baseline infrastructure (CloudFormation)

**Order of operations**

1. Export parameters:
   ```bash
   export AWS_REGION=us-east-1
   export ENV=prod
   export TENANT_ID=acme
   export DB_SECRET_ARN=arn:aws:secretsmanager:...
   export VPC_ID=vpc-xxxxxxxx
   export PRIVATE_SUBNETS=subnet-aaaa,subnet-bbbb
   export IMAGE_URI=<account>.dkr.ecr.${AWS_REGION}.amazonaws.com/praj-api:<tag>
   export STACK_NAME=praj-${ENV}
   ```

2. Deploy the baseline stack:
   ```bash
   aws cloudformation deploy \
     --stack-name "${STACK_NAME}" \
     --template-file infra/cloudformation/main.yaml \
     --region "${AWS_REGION}" \
     --capabilities CAPABILITY_NAMED_IAM \
     --parameter-overrides \
         Env=${ENV} \
         TenantId=${TENANT_ID} \
         VpcId=${VPC_ID} \
         PrivateSubnetIds=${PRIVATE_SUBNETS} \
         ImageUri=${IMAGE_URI} \
         DbSecretArn=${DB_SECRET_ARN}
   ```

   Expected output (stack events): `CREATE_COMPLETE` for all 30+
   resources (TenantKmsKey, TenantSigningKey, IngestBucket,
   EvidenceBucket, IngestQueue+DLQ, IngestLambda, AuroraCluster+
   Instance, AppFunction, AppFunctionAlias, LambdaExecutionRole,
   LambdaSecurityGroup, HttpApi, HttpApiAuthorizer, HttpApiStage,
   AppFunctionInvokePermission, CognitoUserPool+Client,
   DocumentPipeline, AlertTopic).

3. Record stack outputs:
   ```bash
   aws cloudformation describe-stacks --stack-name "${STACK_NAME}" \
     --query 'Stacks[0].Outputs' --output table
   ```

   You will need these for later stages:
   - `IngestBucketName`, `EvidenceBucketName`, `IngestQueueUrl`
   - `TenantKmsKeyArn`, `TenantSigningKeyArn`
   - `DocumentPipelineArn`, `CognitoUserPoolId`, `ApiEndpoint`,
     `FunctionName`, `FunctionArn`, `LambdaSecurityGroupId`,
     `DbIngressFromLambdaSgCommand`.

**Verification (L1 — infra provisioning)**

- Pass criterion: all stack outputs populated; `aws kms describe-key`
  on both key ARNs returns `Enabled=true`; S3 buckets both have
  `PublicAccessBlockConfiguration` with all four blocks on; Aurora
  cluster `Status=available`; `aws stepfunctions describe-state-machine`
  for `DocumentPipelineArn` returns `Status=ACTIVE`.

**Rollback**

- `aws cloudformation delete-stack --stack-name "${STACK_NAME}"`
- S3 buckets have `DeletionPolicy: Retain`; delete objects manually
  only if you are intentionally decommissioning the environment.
- Aurora has `DeletionPolicy: Snapshot` — a final snapshot is kept.

---

## 2. Stage 2 — Container image + ECR

**Order of operations**

1. Create the ECR repo (one-time per account+region):
   ```bash
   aws ecr create-repository --repository-name praj-api --region "${AWS_REGION}"
   ```

2. Build + push the image (operator laptop with Docker running):
   ```bash
   aws ecr get-login-password --region "${AWS_REGION}" \
     | docker login --username AWS --password-stdin \
         $(aws sts get-caller-identity --query Account --output text).dkr.ecr.${AWS_REGION}.amazonaws.com
   docker build -f docker/Dockerfile -t praj-api:$(git rev-parse --short HEAD) .
   docker tag praj-api:$(git rev-parse --short HEAD) \
     $(aws sts get-caller-identity --query Account --output text).dkr.ecr.${AWS_REGION}.amazonaws.com/praj-api:latest
   docker push \
     $(aws sts get-caller-identity --query Account --output text).dkr.ecr.${AWS_REGION}.amazonaws.com/praj-api:latest
   ```

3. Point the Lambda at the new image (operator laptop):
   ```bash
   aws lambda update-function-code \
     --function-name ${FUNCTION_NAME} \
     --image-uri ${IMAGE_URI} \
     --region ${AWS_REGION}
   aws lambda wait function-updated \
     --function-name ${FUNCTION_NAME} \
     --region ${AWS_REGION}
   NEW_VERSION=$(aws lambda publish-version \
     --function-name ${FUNCTION_NAME} \
     --region ${AWS_REGION} \
     --query Version --output text)
   aws lambda update-alias \
     --function-name ${FUNCTION_NAME} \
     --name live \
     --function-version ${NEW_VERSION} \
     --region ${AWS_REGION}
   ```

**Verification (L2 — image + function health)**

- Pass criterion: `aws lambda get-alias --function-name ${FUNCTION_NAME}
  --name live --query FunctionVersion` returns the newly published
  version; `curl -s "${API_ENDPOINT}/health"` returns `{"status":"ok"}`
  with HTTP 200.

**Rollback**

- `aws lambda update-alias --function-name ${FUNCTION_NAME} --name live
  --function-version <prev-version>` — the previous image version
  remains invocable because Lambda retains all published versions
  until explicitly deleted.

---

## 3. Stage 3 — Database schema (Alembic)

Run Alembic from a jump host or bastion with VPC connectivity to Aurora.
**This project forbids `psql` and direct `PGPASSWORD=...` invocations
from the Claude session; the operator runs it manually.**

**Order of operations**

1. Set the DB URL in the operator shell (never commit it):
   ```bash
   export PRAJ_DB_URL=$(aws secretsmanager get-secret-value \
     --secret-id "${DB_SECRET_ARN}" \
     --query 'SecretString' --output text | jq -r .db_url)
   ```

2. Run migrations:
   ```bash
   cd praj/data
   ../../.venv/Scripts/python.exe -m alembic upgrade head
   ```

**Verification (L3 — RLS + C2 policy present)**

Still from the same jump host, with the Postgres shell the operator
normally uses (outside this repo's deny-list):

- Pass criterion A — RLS on: `SELECT relname, relrowsecurity, relforcerowsecurity
  FROM pg_class WHERE relname IN ('documents','raw_layers','extractions',
  'corrections','labeled_files','compiled_prompts','review_tasks','cost_per_doc');`
  returns `true,true` for every row.
- Pass criterion B — C2 policy present: `SELECT policyname, cmd, qual
  FROM pg_policies WHERE tablename='labeled_files';` includes
  `c2_dspy_train_only`.
- Pass criterion C — `pgvector` extension present:
  `SELECT extname FROM pg_extension WHERE extname='vector';` returns one row.
- Pass criterion D — session-variable round-trip: set
  `praj.tenant_id='t1'`, insert and select on `documents`; set to
  `'t2'`, the previous row must not be visible.

**Rollback**

- `python -m alembic downgrade -1` — drops tables and policies in
  reverse order. Aurora snapshot from Stage 1 is the final safety net.

---

## 4. Stage 4 — Tenant onboarding

Each tenant needs:

1. KMS CMK tag `prajai:tenant=<tenant_id>` applied on
   `TenantKmsKey` (the baseline stack provisioned one for
   `TenantId` parameter — create additional stacks or inline keys per
   tenant via a child stack for prod).
2. S3 object tags `prajai:tenant=<tenant_id>` on every uploaded
   original (set by the ingest Lambda; verify the putObject tagging
   policy is in the Lambda execution role — see
   `infra/iam/fargate-task.json`, kept under that filename for the
   historical trace; it is attached to `LambdaExecutionRole` today).
3. Bedrock inference profile tagged
   `prajai:tenant=<tenant_id>` and listed in
   `PRAJ_TENANT_INFERENCE_PROFILES` env (JSON) on the `AppFunction`.
4. Cognito user created with `custom:tenant_id` and `custom:role`:
   ```bash
   aws cognito-idp admin-create-user \
     --user-pool-id ${COGNITO_USER_POOL_ID} \
     --username reviewer@example.com \
     --user-attributes Name=email,Value=reviewer@example.com \
         Name=custom:tenant_id,Value=${TENANT_ID} \
         Name=custom:role,Value=senior
   ```
5. DB row in `tenants` with `kms_key_arn` + `allowed_inference_profiles`:
   ```sql
   INSERT INTO tenants (id, name, kms_key_arn, allowed_inference_profiles)
   VALUES ('<tid>', '<name>', 'arn:aws:kms:...', '{"primary":"<profile>"}'::jsonb);
   ```

**Verification (L4 — tenant isolation live)**

- Pass criterion A — upload a PDF as tenant `t1`; the ingest Lambda
  tags the object with `prajai:tenant=t1`.
- Pass criterion B — try to read it from a Lambda invocation whose
  IAM session-tag `tenant_id=t2`: `AccessDenied`.
- Pass criterion C — both tenants invoke the extraction endpoint;
  CloudWatch metric namespace `Praj/Pipeline` shows separate
  `cost_cents` dimensions per `tenant_id`.
- Pass criterion D — evidence-pack produced for a `t1` document:
  download the ZIP, run `praj-verify <pack.zip> --pubkey <t1.pem>`;
  output ends with `PASS`.

---

## 5. Stage 5 — Step Functions ASL

The `DocumentPipeline` state machine runs the SFN+S3-checkpoint eight-stage
design in Project Book Ch.4 "State-graph routing" (approved 2026-11-26;
implementation complete across the 8-phase handoff in Ch.9, 2026-11-26).
Each ASL Task invokes the Lambda `:stage` alias with
`{action: "stage:<name>", payload: <StagePayload>}`. The stages (in
graph order) are: `Arrival` → `ParseChoice` → (`ParseSync` |
`ParseAsync`) → `Classify` → `Extract` → `Verify` → (loop:
`Recover` → `Verify` up to 2) → `Persist` → `ExportEvidence`, with
`EnqueueReview` as the human-review terminal.

Ship the ASL with:

```bash
aws stepfunctions update-state-machine \
  --state-machine-arn "${DOCUMENT_PIPELINE_ARN}" \
  --definition "$(cat infra/stepfunctions/document-pipeline.asl.json)"
```

The state machine targets the `AppFunctionStageAlias` (`:stage`), NOT
`:live`. The `:live` alias continues to serve API Gateway traffic only;
the SFN IAM role carries an explicit `Deny` on `lambda:InvokeFunction`
with `Resource: arn:...:function:praj-${Env}-app:live` (H4). Operators
MUST therefore publish the `:stage` alias BEFORE the ASL update, or SFN
executions will fail closed with `AccessDeniedException`.
`deploy.ps1 -Action apply` does this automatically after `:live` is
flipped — see the `update-alias stage` block near the tail of
`Invoke-Apply`.

The `smoke-pipeline` end-to-end assertion (reachable in deploy.ps1) is
the operator's green-light: it posts a canned invoice through API
Gateway, waits for the resulting SFN execution to reach `Done`, and
asserts the EvidenceBucket contains the expected `export_evidence`
checkpoint tagged `prajai:tenant=<tenant>`.

**Verification**

- `aws stepfunctions describe-state-machine
  --state-machine-arn "${DOCUMENT_PIPELINE_ARN}"` shows the full
  definition (not the placeholder).
- Start a test execution:
  ```bash
  aws stepfunctions start-execution \
    --state-machine-arn "${DOCUMENT_PIPELINE_ARN}" \
    --input '{"tenant_id":"t1","document_id":"test1"}'
  ```
  Follow the execution in the console; on the current ASL the first
  task enters `Parse`; on the target ASL (post-Phase-6) it enters
  `Arrival`.

**Rollback**

- `aws stepfunctions update-state-machine` back to the previous
  definition (keep the previous JSON on disk before every deploy), or
  redeploy the stack with `--no-execute-changeset` after editing the
  template.

---

## 5.5. Stage 5.5 — Textract async completion wiring (X9 / H2)

The parse stage's async branch (PDFs > 50 pages or any `async_parse=true`
upload) calls `textract:StartDocumentAnalysis` and returns
`stage_result.status=pending`. Textract later publishes a job-complete
message to an SNS topic; a dedicated completion Lambda consumes the SNS
event, pages `GetDocumentAnalysis`, writes the `parse.json` checkpoint,
and calls `stepfunctions:SendTaskSuccess` with the saved
`$$.Task.Token`.

**Creation order (matters).** CloudFormation already creates all five
resources (`TextractCompletionTopic`, `TextractPublishRole`,
`TextractCompletionRole`, `TextractCompletionFunction`,
`TextractCompletionSubscription`, `TextractCompletionPermission`) in
`infra/cloudformation/main.yaml`. On a first-time stack apply, CFN
resolves the dependency graph correctly — SNS topic before role, role
before Lambda, Lambda before subscription. Operator action is only
needed if the stack is torn down and rebuilt by hand: in that case run
the resources in this order to avoid an orphaned subscription:

1. `aws sns create-topic` → `TextractCompletionTopic`
2. `aws iam create-role --assume-role-policy-document @textract-publish-trust.json`
3. `aws iam attach-role-policy ... → TextractPublishRole`
4. `aws lambda create-function --package-type Image --image-uri ... `
5. `aws sns subscribe --protocol lambda --endpoint <fn arn>`
6. `aws lambda add-permission --principal sns.amazonaws.com`

**Inspecting pending Textract jobs.** Each `start_document_analysis`
call writes an S3 checkpoint under
`s3://<ingest>/checkpoints/<tenant>/<doc>/parse_pending.json` carrying
`{task_token, textract_job_id, started_at}`. To list pending jobs:

```bash
aws s3 ls --recursive "s3://praj-${Env}-${AccountId}-ingest/checkpoints/" \
  | grep parse_pending.json
```

To inspect one:

```bash
aws s3 cp "s3://.../checkpoints/<tenant>/<doc>/parse_pending.json" - \
  | jq '{textract_job_id, started_at}'
```

The completion handler deletes `parse_pending.json` on successful
callback. A stale `parse_pending.json` older than ~30 minutes means
the SNS → Lambda path broke; investigate the completion Lambda's log
group `/aws/lambda/praj-${Env}-textract-completion`.

**Recovering an orphaned Textract execution.** When a Textract job
finishes but the completion handler cannot call back (IAM, network, or
the SFN task token has already expired), the SFN execution sits in the
ParseAsync wait state until its 15-minute `TimeoutSeconds` fires and
the ASL Catch routes to `EnqueueReview`. Operator recovery:

1. `aws stepfunctions describe-execution --execution-arn <arn>` — look for `RUNNING` state older than 15 min at `ParseAsync`.
2. Check `/aws/lambda/praj-${Env}-textract-completion` logs for the matching `textract_job_id`.
3. If the completion handler failed, re-run it manually against the stored pending record:
   ```bash
   aws lambda invoke --function-name praj-${Env}-textract-completion \
     --payload "$(aws s3 cp s3://.../parse_pending.json - | jq -R -s '{Records:[{Sns:{TopicArn:env.PRAJ_TEXTRACT_TOPIC_ARN,Message:.}}]}')" \
     /tmp/response.json
   ```
4. If the SFN task token has expired (`States.Timeout` already fired), the execution is already in `EnqueueReview`; no recovery is possible for that execution — reprocess the document by re-uploading it.

---

## 5.6. Stage 5.6 — Phase 9 per-tenant SFN session tagging (SEC-H4)

**What changed.** Before Phase 9, the SFN execution role was a single
identity with no tenant attribute, so the `aws:PrincipalTag/tenant_id`
condition on the S3 tag-match in `infra/iam/step-functions.json` was
vacuous — it compared the object tag to an empty string and always
evaluated true. The in-handler `ensure_tenant_match` call in
`praj/workflow/stages/_checkpoint.py` carried the real enforcement.

Phase 9 moves the primary enforcement to the IAM layer. The IngestLambda
now assumes a dedicated `SfnExecutionRole` *with* `tenant_id` as a
transitive session tag before every `start_execution`:

```python
sts.assume_role(
    RoleArn=<SfnExecutionRole-arn>,
    RoleSessionName=f"praj-{tenant_id}-{doc_id[:8]}",
    Tags=[{"Key":"tenant_id","Value":tenant_id}],
    TransitiveTagKeys=["tenant_id"],
)
```

The SFN execution then runs under that tagged session; every S3
`GetObject` / `PutObject` the state-machine role issues against the
checkpoint prefix now resolves `${aws:PrincipalTag/tenant_id}` to the
real tenant id, and the IAM condition rejects cross-tenant reads/writes
before the in-handler guard ever runs.

**Trust shape.** `SfnExecutionRole.AssumeRolePolicyDocument` trusts
both `states.amazonaws.com` (so SFN itself can still assume the role
when the execution starts) AND the IngestLambda role with explicit
`sts:AssumeRole + sts:TagSession`. The role names are fixed via
`RoleName:` (`praj-<env>-ingest-lambda` and `praj-<env>-sfn-execution`)
so CloudFormation can resolve the trust ARNs without a circular
dependency.

**Verifying the session tag in CloudTrail.** After an ingest fires:

```bash
# Latest StartExecution + AssumeRole events for the IngestLambda role.
aws cloudtrail lookup-events --region "$Region" \
  --lookup-attributes AttributeKey=EventName,AttributeValue=AssumeRole \
  --max-results 5 --output json | \
  jq '.Events[] | select(.Resources[].ResourceName | contains("praj-")) | {t:.EventTime, u:.Username, r:.Resources}'
```

The `AssumeRole` CloudTrail record carries `requestParameters.tags`
with the `tenant_id` value, and `requestParameters.transitiveTagKeys`
is `["tenant_id"]`. If the operator sees an execution's S3 reads
denied with `AccessDenied` on `s3:ExistingObjectTag/prajai:tenant`, the
most likely root cause is that the IngestLambda failed to tag the
session — inspect the `/aws/lambda/praj-${Env}-ingest` log group for
the `AssumeRole` call around the time of the failed execution.

**Rollback.** The old flow (SFN runs under its own untagged role) is
preserved as the service-trust statement in `SfnExecutionRole`; to
disable Phase 9 temporarily, remove the
`TrustIngestLambdaWithTenantTag` Sid from the role's
`AssumeRolePolicyDocument` and set `PRAJ_SFN_EXECUTION_ROLE_ARN` to an
empty string in the IngestLambda env. The inline handler will raise a
`KeyError` on that env var — operator must redeploy the prior ZipFile
to go back to the unauthenticated-session flow. This is a deliberate
hard stop: silent fallback to the pre-Phase-9 behaviour would
re-introduce SEC-H4.

---

## 5.7. Stage 5.7 — Orphan sweeper schedule

**SLO + headroom (FP-C4 final-pass).** callback-replay P99 ≤ 1 h; token
expiry 48 h; 47 h headroom. The hourly tick is EventBridge-driven; an
on-demand replay is wired via `AlertTopic` — operator publishes
`{"on_demand": true}` to trigger an off-schedule sweep.

**What it does.** `OrphanSweeperFunction` runs on an hourly EventBridge
schedule. It scans `review_tasks` for rows that have
`callback_retries > 0`, status in `(corrected, confirmed)`, and
`callback_expires_at` still in the future — these are reviewer
corrections that landed in the DB but whose `SendTaskSuccess` callback
to SFN failed on the resolve-endpoint path. **Tenant isolation
(FP-C4):** enumeration uses `session_scope_privileged()` which sets
`praj.tenant_id = 'SWEEPER_PRIVILEGED'` so the PERMISSIVE policy
`sweeper_privileged_read` on `review_tasks` (migration 0004) permits a
DISTINCT cross-tenant SELECT; per-row work runs under a plain
`session_scope()` with the real tenant active, so the RESTRICTIVE
`tenant_isolation_review_tasks` policy still gates writes. Rows are
ordered by `callback_expires_at ASC` and capped at `_BATCH_LIMIT = 500`
per tick; each row commits individually so SIGKILL mid-loop preserves
progress. The sweeper re-fires `SendTaskSuccess`; on success,
`callback_retries=0` and `callback_last_error=NULL`. On
`TaskDoesNotExist`/`InvalidToken` the sweeper also resets (token is
already consumed; counted as `terminal` in the stats, not `resent`).
Rows at `sweep_attempts >= 5` are skipped and left for the operator —
the cumulative-sweep cap survives `callback_retries` resets on success.

**Checking the sweep manually.** The sweeper is an on-demand Lambda too:

```bash
aws lambda invoke --function-name "praj-${Env}-orphan-sweeper" \
  --payload '{}' --cli-binary-format raw-in-base64-out \
  --region "$Region" /tmp/sweep.json
cat /tmp/sweep.json
# {"scanned": 3, "resent": 2, "capped": 0, "failed": 1}
```

The `deploy.ps1 -RunSfnSmoke -RunSweeperSmoke` flow fires this invoke
at the end of a successful SFN smoke run (with payload
`{"on_demand": true, "dry_run": true}`) so the operator can see the
schedule wiring works before the first hour elapses. `-RunSfnSmoke`
alone no longer invokes the sweeper — the sweeper smoke is a separate
opt-in so the SFN smoke stays a pure read-only probe.

**Investigating capped rows.** When the sweeper reports `capped > 0`:

```bash
# Inspect the capped rows (requires a Lambda-side DB query — see
# praj.workflow.orphan_sweeper._select_orphans for the SQL).
aws lambda invoke --function-name "praj-${Env}-app" \
  --payload '{"action":"list_review_tasks","status":"corrected","min_retries":5}' \
  /tmp/orphans.json
```

Reasons a row might stay capped: the SFN state machine was redeployed
and the old task token is no longer valid (expected; the execution is
already in a terminal state and the row can be marked `expired` by
hand); the IAM policy drifted and the sweeper no longer holds
`states:SendTaskSuccess` (fix in CFN `OrphanSweeperRole`); the task
token column is truncated (schema regression — check the
`callback_token Text` column in `praj/data/models.py::ReviewTask`).

**Schedule verification.**

```bash
aws events describe-rule --name "praj-${Env}-orphan-sweeper" \
  --region "$Region" --query '{Name:Name,Schedule:ScheduleExpression,State:State}'
# {"Name":"praj-dev-orphan-sweeper","Schedule":"rate(1 hour)","State":"ENABLED"}
```

---

## 5.8. Stage 5.8 — Operator-triggered DB migration (`-RunPostgresMigration`)

`deploy.ps1 -Action apply -RunPostgresMigration` fetches the
`MigrateTokenSecret` value at invoke time and calls the app Lambda with
`{action: "migrate", auth_token: "..."}`. The script never writes the
token to disk; the payload is staged in a per-invocation
`New-TemporaryFile` that is deleted in the `finally`. The Lambda
handler runs `alembic upgrade head` internally against the private
RDS cluster; no `psql` or `PGPASSWORD=` leaves the operator's shell.

**One-path invariant (DeployH-1).** `-RunPostgresMigration` is honoured
only during `-Action apply` (via `Invoke-Migrations`, which the apply
dispatch already calls). The `smoke` action is read-only per the
SMOKE READ-ONLY INVARIANT at deploy.ps1:794; passing
`-RunPostgresMigration` to `-Action smoke` is a silent no-op by design.

Current migrations: `0001_initial`, `0002_sfn_idempotency`,
`0003_idempotent_persist`, `0004_sweeper_privileged_rls`. Migration
`0004` added by the Phase 9 final pass: the `review_tasks.sweep_attempts`
column (cumulative sweeps, separate from `callback_retries`) and the
PERMISSIVE policy `sweeper_privileged_read` allowing the sweeper's
sentinel session to SELECT across tenants.

---

## 6. Stage 6 — Observability + alerts

1. Attach the SNS topic from Stage 1 (`AlertTopic`) to the operator's
   paging email/pagerduty integration:
   ```bash
   aws sns subscribe --topic-arn "${ALERT_TOPIC_ARN}" \
     --protocol email --notification-endpoint ops@example.com
   ```
2. Create CloudWatch alarms for:
   - Step Functions `ExecutionsFailed > 0` over 5 minutes
   - Lambda `Errors > 0` on `AppFunction` over 5 minutes
   - Lambda `Throttles > 0` on `AppFunction` over 5 minutes
   - SQS `ApproximateNumberOfMessagesVisible > 100` on `IngestQueue`
     for 10 minutes
   - Custom metric `Praj/Pipeline/cost_cents` p95 > per-doc cap
3. Verify CloudWatch Logs groups exist for:
   - `/aws/lambda/praj-${ENV}-ingest`
   - `/aws/lambda/praj-${ENV}-app`
   - `/aws/stepfunctions/praj-${ENV}`

---

## 7. Stage 7 — Evidence verifier distribution

Operators who need to verify evidence packs offline (auditors, legal)
need the KMS public key, not AWS credentials.

```bash
aws kms get-public-key \
  --key-id "${TENANT_SIGNING_KEY_ARN}" \
  --query PublicKey --output text \
  | base64 -d > ${TENANT_ID}.evidence-pubkey.der
```

Distribute `${TENANT_ID}.evidence-pubkey.der` via your existing secure
channel. Verifiers run:

```bash
python -m praj.evidence.verifier_cli <pack.zip> --pubkey ${TENANT_ID}.evidence-pubkey.der
```

Expected exit code 0, final line `PASS`.

**Dev HMAC packs:** the verifier refuses HMAC-signed packs by default
(production packs are KMS-signed). To verify a dev pack, pass
`--allow-hmac` explicitly and set `PRAJ_EVIDENCE_HMAC_KEY` to the signing
secret. Without the flag the command exits 2 with
`HMAC packs are dev-only; pass --allow-hmac to proceed`.

**Prod auth:** `PRAJ_AUTH_PROVIDER` MUST NOT be `local-jwt` when
`PRAJ_ENV=prod`. The settings loader raises
`RuntimeError("local-jwt not allowed in prod; configure cognito adapter")`
if both are set, so the Lambda will fail to start (cold-start import
error, surfaced by API Gateway as HTTP 502). Set
`PRAJ_AUTH_PROVIDER=cognito` once the Cognito JWKS adapter ships.

---

## pip-audit exceptions

The CI runs `pip-audit --strict` with nine CVEs ignored. Each has a
documented reachability analysis in Chapter 8 of the book:

| CVE / PYSEC | Package | Reachable from `praj/*`? | Mitigation |
|---|---|---|---|
| PYSEC-2026-2447 (CVE-2025-69872) | diskcache 5.6.3 | No — transitive via dspy; no praj/* code reads from the cache | Watch upstream for a fix release; re-run audit quarterly. |
| PYSEC-2026-1325 (CVE-2024-23342) | ecdsa 0.19.2 | No — transitive via python-jose; our JWT path is HS256 (symmetric) | Upstream treats side-channel attacks as out of scope. |
| PYSEC-2026-4298 (CVE-2026-85394) | python-jose 3.5.0 | Mitigated — `_decode_token` pins `algorithms=["HS256"]` | Prod will migrate to Cognito JWKS validation in Phase 5. |
| PYSEC-2026-1795, 1796, 2875, 2876, 196, 3721 | pip 25.0.1 | Build-time only | Operator upgrades pip via `pip install -U pip` on the deploy host. |

If a new package or `praj/*` module introduces a path that reaches
diskcache or ecdsa, remove the corresponding `--ignore-vuln` from
`.github/workflows/ci.yml` and surface the finding.

---

## Harness-blocked validations (deferred to this runbook)

These are explicitly outside the autonomous-Claude session scope:

- `docker build` / `docker compose up` — this project's workstation
  has no Docker daemon; validated syntactically + by in-process YAML
  parse. Operator runs them on their own build host.
- Live Postgres integration tests
  (`tests/integration/test_rls_postgres.py`) — require a running
  Postgres and `PRAJ_PG_TEST_URL`; skip cleanly in CI.
- All AWS CLI operations above — denied by the project's
  `.claude/settings.local.json` and `.claude/hooks/deny-destructive.py`.

---

## Rollback summary

| Stage | Command |
|---|---|
| 1 Baseline | `aws cloudformation delete-stack` + delete S3 objects if decommissioning |
| 2 Image | `aws lambda update-alias --function-name <fn> --name live --function-version <prev>` |
| 3 Schema | `alembic downgrade -1`; final Aurora snapshot kept |
| 4 Tenant | `DELETE FROM tenants WHERE id = '<tid>'` + untag S3/Bedrock resources |
| 5 Step Fn | `update-state-machine` back to the previous ASL definition |
| 6 Alerts | `aws sns unsubscribe` |
| 7 Verifier | redistribute the previous DER pubkey |
