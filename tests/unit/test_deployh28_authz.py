"""DeployH-28 regression guards (2026-12-02) -- tenant-scoped authorization.

Six axes guarded here:

1. ``_tenant_session(tenant_id)`` calls sts:AssumeRole with exactly one
   session tag (key="tenant_id", value=tenant_id), RoleArn from
   PRAJ_STAGE_ROLE_ARN, DurationSeconds=900.
2. Per-service client builders (_s3_client, _bedrock_client, etc.)
   route through the assumed-role Session when one is passed.
3. The session cache returns the SAME Session for repeat calls with the
   same tenant_id within TTL; a NEW Session for a different tenant_id;
   refreshes after TTL expiry.
4. When PRAJ_STAGE_ROLE_ARN is unset, _tenant_session returns None and
   the legacy single-process client builders are used (dev fallback).
5. CFN LambdaExecutionRole carries sts:AssumeRole on the stage role with
   tenant-tag conditions, iam:PassRole on TextractPublishRole with
   iam:PassedToService condition, and states:SendTaskSuccess /
   SendTaskFailure / SendTaskHeartbeat on Resource: "*".
6. CFN AppStageExecutionRole trust policy requires sts:TagKeys exactly
   ["tenant_id"] + aws:RequestTag/tenant_id non-empty, plus the full
   tenant-conditional Sid set in the inline policy; mirror file matches.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CFN_PATH = REPO_ROOT / "infra" / "cloudformation" / "main.yaml"


class _CfnLoader(yaml.SafeLoader):
    pass


def _tag_ctor(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CfnLoader.add_multi_constructor("!", _tag_ctor)


def _cfn():
    return yaml.load(CFN_PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


# =====================================================================
# 1-4. _tenant_session behaviour via boto3 shim
# =====================================================================


class _StsStubClient:
    """Captures assume_role kwargs; returns fixed creds."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def assume_role(self, **kw):
        self.calls.append(kw)
        return {
            "Credentials": {
                "AccessKeyId": "ASIAEXAMPLE",
                "SecretAccessKey": "secret",
                "SessionToken": "token",
                "Expiration": "2099-01-01T00:00:00Z",
            },
            "AssumedRoleUser": {
                "AssumedRoleId": "AROAEXAMPLE:praj-stage-x",
                "Arn": "arn:aws:sts::111:assumed-role/x/praj-stage-x",
            },
        }


class _FakeBoto3:
    """Minimal boto3 shim: client('sts') -> our stub; Session() records
    the creds and returns a session whose .client(svc) returns a
    service-name-tagged dict we can assert on later."""

    def __init__(self, sts_stub: _StsStubClient) -> None:
        self.sts = sts_stub
        self.sessions_built: list[dict] = []

    def client(self, service: str):
        if service == "sts":
            return self.sts
        raise RuntimeError(f"unexpected direct boto3.client({service!r})")

    def Session(self, **creds):
        self.sessions_built.append(creds)
        parent = self

        class _Session:
            def __init__(self):
                self.clients_built: list[str] = []

            def client(self, service: str):
                self.clients_built.append(service)
                return {"__service__": service,
                        "__access_key__": parent.sessions_built[-1]["aws_access_key_id"]}

        return _Session()


@pytest.fixture
def _fake_boto3(monkeypatch):
    """Install _FakeBoto3 into sys.modules so stage_deps picks it up on reload."""
    import sys as _sys
    import types as _types

    sts_stub = _StsStubClient()
    fake = _FakeBoto3(sts_stub)
    fake_mod = _types.ModuleType("boto3")
    fake_mod.client = fake.client
    fake_mod.Session = fake.Session
    monkeypatch.setitem(_sys.modules, "boto3", fake_mod)
    _sys.modules.pop("praj.workflow.stage_deps", None)
    yield fake, sts_stub


def test_tenant_session_calls_assume_role_with_exactly_tenant_id_tag(
    _fake_boto3, monkeypatch
):
    """Axis 1: sts:AssumeRole call shape."""
    monkeypatch.setenv("PRAJ_STAGE_ROLE_ARN",
                       "arn:aws:iam::111:role/praj-staging-app-stage-execution")
    _, sts_stub = _fake_boto3
    from praj.workflow.stage_deps import _tenant_session

    sess = _tenant_session("t-alpha")
    assert sess is not None
    assert len(sts_stub.calls) == 1
    kw = sts_stub.calls[0]
    assert kw["RoleArn"].endswith("praj-staging-app-stage-execution")
    assert kw["DurationSeconds"] == 900
    assert kw["Tags"] == [{"Key": "tenant_id", "Value": "t-alpha"}], (
        f"DeployH-28: AssumeRole must set exactly one session tag "
        f"tenant_id=<payload tenant>; got {kw['Tags']}"
    )
    assert "t-alpha" in kw["RoleSessionName"]


def test_tenant_session_caches_per_tenant_within_ttl(_fake_boto3, monkeypatch):
    """Axis 3: same tenant_id within TTL returns the same Session (one
    AssumeRole call); different tenant_id forces a new AssumeRole."""
    monkeypatch.setenv("PRAJ_STAGE_ROLE_ARN",
                       "arn:aws:iam::111:role/praj-staging-app-stage-execution")
    _, sts_stub = _fake_boto3
    from praj.workflow.stage_deps import _TENANT_SESSIONS, _tenant_session
    _TENANT_SESSIONS.clear()

    s1 = _tenant_session("t-alpha")
    s2 = _tenant_session("t-alpha")
    assert s1 is s2
    assert len(sts_stub.calls) == 1, "same tenant -> one AssumeRole"

    s3 = _tenant_session("t-beta")
    assert s3 is not s1
    assert len(sts_stub.calls) == 2, "different tenant -> second AssumeRole"


def test_tenant_session_refreshes_after_ttl_expiry(_fake_boto3, monkeypatch):
    """Axis 3 (cont): past the TTL, AssumeRole is called again."""
    monkeypatch.setenv("PRAJ_STAGE_ROLE_ARN",
                       "arn:aws:iam::111:role/praj-staging-app-stage-execution")
    _, sts_stub = _fake_boto3
    from praj.workflow import stage_deps
    stage_deps._TENANT_SESSIONS.clear()

    stage_deps._tenant_session("t-alpha")
    assert len(sts_stub.calls) == 1

    _, sess = stage_deps._TENANT_SESSIONS["t-alpha"]
    stage_deps._TENANT_SESSIONS["t-alpha"] = (time.time() - 1, sess)

    stage_deps._tenant_session("t-alpha")
    assert len(sts_stub.calls) == 2, "expired cache entry -> new AssumeRole"


def test_tenant_session_returns_none_when_env_unset(_fake_boto3, monkeypatch):
    """Axis 4: dev / unit-test path. Absent env => no AssumeRole."""
    monkeypatch.delenv("PRAJ_STAGE_ROLE_ARN", raising=False)
    _, sts_stub = _fake_boto3
    from praj.workflow.stage_deps import _tenant_session
    assert _tenant_session("t-alpha") is None
    assert len(sts_stub.calls) == 0


def test_client_builders_route_through_tenant_session_when_present(
    _fake_boto3, monkeypatch
):
    """Axis 2: _s3_client / _textract_client / _bedrock_client / _kms_client
    build from the Session when one is passed."""
    monkeypatch.setenv("PRAJ_STAGE_ROLE_ARN",
                       "arn:aws:iam::111:role/praj-staging-app-stage-execution")
    from praj.workflow import stage_deps
    stage_deps._TENANT_SESSIONS.clear()
    stage_deps._LEGACY_CLIENTS.clear()

    sess = stage_deps._tenant_session("t-alpha")
    assert sess is not None

    for builder, service in (
        (stage_deps._s3_client, "s3"),
        (stage_deps._textract_client, "textract"),
        (stage_deps._bedrock_client, "bedrock-runtime"),
        (stage_deps._kms_client, "kms"),
    ):
        client = builder(sess)
        assert isinstance(client, dict)
        assert client["__service__"] == service
        assert client["__access_key__"] == "ASIAEXAMPLE"


# =====================================================================
# 5-6. CFN structure guards
# =====================================================================


def test_lambda_execution_role_has_assume_role_on_stage_role():
    """Axis 5a: LambdaExecutionRole can AssumeRole on AppStageExecutionRole
    with tenant_id session-tag restrictions."""
    tree = _cfn()
    statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    found = None
    for s in statements:
        action = s.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "sts:AssumeRole" in actions:
            found = s
            break
    assert found is not None, "sts:AssumeRole statement missing"
    assert "sts:TagSession" in (
        found["Action"] if isinstance(found["Action"], list) else [found["Action"]]
    ), "sts:TagSession must accompany sts:AssumeRole"
    assert "app-stage-execution" in str(found.get("Resource", "")), (
        f"AssumeRole must target the stage role; got {found.get('Resource')!r}"
    )
    cond = found.get("Condition", {})
    assert cond.get("ForAllValues:StringEquals", {}).get("sts:TagKeys") == ["tenant_id"], (
        f"TagSession must restrict TagKeys to exactly ['tenant_id']; got {cond}"
    )


def test_lambda_execution_role_has_passrole_on_textract_publish():
    """Axis 5b: iam:PassRole on TextractPublishRole with iam:PassedToService
    pinning the pass to textract.amazonaws.com."""
    tree = _cfn()
    statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    passrole = None
    for s in statements:
        action = s.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "iam:PassRole" in actions:
            passrole = s
            break
    assert passrole is not None, "iam:PassRole statement missing"
    passed_to = (
        passrole.get("Condition", {})
        .get("StringEquals", {})
        .get("iam:PassedToService")
    )
    assert passed_to == "textract.amazonaws.com", (
        f"iam:PassRole must use iam:PassedToService=textract...; got {passed_to!r}"
    )


def test_lambda_execution_role_sfn_callbacks_use_resource_star():
    """Axis 5c: SendTaskSuccess/Failure/Heartbeat MUST use Resource: "*"
    per AWS docs -- task-token actions don't support resource-level perms."""
    tree = _cfn()
    statements = (
        tree["Resources"]["LambdaExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    callback_stmt = None
    for s in statements:
        action = s.get("Action")
        actions = action if isinstance(action, list) else [action]
        if "states:SendTaskSuccess" in actions:
            callback_stmt = s
            break
    assert callback_stmt is not None
    actions = (callback_stmt["Action"]
               if isinstance(callback_stmt["Action"], list)
               else [callback_stmt["Action"]])
    for a in ("states:SendTaskSuccess", "states:SendTaskFailure",
              "states:SendTaskHeartbeat"):
        assert a in actions, f"{a} missing from callback statement"
    assert callback_stmt["Resource"] == "*", (
        f"SFN task-token callback Resource must be '*'; got {callback_stmt['Resource']!r}"
    )


def test_app_stage_execution_role_trust_requires_tenant_id_tag():
    """Axis 6: AppStageExecutionRole's trust policy requires the AssumeRole
    caller to supply exactly one tag named tenant_id with non-empty value."""
    tree = _cfn()
    trust = (
        tree["Resources"]["AppStageExecutionRole"]
        ["Properties"]["AssumeRolePolicyDocument"]
    )
    stmts = trust["Statement"]
    assert len(stmts) == 1
    s = stmts[0]
    actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
    assert "sts:AssumeRole" in actions
    assert "sts:TagSession" in actions
    cond = s["Condition"]
    assert cond["ForAllValues:StringEquals"]["sts:TagKeys"] == ["tenant_id"]
    assert cond["StringLike"]["aws:RequestTag/tenant_id"] == "*"


def test_app_stage_execution_role_has_tenant_conditional_perms():
    """Axis 6 (cont): AppStageExecutionRole carries the full tenant-
    conditional Sid set with PrincipalTag conditions on S3 Put/Get/Bedrock."""
    tree = _cfn()
    stmts = (
        tree["Resources"]["AppStageExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    sids = {s.get("Sid"): s for s in stmts}
    for required_sid in ("S3ListBucketPrefixScoped", "S3ReadTenantTagged",
                         "S3WriteRequireTenantTag", "BedrockInvokeTenantScoped",
                         "KmsSignEvidencePack", "KmsDataKey",
                         "TextractAsyncParse", "ComprehendDetectPii"):
        assert required_sid in sids, (
            f"AppStageExecutionRole missing Sid {required_sid!r}"
        )

    put_cond = (
        sids["S3WriteRequireTenantTag"]
        .get("Condition", {})
        .get("StringEquals", {})
        .get("s3:RequestObjectTag/prajai:tenant")
    )
    assert "PrincipalTag/tenant_id" in str(put_cond), (
        f"S3WriteRequireTenantTag must condition on PrincipalTag; got {put_cond!r}"
    )


def test_cfn_appfunction_env_wires_praj_stage_role_arn():
    """The env var the Lambda reads at build_deps time must be set."""
    tree = _cfn()
    env = (
        tree["Resources"]["AppFunction"]
        ["Properties"]["Environment"]["Variables"]
    )
    assert "PRAJ_STAGE_ROLE_ARN" in env


def test_deployh33_tenant_kms_key_allows_textract_service_principal():
    """DeployH-33 (2026-12-02): TenantKmsKey must grant the Textract
    service principal kms:Decrypt. Textract's async pipeline processes
    the source PDF in its own infrastructure under its service identity;
    the caller's grant on AppStageExecutionRole covers only the
    synchronous S3 read during StartDocumentAnalysis. Without this
    resource-based grant the Start call returns the staging-observed
    error::

        Praj.ParseFailed: textract_failed:InvalidS3ObjectException

    aws:SourceAccount must scope the grant to the stack account to
    prevent cross-account Textract from using the key (confused-deputy).
    """
    tree = _cfn()
    statements = (
        tree["Resources"]["TenantKmsKey"]
        ["Properties"]["KeyPolicy"]["Statement"]
    )
    textract_stmts = [
        s for s in statements
        if (s.get("Principal") or {}).get("Service") == "textract.amazonaws.com"
    ]
    assert textract_stmts, (
        "TenantKmsKey must grant textract.amazonaws.com -- Textract async "
        "processing fails with InvalidS3ObjectException otherwise."
    )
    assert len(textract_stmts) == 1, (
        f"Expected exactly one Textract grant; got {len(textract_stmts)}"
    )
    stmt = textract_stmts[0]
    assert stmt.get("Effect") == "Allow"
    action = stmt.get("Action")
    actions = action if isinstance(action, list) else [action]
    assert "kms:Decrypt" in actions, (
        f"Textract grant must include kms:Decrypt; got {actions}"
    )
    # Confused-deputy guard: must scope by aws:SourceAccount.
    source_account = (
        stmt.get("Condition", {})
        .get("StringEquals", {})
        .get("aws:SourceAccount")
    )
    assert source_account is not None, (
        "Textract grant must scope by aws:SourceAccount to prevent "
        "cross-account Textract from using this CMK (confused-deputy)."
    )


def test_app_stage_execution_json_mirror_matches_cfn_sid_set():
    """The app-stage-execution.json mirror must list the same Sid set
    as the CFN inline. Drift is a project-level defect."""
    tree = _cfn()
    cfn_sids = {
        s.get("Sid")
        for s in tree["Resources"]["AppStageExecutionRole"]
        ["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        if s.get("Sid")
    }
    mirror = json.loads(
        (REPO_ROOT / "infra" / "iam" / "app-stage-execution.json")
        .read_text(encoding="utf-8")
    )
    mirror_sids = {s.get("Sid") for s in mirror["Statement"] if s.get("Sid")}
    assert cfn_sids == mirror_sids, (
        f"app-stage-execution.json <-> CFN drift. "
        f"CFN only: {cfn_sids - mirror_sids}; "
        f"mirror only: {mirror_sids - cfn_sids}"
    )
