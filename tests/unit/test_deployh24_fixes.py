"""DeployH-24 regression guards (2026-12-01).

Six fixes landed together to close the gaps DeployH-23 flagged:

1. **ASL error-type naming** -- Python exception classes in
   ``praj.errors`` now set ``__name__ = "Praj.<Name>"`` so the Lambda
   runtime's ``errorType`` matches the ASL Retry/Catch patterns like
   ``Praj.BedrockThrottled``.
2. **VPC endpoints for NAT-free architecture** -- Textract,
   StepFunctions, STS, Monitoring, Comprehend added to CFN.
3. **Bedrock guardrails wired** -- ``Settings.bedrock_guardrail_id``
   read from ``PRAJ_BEDROCK_GUARDRAIL_ID`` env; ``BedrockExtractor``
   passes ``guardrailConfig`` to every Converse when set.
4. **GlobalRuleAudit DB access** -- new Alembic migration
   ``0005_global_rule_audit_revoke`` REVOKEs SELECT from PUBLIC.
5. **Spend-cap env override** -- CFN params + env wires for
   ``PRAJ_PER_DOC_SPEND_CAP_CENTS`` and
   ``PRAJ_MAX_EXTRACT_CALL_COST_CENTS``.
6. **CloudWatch alarm** -- ``AWS::Logs::MetricFilter`` +
   ``AWS::CloudWatch::Alarm`` pair on the ``k1_compliance_gap`` log
   string so the DeployH-23 mitigation pages operations instead of
   just logging.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CFN_PATH = REPO_ROOT / "infra" / "cloudformation" / "main.yaml"


# ---------- CFN loader that tolerates !Sub / !Ref / !GetAtt -----------


class _CfnLoader(yaml.SafeLoader):
    pass


def _tag_ctor(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CfnLoader.add_multi_constructor("!", _tag_ctor)


def _load_cfn():
    return yaml.load(CFN_PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


_CFN_CACHE = None


def _cfn():
    global _CFN_CACHE
    if _CFN_CACHE is None:
        _CFN_CACHE = _load_cfn()
    return _CFN_CACHE


# =====================================================================
# 1. ASL error-type naming
# =====================================================================


def test_praj_exceptions_emit_praj_dotted_error_type_for_lambda_runtime():
    """DeployH-24 (a): Lambda Python runtime reads ``type(exc).__name__``
    verbatim for the errorType field. The ASL matches on patterns like
    ``Praj.BedrockThrottled``. Without the __name__ override the match
    silently misses.

    Post-ECC advisory: also guard __qualname__ because Sentry/ELK
    derive their fingerprint from __qualname__, not __name__. Without
    both aligned, CloudWatch would show 'Praj.ValidationFailed' and
    Sentry would show 'ValidationFailed' for the same incident."""
    from praj.errors import (
        BedrockThrottled,
        EvidenceMismatch,
        NeedsHuman,
        ParseFailed,
        SchemaVersionDrift,
        SpendCapExceeded,
        ValidationFailed,
    )

    expected = {
        ValidationFailed: "Praj.ValidationFailed",
        EvidenceMismatch: "Praj.EvidenceMismatch",
        ParseFailed: "Praj.ParseFailed",
        SpendCapExceeded: "Praj.SpendCapExceeded",
        SchemaVersionDrift: "Praj.SchemaVersionDrift",
        NeedsHuman: "Praj.NeedsHuman",
        BedrockThrottled: "Praj.BedrockThrottled",
    }
    for cls, expected_name in expected.items():
        assert cls.__name__ == expected_name, (
            f"{cls}.__name__ must be {expected_name!r} to match the ASL "
            f"Retry/Catch pattern; got {cls.__name__!r}"
        )
        # ECC advisory: __qualname__ alignment for Sentry fingerprint.
        assert cls.__qualname__ == expected_name, (
            f"{cls}.__qualname__ must be {expected_name!r} so Sentry's "
            f"fingerprint matches CloudWatch/ASL; got {cls.__qualname__!r}"
        )
        try:
            raise cls("test")
        except cls as exc:
            assert type(exc).__name__ == expected_name
            assert type(exc).__qualname__ == expected_name


def test_asl_error_patterns_match_the_renamed_classes():
    """Cross-walk: every Praj.* in the ASL ErrorEquals lists must either
    (a) be one of the renamed exception classes, or (b) be a string the
    codebase explicitly emits via ``send_task_failure(error=...)``."""
    asl_path = REPO_ROOT / "infra" / "stepfunctions" / "document-pipeline.asl.json"
    asl = json.loads(asl_path.read_text(encoding="utf-8"))

    praj_patterns: set[str] = set()
    for state in asl["States"].values():
        for block in state.get("Retry", []) or []:
            for p in block.get("ErrorEquals", []):
                if p.startswith("Praj."):
                    praj_patterns.add(p)
        for block in state.get("Catch", []) or []:
            for p in block.get("ErrorEquals", []):
                if p.startswith("Praj."):
                    praj_patterns.add(p)

    from praj.errors import (
        BedrockThrottled,
        EvidenceMismatch,
        NeedsHuman,
        ParseFailed,
        SchemaVersionDrift,
        SpendCapExceeded,
        ValidationFailed,
    )
    class_names = {
        cls.__name__ for cls in (
            BedrockThrottled, EvidenceMismatch, NeedsHuman, ParseFailed,
            SchemaVersionDrift, SpendCapExceeded, ValidationFailed,
        )
    }
    # Strings explicitly set by send_task_failure callers (not raised).
    explicit_strings = {"Praj.ReviewRejected"}

    covered = class_names | explicit_strings
    missing = praj_patterns - covered
    assert not missing, (
        f"ASL references {sorted(missing)} but no exception class or "
        f"explicit send_task_failure call emits those strings."
    )


# =====================================================================
# 2. CFN resources (VPC endpoints, alarm, params, env wires)
# =====================================================================


def test_cfn_has_all_five_deployh24_vpc_endpoints():
    """DeployH-24 (2): NAT-free architecture requires interface
    endpoints for Textract, Step Functions, STS, CloudWatch Monitoring,
    and Comprehend. Each must be gated on CreateVpcEndpoints and attach
    to the Lambda-only interface endpoint SG."""
    tree = _cfn()
    resources = tree["Resources"]
    required = {
        "VpcEndpointTextract": "textract",
        "VpcEndpointStates": "states",
        "VpcEndpointSts": "sts",
        "VpcEndpointMonitoring": "monitoring",
        "VpcEndpointComprehend": "comprehend",
    }
    for logical, svc_suffix in required.items():
        assert logical in resources, f"missing VPC endpoint: {logical}"
        r = resources[logical]
        assert r.get("Type") == "AWS::EC2::VPCEndpoint"
        assert r.get("Condition") == "CreateVpcEndpoints", (
            f"{logical} must be gated on CreateVpcEndpoints so operators "
            f"can opt out when the landing zone already ships endpoints"
        )
        service = r["Properties"].get("ServiceName", "")
        service_str = service if isinstance(service, str) else str(service)
        assert svc_suffix in service_str, (
            f"{logical} must reference .{svc_suffix} service, got "
            f"{service_str!r}"
        )
        assert r["Properties"].get("VpcEndpointType") == "Interface"
        assert r["Properties"].get("PrivateDnsEnabled") is True


def test_cfn_has_k1_compliance_gap_alarm():
    """DeployH-24 (6): the K1 compliance-gap alarm turns the DeployH-23
    log signal into a paged incident. MetricFilter + Alarm pair must
    exist and share a metric name."""
    tree = _cfn()
    resources = tree["Resources"]
    assert "K1ComplianceGapMetricFilter" in resources
    assert "K1ComplianceGapAlarm" in resources
    mf = resources["K1ComplianceGapMetricFilter"]["Properties"]
    assert mf["FilterPattern"] == "k1_compliance_gap"
    assert mf["MetricTransformations"][0]["MetricNamespace"] == "Praj/Pipeline"

    alarm = resources["K1ComplianceGapAlarm"]["Properties"]
    assert alarm["Namespace"] == "Praj/Pipeline"
    assert alarm["Statistic"] == "Sum"
    assert alarm["Threshold"] == 1
    assert alarm["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert alarm["TreatMissingData"] == "notBreaching"
    assert "AlarmActions" in alarm


def test_cfn_has_spend_cap_parameters_and_env_wires():
    """DeployH-24 (5): per_doc_spend_cap_cents + max_extract_call_cost_cents
    surfaced as CFN parameters so operators can tune without a code deploy."""
    tree = _cfn()
    params = tree["Parameters"]
    assert "PerDocSpendCapCents" in params
    assert "MaxExtractCallCostCents" in params
    assert params["PerDocSpendCapCents"]["Default"] == 50
    assert params["MaxExtractCallCostCents"]["Default"] == 20
    app_env = tree["Resources"]["AppFunction"]["Properties"]["Environment"]["Variables"]
    assert "PRAJ_PER_DOC_SPEND_CAP_CENTS" in app_env
    assert "PRAJ_MAX_EXTRACT_CALL_COST_CENTS" in app_env


# =====================================================================
# 3. Bedrock guardrails wired
# =====================================================================


def test_settings_reads_bedrock_guardrail_id_from_env(monkeypatch):
    """DeployH-24 (3): Settings.bedrock_guardrail_id reflects
    PRAJ_BEDROCK_GUARDRAIL_ID; defaults to None when unset."""
    monkeypatch.setenv("PRAJ_BEDROCK_GUARDRAIL_ID", "gr-abc123")
    monkeypatch.setenv("PRAJ_BEDROCK_GUARDRAIL_VERSION", "1")
    from praj.config import get_settings
    get_settings.cache_clear()
    s = get_settings()
    assert s.bedrock_guardrail_id == "gr-abc123"
    assert s.bedrock_guardrail_version == "1"
    get_settings.cache_clear()

    monkeypatch.delenv("PRAJ_BEDROCK_GUARDRAIL_ID", raising=False)
    monkeypatch.delenv("PRAJ_BEDROCK_GUARDRAIL_VERSION", raising=False)
    s2 = get_settings()
    assert s2.bedrock_guardrail_id is None
    assert s2.bedrock_guardrail_version == "DRAFT"
    get_settings.cache_clear()


class _CaptureConverseClient:
    """Captures every converse() kwargs call for inspection."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def converse(self, **kw):
        self.calls.append(kw)
        return {
            "output": {"message": {"content": [{"text": json.dumps({
                "pointers": {"x": {"block_ids": ["b1"], "join": None}}
            })}]}},
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }


def test_bedrock_extractor_passes_guardrail_config_when_configured(monkeypatch):
    """DeployH-24 (3): when settings.bedrock_guardrail_id is set,
    BedrockExtractor.extract passes guardrailConfig to every Converse."""
    monkeypatch.setenv("PRAJ_BEDROCK_GUARDRAIL_ID", "gr-test-abc")
    monkeypatch.setenv("PRAJ_BEDROCK_GUARDRAIL_VERSION", "2")
    from praj.config import get_settings
    get_settings.cache_clear()

    from praj.engines.bedrock_extractor import BedrockExtractor
    from praj.engines.parsing import Block
    client = _CaptureConverseClient()
    extractor = BedrockExtractor(client=client)
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "x", "kind": "LINE"},
    ]
    extractor.extract(blocks, kind="invoice")
    assert client.calls, "extractor did not call converse"
    kw = client.calls[0]
    assert "guardrailConfig" in kw, (
        "DeployH-24: guardrailConfig must be included when a guardrail id is set"
    )
    gc = kw["guardrailConfig"]
    assert gc["guardrailIdentifier"] == "gr-test-abc"
    assert gc["guardrailVersion"] == "2"
    # ECC advisory: trace=enabled so blocked calls carry the policy /
    # content detail for auditors instead of surfacing as opaque blocks.
    assert gc.get("trace") == "enabled", (
        "ECC advisory: guardrailConfig.trace must be 'enabled' so "
        "Bedrock blocks are not opaque in CloudTrail"
    )

    get_settings.cache_clear()


def test_bedrock_extractor_omits_guardrail_config_when_unset(monkeypatch):
    """Back-compat: when guardrail id is unset, no guardrailConfig
    kwarg is passed. Preserves pre-DeployH-24 Converse call shape."""
    monkeypatch.delenv("PRAJ_BEDROCK_GUARDRAIL_ID", raising=False)
    from praj.config import get_settings
    get_settings.cache_clear()

    from praj.engines.bedrock_extractor import BedrockExtractor
    from praj.engines.parsing import Block
    client = _CaptureConverseClient()
    extractor = BedrockExtractor(client=client)
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "x", "kind": "LINE"},
    ]
    extractor.extract(blocks, kind="invoice")
    assert client.calls
    assert "guardrailConfig" not in client.calls[0]

    get_settings.cache_clear()


# =====================================================================
# 4. GlobalRuleAudit migration reachable
# =====================================================================


def test_global_rule_audit_migration_is_current_head():
    """DeployH-24 (4): 0005_global_rule_audit_revoke must be the Alembic
    head so deploy.ps1 Invoke-Migrations advances through it."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option(
        "script_location",
        str(REPO_ROOT / "praj" / "data" / "migrations"),
    )
    script = ScriptDirectory.from_config(cfg)
    assert script.get_current_head() == "0005_global_rule_audit_revoke"


def test_global_rule_audit_migration_down_revision_points_at_0004():
    """Migration chain must be intact; fail-closed if the chain breaks."""
    mig = REPO_ROOT / "praj" / "data" / "migrations" / "versions" / "0005_global_rule_audit_revoke.py"
    body = mig.read_text(encoding="utf-8")
    assert 'down_revision: str | None = "0004_sweeper_privileged_rls"' in body
    assert 'revision: str = "0005_global_rule_audit_revoke"' in body
    assert "_is_postgres" in body
    assert "REVOKE SELECT ON global_rule_audit FROM PUBLIC" in body


# =====================================================================
# 5. IAM mirror consistency
# =====================================================================


# =====================================================================
# DeployH-25: build_deps must set tenant ContextVar before session_scope
# =====================================================================


def test_build_deps_sets_tenant_context_before_opening_db_session(monkeypatch):
    """DeployH-25 (2026-12-01): staging surfaced a RuntimeError from
    session_scope's R2 invariant:
        'session_scope() requires an active tenant on Postgres.'
    build_deps opened a DB session via session_scope() BEFORE the
    dispatcher's set_current_tenant fired, so the tenant ContextVar was
    empty when session_scope checked it. This test guards the fix: the
    tenant must be set before session_scope is called, and the token
    must be returned on the deps dict so the handler can reset it."""
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    import sys as _sys
    _sys.modules.pop("praj.workflow.stage_deps", None)
    import types as _types
    fake_boto3 = _types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(_sys.modules, "boto3", fake_boto3)

    # Spy on session_scope: it must observe a non-empty tenant when entered.
    from praj.data.tenancy import _current_tenant
    observed_tenants: list[str | None] = []

    class _SpyCM:
        def __enter__(self):
            observed_tenants.append(_current_tenant.get())
            return object()

        def __exit__(self, *_):
            return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _SpyCM())

    from praj.workflow.stage_deps import build_deps
    payload = {"tenant_id": "t-deployh25",
               "kind": "invoice", "document_id": "d",
               "schema_version": 1, "attempt_no": 1}

    _current_tenant.set("")  # ensure no leaked tenant from other tests
    deps = build_deps("arrival", payload)

    # session_scope saw the tenant we set via build_deps.
    assert observed_tenants == ["t-deployh25"], (
        f"DeployH-25: session_scope must observe payload tenant; got "
        f"{observed_tenants}"
    )
    # Token is on deps so the handler can reset it.
    assert deps.get("_tenant_token") is not None, (
        "DeployH-25: _tenant_token must be present on deps for handler reset"
    )
    # Current tenant is now set in the ContextVar (reset happens in handler).
    assert _current_tenant.get() == "t-deployh25"

    # Cleanup for subsequent tests.
    from praj.data.tenancy import reset_current_tenant
    reset_current_tenant(deps["_tenant_token"])
    get_settings.cache_clear()


def test_cfn_and_iam_mirror_s3_listbucket_includes_checkpoints_prefix():
    """DeployH-26 (2026-12-01): staging surfaced an AccessDenied on
    s3:ListBucket when S3LedgerStore.load GETs a non-existent ledger
    key on the first stage invocation (before any stage has written
    one). Root cause: the IAM policy allowed s3:ListBucket only on
    `raw/*` and `evidence/*` prefixes, not `checkpoints/*`. S3 refuses
    to leak key existence to unauthorised callers, so it returned
    AccessDenied instead of NoSuchKey -- and S3LedgerStore.load only
    handles NoSuchKey. Guard: both CFN inline and the JSON mirror must
    carry `checkpoints/*` in the ListBucket prefix set."""
    # CFN inline side.
    tree = _cfn()
    role_statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    cfn_listbucket_prefixes = None
    for s in role_statements:
        action = s.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "s3:ListBucket" in actions:
            cfn_listbucket_prefixes = (
                s.get("Condition", {})
                .get("StringLike", {})
                .get("s3:prefix", [])
            )
            break
    assert cfn_listbucket_prefixes is not None, (
        "CFN inline missing s3:ListBucket statement"
    )
    assert "checkpoints/*" in cfn_listbucket_prefixes, (
        f"DeployH-26: CFN inline s3:ListBucket must include checkpoints/*; "
        f"got {cfn_listbucket_prefixes}"
    )

    # JSON mirror side.
    iam_json = json.loads(
        (REPO_ROOT / "infra" / "iam" / "app-lambda.json").read_text(encoding="utf-8")
    )
    json_listbucket_prefixes = None
    for s in iam_json["Statement"]:
        if s.get("Sid") == "S3ListBucketPrefixScoped":
            json_listbucket_prefixes = (
                s.get("Condition", {})
                .get("StringLike", {})
                .get("s3:prefix", [])
            )
            break
    assert json_listbucket_prefixes is not None
    assert "checkpoints/*" in json_listbucket_prefixes, (
        f"DeployH-26: app-lambda.json mirror must include checkpoints/*; "
        f"got {json_listbucket_prefixes}"
    )


def test_cfn_lambda_role_write_conditions_use_tenantid_not_principaltag():
    """DeployH-27 (2026-12-02): staging surfaced an AccessDenied on
    s3:PutObject at arrival._handler. Root cause: the LambdaExecutionRole
    PutObject and BedrockInvokeModel conditions matched against
    ${aws:PrincipalTag/tenant_id}, but the Lambda runs under its own
    role (not via AssumeRole), so PrincipalTag was always empty -- every
    tagged write failed. Fix: match against !Ref TenantId (the stack
    is single-tenant-per-deploy). This guard prevents the dead
    PrincipalTag reference from being reintroduced."""
    tree = _cfn()
    role_statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )

    s3_put_cond_value = None
    bedrock_cond_value = None
    for s in role_statements:
        action = s.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "s3:PutObject" in actions:
            s3_put_cond_value = (
                s.get("Condition", {})
                .get("StringEquals", {})
                .get("s3:RequestObjectTag/prajai:tenant")
            )
        if "bedrock:InvokeModel" in actions:
            bedrock_cond_value = (
                s.get("Condition", {})
                .get("StringEquals", {})
                .get("aws:ResourceTag/prajai:tenant")
            )

    assert s3_put_cond_value is not None, (
        "LambdaExecutionRole missing s3:PutObject statement"
    )
    assert bedrock_cond_value is not None, (
        "LambdaExecutionRole missing bedrock:InvokeModel statement"
    )

    # The YAML loader short-tag shim constructs !Ref as the scalar
    # "TenantId". Reject any form of the old PrincipalTag reference.
    for cond_name, cond_value in (
        ("s3:PutObject", s3_put_cond_value),
        ("bedrock:InvokeModel", bedrock_cond_value),
    ):
        assert "PrincipalTag" not in str(cond_value), (
            f"DeployH-27: {cond_name} condition still references the dead "
            f"${{aws:PrincipalTag/tenant_id}} -- Lambda execution context "
            f"has no session tag. Got: {cond_value!r}"
        )
        assert "TenantId" in str(cond_value) or cond_value == "TenantId", (
            f"DeployH-27: {cond_name} condition must reference !Ref TenantId; "
            f"got {cond_value!r}"
        )


def test_build_deps_rejects_payload_without_tenant_id(monkeypatch):
    """R2 defence-in-depth: build_deps must refuse an empty tenant_id.
    dispatcher.validate_payload would normally reject the payload first,
    but build_deps runs BEFORE dispatch; if validate were ever skipped
    the DB session must still refuse to open with no tenant."""
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    from praj.config import get_settings
    get_settings.cache_clear()

    import sys as _sys
    _sys.modules.pop("praj.workflow.stage_deps", None)
    import types as _types
    fake_boto3 = _types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(_sys.modules, "boto3", fake_boto3)

    from praj.workflow.stage_deps import build_deps
    with pytest.raises(RuntimeError, match="tenant_id"):
        build_deps("arrival", {"tenant_id": "", "kind": "invoice",
                               "document_id": "d", "schema_version": 1,
                               "attempt_no": 1})
    get_settings.cache_clear()


def test_app_lambda_json_still_mirrors_cfn_inline_textract_grant():
    """DeployH-23 added textract:* to both the CFN inline and the
    app-lambda.json mirror. Guard: both still carry it after DeployH-24."""
    iam_json = json.loads(
        (REPO_ROOT / "infra" / "iam" / "app-lambda.json").read_text(encoding="utf-8")
    )
    sids = [s.get("Sid") for s in iam_json["Statement"]]
    assert "TextractAsyncParse" in sids

    tree = _cfn()
    role_statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    textract_present = False
    for s in role_statements:
        action = s.get("Action")
        if isinstance(action, str) and action == "textract:StartDocumentAnalysis":
            textract_present = True
            break
        if isinstance(action, list) and "textract:StartDocumentAnalysis" in action:
            textract_present = True
            break
    assert textract_present, (
        "DeployH-23 textract:* grant is missing from CFN inline policy"
    )
