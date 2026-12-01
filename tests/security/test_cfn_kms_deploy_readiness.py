"""Deploy-readiness regression for infra/cloudformation/main.yaml.

Scope:
  * TenantKmsKey.KeyPolicy.Statement must grant the three AWS service
    principals that validate at CREATE time -- CloudWatch Logs
    (DeployH-7, first apply failure), SNS (DeployH-7, preempted the
    second class), S3 (DeployH-8, second apply failure on
    CMK-encrypted SQS notification destination).
  * IngestBucket must declare DependsOn: IngestQueuePolicy so S3 does
    not race the queue policy at CreateBucket destination validation.
  * The HTTP API Lambda::Permission SourceArn must place "$default"
    in the stage slot, not the method slot (DeployH-8d).
  * The five SNS -> Lambda / EventBridge -> Lambda / EventSourceMapping
    races the audit flagged all have explicit DependsOn attributes
    (DeployH-8c).

Rationale: cfn-lint will not catch these. Each is a specific
service-level validation call that only surfaces at live apply, and
each has already cost a rollback in this deploy sequence. A regex-
level guard is sufficient because the statements are small and the
file's structure is stable; this test does not try to parse the full
CFN YAML (which requires custom tag constructors and is noisy).
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "infra" / "cloudformation" / "main.yaml"
DEPLOY_PS1 = ROOT / "deploy.ps1"
LAMBDA_HANDLER = ROOT / "praj" / "lambda_handler.py"


def _template_text() -> str:
    assert TEMPLATE.is_file(), f"template not found: {TEMPLATE}"
    return TEMPLATE.read_text(encoding="utf-8")


def _tenant_kms_key_block(text: str) -> str:
    """Return the TenantKmsKey resource block (from its header through
    the next top-level resource header).
    """
    m = re.search(
        r"^  TenantKmsKey:\s*\n(.*?)^  [A-Z]\w+:\s*\n",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "TenantKmsKey resource block not found in template"
    return m.group(1)


def test_tenant_kms_key_grants_cloudwatch_logs_service_principal():
    block = _tenant_kms_key_block(_template_text())
    assert "logs.${AWS::Region}.amazonaws.com" in block, (
        "TenantKmsKey must grant the regional CloudWatch Logs service "
        "principal (DeployH-7). Removing this grant re-triggers the "
        "5 parallel LogGroup CREATE_FAILED rollback."
    )
    assert "kms:EncryptionContext:aws:logs:arn" in block, (
        "TenantKmsKey's CloudWatch Logs grant must be scoped via "
        "kms:EncryptionContext:aws:logs:arn (least privilege)."
    )


def test_tenant_kms_key_grants_sns_service_principal():
    block = _tenant_kms_key_block(_template_text())
    assert "Service: sns.amazonaws.com" in block, (
        "TenantKmsKey must grant sns.amazonaws.com for TextractCompletionTopic "
        "publish + delivery to the subscribed Lambda (DeployH-7)."
    )


def test_tenant_kms_key_grants_s3_service_principal():
    block = _tenant_kms_key_block(_template_text())
    assert "Service: s3.amazonaws.com" in block, (
        "TenantKmsKey must grant s3.amazonaws.com so S3 can call "
        "kms:GenerateDataKey when publishing bucket-notification events "
        "to the SSE-KMS IngestQueue (DeployH-8). Without it, "
        "IngestBucket creation fails destination validation."
    )


def test_ingest_bucket_depends_on_queue_policy():
    text = _template_text()
    m = re.search(
        r"^  IngestBucket:\s*\n(.*?)^    Properties:",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "IngestBucket header block not found"
    header = m.group(1)
    assert re.search(r"DependsOn:\s*IngestQueuePolicy", header), (
        "IngestBucket must DependsOn: IngestQueuePolicy. CFN does not "
        "order NotificationConfiguration after SQS::QueuePolicy via "
        "!Ref alone; without this DependsOn S3 races the policy at "
        "CreateBucket destination-validation time (DeployH-8)."
    )


def test_app_function_invoke_permission_source_arn_shape():
    text = _template_text()
    m = re.search(
        r"^  AppFunctionInvokePermission:\s*\n(.*?)^  [A-Za-z]",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "AppFunctionInvokePermission block not found"
    block = m.group(1)
    assert "/$default/*/*" in block, (
        "AppFunctionInvokePermission.SourceArn must place $default in "
        "the stage slot: '<api>/$default/*/*' (DeployH-8d). The prior "
        "'/*/$default/*' put $default in the METHOD slot, making every "
        "real HTTP-API invocation return 403."
    )


def test_lambda_execution_role_has_no_access_to_migrate_db_secret():
    """DeployH-9: M-2 isolation guard. LambdaExecutionRole must NOT list
    MigrateDbSecretArn in any Resource or env var; migrate credentials
    may only enter the Lambda via the operator-signed invoke payload.
    Any explicit reference would re-open the master-equivalent surface.
    """
    text = _template_text()
    m = re.search(
        r"^  LambdaExecutionRole:\s*\n(.*?)^  [A-Z]\w+:\s*\n",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "LambdaExecutionRole block not found"
    role_block = m.group(1)
    # Comments legitimately *describe* the M-2 isolation; filter them
    # out so we only check real YAML content (Resource lines, env vars).
    role_body = "\n".join(
        line for line in role_block.splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "MigrateDbSecretArn" not in role_body, (
        "DeployH-9: LambdaExecutionRole must NOT reference "
        "MigrateDbSecretArn in any Resource/env (M-2 isolation). "
        "Comments are OK -- live YAML content is not."
    )

    # AppFunction env Variables block must also not carry it.
    m2 = re.search(
        r"^  AppFunction:\s*\n(.*?)^  [A-Z]\w+:\s*\n",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m2 is not None, "AppFunction block not found"
    fn_body = "\n".join(
        line for line in m2.group(1).splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "MigrateDbSecretArn" not in fn_body, (
        "DeployH-9: AppFunction env must NOT carry MigrateDbSecretArn. "
        "The only path for migrator credentials is the invoke payload."
    )


def test_s3_endpoint_route_table_attach_command_output_exists():
    """DeployH-9: VpcEndpointS3 is created with RouteTableIds=[] because
    CFN cannot infer the route tables for operator-supplied subnets.
    The stack MUST emit an S3EndpointRouteTableAttachCommand output so
    the operator has an explicit prompt for the post-apply attach --
    without it, Lambda-to-S3 silently times out at runtime (no NAT).
    """
    text = _template_text()
    assert "S3EndpointRouteTableAttachCommand:" in text, (
        "DeployH-9: template must expose "
        "S3EndpointRouteTableAttachCommand output -- the empty "
        "RouteTableIds on VpcEndpointS3 is a runtime silent failure "
        "without an operator prompt."
    )
    # The output's value must contain the operator-paste shape:
    # `modify-vpc-endpoint ... --add-route-table-ids`.
    m = re.search(
        r"S3EndpointRouteTableAttachCommand:.*?Value:.*?(?=\n  [A-Za-z]|\nOutputs|\Z)",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "S3EndpointRouteTableAttachCommand Value block missing"
    assert "modify-vpc-endpoint" in m.group(0) and "add-route-table-ids" in m.group(0), (
        "DeployH-9: the output must emit the real "
        "`modify-vpc-endpoint --add-route-table-ids` command shape."
    )


def test_redact_arn_for_log_covers_json_password_key():
    """DeployH-13 (2026-11-30): the migrate Lambda invoke payload
    embeds plaintext praj_migrator password inside
    db_credentials.password. Redact-ArnForLog's prior regex only
    matched "auth_token":"..." in JSON form, so `Invoke-Aws`'s
    cmdLine log at .deploy/log-*.txt was leaking the DB plaintext.
    The function must now also redact JSON "password":"..." forms
    (case-insensitive).
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    # Grab the Redact-ArnForLog function body.
    m = re.search(
        r"function Redact-ArnForLog\s*\{(.*?)\n\}",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "Redact-ArnForLog function body not found"
    body = m.group(1)
    assert '"password' in body and "REDACTED" in body, (
        "DeployH-13: Redact-ArnForLog must include a JSON "
        '"password":"..." redaction (plus the other sensitive keys).'
    )
    # Verify the IgnoreCase flag is wired so "Password" / "PASSWORD"
    # also redact.
    assert "IgnoreCase" in body, (
        "DeployH-13: JSON-key redaction must be case-insensitive so "
        "'Password'/'PASSWORD' also mask."
    )


def test_invoke_migrations_pins_cli_read_timeout_and_disables_retry():
    """DeployH-13 (2026-11-30): AWS CLI defaults to 60s --cli-read-
    timeout and Invoke-Aws sets AWS_MAX_ATTEMPTS=3. A cold migrate
    Lambda regularly exceeds 60s on the first invoke, causing the
    CLI to retry -- spawning a SECOND concurrent Lambda invocation
    that races the first on CREATE TABLE alembic_version. The
    migrate call must pin --cli-read-timeout 900 AND override
    AWS_MAX_ATTEMPTS to 1 for the single invoke.
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    m = re.search(
        r"function Invoke-Migrations\s*\{(.*?)\n\}",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "Invoke-Migrations function body not found"
    body = m.group(1)
    assert "--cli-read-timeout" in body and "900" in body, (
        "DeployH-13: Invoke-Migrations must pass "
        "`--cli-read-timeout 900` to `aws lambda invoke`."
    )
    assert re.search(
        r"SetEnvironmentVariable\(\s*'AWS_MAX_ATTEMPTS'\s*,\s*'1'",
        body,
    ), (
        "DeployH-13: Invoke-Migrations must override "
        "AWS_MAX_ATTEMPTS=1 (process-level) around the lambda "
        "invoke so CLI retries cannot spawn concurrent migrate "
        "invocations."
    )


def test_run_alembic_upgrade_head_verifies_db_reached_head():
    """DeployH-13 (2026-11-30): the handler previously returned
    {status:ok, ran:<file-head>} on any non-exception return from
    alembic.command.upgrade -- but command.upgrade can silently
    do nothing (empty versions dir, concurrent-race rollback,
    swallowed exception). Return error if the DB's actual
    alembic_version does not equal the file head.
    """
    assert LAMBDA_HANDLER.is_file(), f"lambda_handler.py not found: {LAMBDA_HANDLER}"
    text = LAMBDA_HANDLER.read_text(encoding="utf-8")
    m = re.search(
        r"def _run_alembic_upgrade_head\b(.*?)\n(?=def |\Z)",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "_run_alembic_upgrade_head function body not found"
    body = m.group(1)
    assert "SELECT version_num FROM alembic_version" in body, (
        "DeployH-13: handler must SELECT version_num FROM "
        "alembic_version after upgrade to verify the DB reached "
        "the file head."
    )
    assert "did not reach head" in body, (
        "DeployH-13: handler must return a specific error status "
        "when alembic_version does not match the file head."
    )
    # And the structural try/except around command.upgrade.
    assert re.search(r"command\.upgrade\(cfg,\s*\"head\"\)", body), (
        "DeployH-13: handler must still call "
        "alembic.command.upgrade(cfg, \"head\")."
    )
    assert "upgrade_err" in body, (
        "DeployH-13: handler must catch exceptions from "
        "command.upgrade into a structured error status "
        "(upgrade_err variable name)."
    )


def test_deploy_ps1_invoke_apply_does_not_reference_undefined_outs_variable():
    """DeployH-12: Invoke-Apply had the line `$outputs = $outs.Stdout |
    ConvertFrom-Json` where `$outs` was never defined (describe-stacks
    responses are $d / $ds / $dsRes / $dsObj in that function). PS 5.1
    silently returns $null for property access on $null, then
    `$null | Where-Object` throws "Cannot bind argument to parameter
    'InputObject' because it is null." The bug was shielded by every
    prior apply failing at CFN before reaching this line; the first
    successful CFN apply crashed here.

    Guard: $outs with a Stdout property reference must not re-appear
    anywhere in deploy.ps1.
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    # The exact bug pattern. Allow the reference inside comments (we
    # document the historical bug) by stripping comment lines first.
    non_comment = "\n".join(
        line for line in text.splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "$outs.Stdout" not in non_comment, (
        "DeployH-12: deploy.ps1 references the undefined `$outs` "
        "variable followed by `.Stdout`. The in-scope describe-stacks "
        "responses are $d / $ds / $dsRes / $dsObj. Use $outputsArr "
        "(already computed in Invoke-Apply) or re-read "
        "$script:OutputsFile; do NOT reintroduce `$outs.Stdout`."
    )


def test_deploy_ps1_invoke_apply_supports_resume_switch():
    """DeployH-12: the `-Resume` switch must stay declared so an
    operator who hit the $outs crash (or any post-CFN crash) can
    re-run `-Action apply -ConfirmApply -Resume` without
    re-executing the already-consumed change set.
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    assert re.search(r"\[switch\]\s+\$Resume\b", text), (
        "DeployH-12: -Resume switch must be declared on deploy.ps1's "
        "param() block so operators can finish a post-CFN crashed "
        "apply without re-executing the change set."
    )
    # The Invoke-Apply body must branch on $Resume to skip the
    # change-set checks + execute-change-set + wait.
    m = re.search(
        r"function Invoke-Apply\s*\{(.*?)\n\}",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "Invoke-Apply function body not found"
    body = m.group(1)
    assert re.search(r"if\s*\(\s*-not\s+\$Resume\s*\)", body) or \
           re.search(r"if\s*\(\s*\$Resume\s*\)", body), (
        "DeployH-12: Invoke-Apply must contain an `if ($Resume)` / "
        "`if (-not $Resume)` branch that skips execute-change-set + "
        "wait when the stack is already CREATE_COMPLETE."
    )


def test_sfn_execution_role_depends_on_ingest_lambda_role():
    """DeployH-11: the SfnExecutionRole trust policy references
    IngestLambdaRole by LITERAL ARN (via !Sub, not !Ref/!GetAtt) --
    an intentional workaround for a true CFN circular dependency
    (IngestLambdaRole's inline policy grants assume-role on this
    role). Because the reference is a string, CFN does not infer a
    creation-order dependency; IAM's CreateRole for SfnExecutionRole
    then rejects the trust policy with "Invalid principal" until
    IngestLambdaRole propagates. The DependsOn restores the
    ordering without re-introducing the circular dependency.
    """
    text = _template_text()
    m = re.search(
        r"^  SfnExecutionRole:\s*\n(.*?)^    Properties:",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "SfnExecutionRole header block not found"
    assert re.search(r"DependsOn:\s*IngestLambdaRole", m.group(1)), (
        "DeployH-11: SfnExecutionRole must DependsOn: IngestLambdaRole. "
        "The trust policy references the ingest-lambda role by "
        "literal ARN via !Sub; without an explicit DependsOn, IAM "
        "rejects CreateRole with 'Invalid principal in policy' "
        "because IngestLambdaRole has not yet propagated to the "
        "IAM data plane."
    )


def test_deploy_ps1_apply_does_not_skip_alias_flip_on_unchanged_sha():
    """DeployH-17: deploy.ps1 Invoke-Apply previously carried
        if ($newSha -eq $oldSha) { return }
    right before the publish-version + update-alias block. CFN's own
    execute-change-set already updates AppFunction's code when
    AppFunction.Code.ImageUri changes, so by the time deploy.ps1's
    alias block runs, $LATEST reflects the new image and
    $oldSha == $newSha -- the early return then skipped the alias
    flip and left :live + :stage pinned to an older numbered version.
    Operators had to run `update-alias --function-version <new>`
    manually. Fix: always publish-version + flip on apply. Guard
    against reintroducing the early return.
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    m = re.search(
        r"function Invoke-Apply\s*\{(.*?)\n\}",
        text,
        flags=re.DOTALL,
    )
    assert m is not None, "Invoke-Apply function body not found"
    body = m.group(1)

    # Scan non-comment lines for the exact early-return pattern.
    non_comment = "\n".join(
        line for line in body.splitlines()
        if not line.lstrip().startswith("#")
    )
    # Must NOT contain `if ($newSha -eq $oldSha) { return }` or an
    # equivalent single-liner that short-circuits before publish.
    bad = re.search(
        r"if\s*\(\s*\$newSha\s*-eq\s*\$oldSha\s*\)\s*\{\s*(?:Write-Log[^}]*)?\s*return\s*\}",
        non_comment,
    )
    assert bad is None, (
        "DeployH-17: `if ($newSha -eq $oldSha) { return }` reintroduced "
        "in Invoke-Apply. CFN's execute-change-set may have already "
        "updated $LATEST, so this early return leaves :live + :stage "
        "stuck at an older numbered version. Always publish + flip."
    )
    # And publish-version + update-alias must still be reachable.
    assert "publish-version" in body, (
        "DeployH-17: Invoke-Apply must still call `publish-version` to "
        "create a numbered Lambda version per apply."
    )
    assert "update-alias" in body, (
        "DeployH-17: Invoke-Apply must still call `update-alias` to "
        "flip :stage and :live to the newly-published version."
    )


def test_deploy_ps1_apply_sequences_network_config_before_migrations():
    """DeployH-10: in `deploy.ps1`, the 'apply' switch case must call
    Invoke-Apply -> Invoke-DbIngressAttach -> Invoke-S3EndpointAttach
    -> Invoke-Migrations in that order. Running Invoke-Migrations before
    Invoke-DbIngressAttach lands the migrate Lambda in LambdaSG with no
    inbound path to the RDS SG and it times out trying to reach the DB.
    """
    assert DEPLOY_PS1.is_file(), f"deploy.ps1 not found: {DEPLOY_PS1}"
    text = DEPLOY_PS1.read_text(encoding="utf-8")
    # Grab the 'apply' switch-case body (from `'apply' {` through the
    # closing brace at its depth).
    m = re.search(
        r"'apply'\s*\{\s*\n(.*?)^\s*\}\s*\n\s*'[a-z]",
        text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, "apply switch-case not found in deploy.ps1"
    body = m.group(1)

    def pos(name: str) -> int:
        m2 = re.search(r"^\s*" + re.escape(name) + r"\b", body, flags=re.MULTILINE)
        assert m2 is not None, f"{name} not invoked inside the 'apply' switch case"
        return m2.start()

    p_apply   = pos("Invoke-Apply")
    p_ingress = pos("Invoke-DbIngressAttach")
    p_s3      = pos("Invoke-S3EndpointAttach")
    p_migrate = pos("Invoke-Migrations")
    order = [p_apply, p_ingress, p_s3, p_migrate]
    assert order == sorted(order), (
        "DeployH-10: wrong ordering in deploy.ps1 'apply' switch. "
        "Required: Invoke-Apply -> Invoke-DbIngressAttach -> "
        "Invoke-S3EndpointAttach -> Invoke-Migrations. "
        "Any other order either starves the migrate Lambda of network "
        "reach to the RDS SG (if DbIngressAttach is after Migrations) "
        "or silently defers runtime S3 failures to the first real "
        "request (if S3EndpointAttach is after apply exit)."
    )


def test_depends_on_races_the_audit_flagged_are_pinned():
    text = _template_text()
    checks = [
        ("IngestLambdaEventMapping", "IngestLambdaRole"),
        ("HttpApiDefaultRoute", "AppFunctionInvokePermission"),
        ("HttpApiHealthRoute", "AppFunctionInvokePermission"),
        ("TextractCompletionSubscription", "TextractCompletionPermission"),
        ("OrphanSweeperSnsSubscription", "OrphanSweeperSnsInvokePermission"),
    ]
    missing = []
    for resource, depends_on in checks:
        m = re.search(
            r"^  " + re.escape(resource) + r":\s*\n(.*?)^    Properties:",
            text,
            flags=re.MULTILINE | re.DOTALL,
        )
        if m is None or not re.search(
            r"DependsOn:\s*" + re.escape(depends_on), m.group(1)
        ):
            missing.append(f"{resource} must DependsOn {depends_on}")
    assert not missing, (
        "DeployH-8c: the following DependsOn attributes were removed "
        "or never landed; each one guards a documented race at live "
        "apply time -- restore before deploying.\n  "
        + "\n  ".join(missing)
    )
