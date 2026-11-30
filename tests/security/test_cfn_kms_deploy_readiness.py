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
