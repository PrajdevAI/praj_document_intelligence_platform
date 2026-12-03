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
    # DeployH-39 (2026-12-03): BedrockInvokeTenantScoped was split into
    # BedrockInvokeTenantAppProfile (application-inference-profile,
    # tenant-tagged) + BedrockInvokeUnderlyingModelsViaAppProfile
    # (foundation models + system inference profiles, pinned via
    # bedrock:InferenceProfileArn to this stack account's app profile).
    for required_sid in ("S3ListBucketPrefixScoped", "S3ReadTenantTagged",
                         "S3WriteRequireTenantTag",
                         "BedrockInvokeTenantAppProfile",
                         "BedrockInvokeUnderlyingModelsViaAppProfile",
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


def test_deployh39_bedrock_app_profile_grant_preserves_tenant_isolation():
    """DeployH-39 (2026-12-03): the Bedrock grant on
    AppStageExecutionRole must carry TWO statements:

      a) BedrockInvokeTenantAppProfile:
         - Action includes bedrock:InvokeModel AND bedrock:Converse
         - Resource is the application-inference-profile ARN pattern
           scoped to this stack's Region+AccountId
         - Condition.StringEquals.aws:ResourceTag/prajai:tenant ==
           ${aws:PrincipalTag/tenant_id}  (the tenant gate)

      b) BedrockInvokeUnderlyingModelsViaAppProfile:
         - Action includes bedrock:InvokeModel AND bedrock:Converse
         - Resource covers system inference profiles and foundation
           models with cross-region shapes
         - Condition.StringLike.bedrock:InferenceProfileArn pins the
           call to an application-inference-profile in this account

    Failing fast if either statement is weakened or dropped.
    """
    tree = _cfn()
    stmts = (
        tree["Resources"]["AppStageExecutionRole"]
        ["Properties"]["Policies"][0]
        ["PolicyDocument"]["Statement"]
    )
    sids = {s.get("Sid"): s for s in stmts}

    # ---- (a) Tenant-tagged application-inference-profile gate ----
    app = sids.get("BedrockInvokeTenantAppProfile")
    assert app is not None, "DeployH-39: BedrockInvokeTenantAppProfile missing"
    actions = app.get("Action") or []
    actions = actions if isinstance(actions, list) else [actions]
    assert "bedrock:InvokeModel" in actions
    # DeployH-40 (2026-12-03): bedrock:Converse is NOT a valid IAM
    # action -- the Converse API is served under bedrock:InvokeModel.
    # DeployH-39 added it in error; DeployH-40 removed it. Guard
    # against reintroduction.
    assert "bedrock:Converse" not in actions, (
        "DeployH-40: bedrock:Converse is not a valid IAM action; "
        "the Converse API is served under bedrock:InvokeModel"
    )
    resource = app.get("Resource")
    resource_list = resource if isinstance(resource, list) else [resource]
    assert any(
        "application-inference-profile" in (r or "") for r in resource_list
    ), (
        f"DeployH-39: Resource must target application-inference-profile; "
        f"got {resource!r}"
    )
    assert not any(
        "application-inference-profile" not in (r or "") for r in resource_list
    ), (
        f"DeployH-39: tenant-gated statement must ONLY target "
        f"application-inference-profile (no wildcard-slip); got {resource!r}"
    )
    tag_cond = (
        app.get("Condition", {})
        .get("StringEquals", {})
        .get("aws:ResourceTag/prajai:tenant")
    )
    assert "PrincipalTag/tenant_id" in str(tag_cond), (
        f"DeployH-39: tenant tag condition missing or weakened; got {tag_cond!r}"
    )

    # ---- (b) Underlying resources, pinned via InferenceProfileArn ----
    under = sids.get("BedrockInvokeUnderlyingModelsViaAppProfile")
    assert under is not None, (
        "DeployH-39: BedrockInvokeUnderlyingModelsViaAppProfile missing"
    )
    actions = under.get("Action") or []
    actions = actions if isinstance(actions, list) else [actions]
    assert "bedrock:InvokeModel" in actions
    # DeployH-40: bedrock:Converse is not a valid IAM action (see
    # Statement A assertion above).
    assert "bedrock:Converse" not in actions, (
        "DeployH-40: bedrock:Converse is not a valid IAM action; "
        "the Converse API is served under bedrock:InvokeModel"
    )
    resources = under.get("Resource") or []
    resources = resources if isinstance(resources, list) else [resources]
    joined = " ".join(resources)
    assert "foundation-model/" in joined, (
        f"DeployH-39: underlying grant must cover foundation-model resources; "
        f"got {resources!r}"
    )
    assert "inference-profile/" in joined, (
        f"DeployH-39: underlying grant must cover system inference profiles; "
        f"got {resources!r}"
    )
    # Must NOT include application-inference-profile here -- that is
    # exclusively covered by the tenant-tagged statement (a).
    assert "application-inference-profile" not in joined, (
        f"DeployH-39: underlying grant must NOT include "
        f"application-inference-profile (tenant tag check lives in "
        f"statement (a)); got {resources!r}"
    )
    ip_cond = (
        under.get("Condition", {})
        .get("StringLike", {})
        .get("bedrock:InferenceProfileArn")
    )
    assert ip_cond is not None, (
        "DeployH-39: underlying grant must condition on "
        "bedrock:InferenceProfileArn so direct foundation-model calls "
        "bypassing an app profile are rejected"
    )
    assert "application-inference-profile" in str(ip_cond), (
        f"DeployH-39: InferenceProfileArn condition must pin to an "
        f"application-inference-profile ARN; got {ip_cond!r}"
    )


def test_deployh40_tenant_inference_profiles_cfn_wiring():
    """DeployH-40 (2026-12-03): the CFN template must declare a
    TenantInferenceProfiles Parameter (Type String, Default "{}")
    AND wire it as PRAJ_TENANT_INFERENCE_PROFILES on AppFunction.
    Pre-fix, the operator could only land the map on Lambda via a
    manual update-function-configuration call that CFN overwrote on
    every apply.
    """
    tree = _cfn()

    params = tree.get("Parameters") or {}
    assert "TenantInferenceProfiles" in params, (
        "DeployH-40: CFN must declare a TenantInferenceProfiles "
        "Parameter so the operator's tenant->profile map persists "
        "across deploys."
    )
    p = params["TenantInferenceProfiles"]
    assert p.get("Type") == "String", (
        f"DeployH-40: Parameter Type must be String; got {p.get('Type')!r}"
    )
    assert p.get("Default") == "{}", (
        f"DeployH-40: Default must be '{{}}' (empty JSON map); got "
        f"{p.get('Default')!r}"
    )

    env = (
        tree["Resources"]["AppFunction"]
        ["Properties"]["Environment"]["Variables"]
    )
    assert "PRAJ_TENANT_INFERENCE_PROFILES" in env, (
        "DeployH-40: AppFunction must set PRAJ_TENANT_INFERENCE_PROFILES "
        "(praj/config.py:258 reads it)"
    )
    # _CfnLoader strips intrinsic tags to raw scalars; !Ref
    # TenantInferenceProfiles becomes the string
    # "TenantInferenceProfiles".
    assert env["PRAJ_TENANT_INFERENCE_PROFILES"] == "TenantInferenceProfiles", (
        f"DeployH-40: PRAJ_TENANT_INFERENCE_PROFILES must be "
        f"!Ref TenantInferenceProfiles (got "
        f"{env['PRAJ_TENANT_INFERENCE_PROFILES']!r})"
    )


def test_deployh40_staging_params_associates_t_alpha_with_app_profile():
    """DeployH-40 (2026-12-03): scripts/deploy/params.staging.json
    must set TenantInferenceProfiles to a JSON string that associates
    t-alpha with the existing application inference profile ARN. The
    staging deploy inherits this param via deploy.ps1 Invoke-Apply,
    which feeds it to cloudformation create-change-set as
    ParameterKey=TenantInferenceProfiles.
    """
    import json
    staging = json.loads(
        (REPO_ROOT / "scripts" / "deploy" / "params.staging.json")
        .read_text(encoding="utf-8")
    )
    raw = staging.get("TenantInferenceProfiles")
    assert raw is not None, (
        "DeployH-40: TenantInferenceProfiles key missing from staging "
        "params; the operator's tenant->profile map won't land on "
        "AppFunction env."
    )
    # The value is a JSON string (nested encoding).
    mapping = json.loads(raw)
    assert isinstance(mapping, dict)
    assert "t-alpha" in mapping, (
        f"DeployH-40: staging params must associate t-alpha; got "
        f"keys={list(mapping)}"
    )
    arn = mapping["t-alpha"]
    assert arn.endswith("ijkzr4sn3ykt"), (
        f"DeployH-40: t-alpha must be associated with the operator's "
        f"existing application inference profile ending ijkzr4sn3ykt; "
        f"got {arn!r}"
    )
    assert "application-inference-profile" in arn, (
        f"DeployH-40: ARN must target application-inference-profile "
        f"(not plain inference-profile or foundation-model); got {arn!r}"
    )


def test_deployh38_bedrock_model_id_default_is_not_eol():
    """DeployH-38 (2026-12-03): the Python default for
    settings.bedrock_model_id must NOT be the EOL'd Haiku 3
    (anthropic.claude-3-haiku-20240307-v1:0 -- Bedrock returns
    ResourceNotFoundException "This model version has reached the end
    of its life"). The replacement default is the Haiku 4.5 cross-
    region inference profile.
    """
    import os

    import praj.config as _cfg
    # Clear any override from a prior test so we exercise the real default.
    saved = os.environ.pop("PRAJ_BEDROCK_MODEL_ID", None)
    try:
        _cfg.get_settings.cache_clear()
        s = _cfg.get_settings()
    finally:
        if saved is not None:
            os.environ["PRAJ_BEDROCK_MODEL_ID"] = saved
        _cfg.get_settings.cache_clear()
    assert s.bedrock_model_id != "anthropic.claude-3-haiku-20240307-v1:0", (
        "DeployH-38: default model id must not be the EOL'd Haiku 3"
    )
    assert "claude-3-haiku-20240307" not in s.bedrock_model_id, (
        f"DeployH-38: default model id must not reference the EOL'd Haiku 3 "
        f"(got {s.bedrock_model_id!r})"
    )
    assert s.bedrock_model_id.startswith("us.anthropic.claude-haiku-"), (
        f"DeployH-38: default must be a cross-region inference profile for "
        f"a current Haiku; got {s.bedrock_model_id!r}"
    )


def test_deployh38_cfn_declares_bedrock_model_id_parameter_and_wires_env():
    """DeployH-38 (2026-12-03): the CFN template must declare a
    BedrockModelId Parameter and wire it as PRAJ_BEDROCK_MODEL_ID on
    AppFunction. Pre-fix, deploy.ps1 validated the param in
    params.*.json but the template had no matching Parameter, so the
    operator's value was silently discarded and the Lambda used the
    hardcoded praj/config.py default.
    """
    tree = _cfn()

    # Parameter exists and defaults to a non-EOL model id.
    params = tree.get("Parameters") or {}
    assert "BedrockModelId" in params, (
        "DeployH-38: CFN must declare a BedrockModelId Parameter so "
        "params.*.json BedrockModelId values flow through to the Lambda"
    )
    default = params["BedrockModelId"].get("Default", "")
    assert default and "claude-3-haiku-20240307" not in default, (
        f"DeployH-38: BedrockModelId Default must not reference EOL'd "
        f"Haiku 3; got {default!r}"
    )

    # AppFunction env maps PRAJ_BEDROCK_MODEL_ID from the parameter.
    env = (
        tree["Resources"]["AppFunction"]
        ["Properties"]["Environment"]["Variables"]
    )
    assert "PRAJ_BEDROCK_MODEL_ID" in env, (
        "DeployH-38: AppFunction must set PRAJ_BEDROCK_MODEL_ID "
        "(praj/config.py:233 reads it)"
    )
    # _CfnLoader strips intrinsic tags to raw scalars; !Ref BedrockModelId
    # becomes the string "BedrockModelId".
    assert env["PRAJ_BEDROCK_MODEL_ID"] == "BedrockModelId", (
        f"DeployH-38: PRAJ_BEDROCK_MODEL_ID must be !Ref BedrockModelId "
        f"(got {env['PRAJ_BEDROCK_MODEL_ID']!r})"
    )


def test_deployh36_textract_publish_role_has_kms_grants_scoped_to_tenant_cmk():
    """DeployH-36 (2026-12-03): TextractPublishRole must carry
    kms:GenerateDataKey + kms:Decrypt on TenantKmsKey. The completion
    topic is SSE-KMS encrypted; publishing to it needs the publisher to
    generate a per-message data key under the CMK. Without this grant,
    SNS Publish from Textract fails with KMSAccessDeniedException.

    Scope invariants:
      * Exactly one KMS statement.
      * Resource is pinned to TenantKmsKey (no wildcard, no cross-key).
      * Actions include BOTH kms:GenerateDataKey AND kms:Decrypt.
      * The sibling sns:Publish statement is still present.
    """
    tree = _cfn()
    policy = (
        tree["Resources"]["TextractPublishRole"]
        ["Properties"]["Policies"][0]
    )
    statements = policy["PolicyDocument"]["Statement"]

    sns_pub = [
        s for s in statements
        if "sns:Publish" in (
            [s.get("Action")] if isinstance(s.get("Action"), str)
            else (s.get("Action") or [])
        )
    ]
    assert sns_pub, "sns:Publish statement must remain on TextractPublishRole"

    kms_stmts = [
        s for s in statements
        if any(
            (a or "").startswith("kms:")
            for a in (
                [s.get("Action")] if isinstance(s.get("Action"), str)
                else (s.get("Action") or [])
            )
        )
    ]
    assert len(kms_stmts) == 1, (
        f"DeployH-36: expected exactly one KMS statement on "
        f"TextractPublishRole; got {len(kms_stmts)}"
    )
    stmt = kms_stmts[0]
    assert stmt.get("Effect") == "Allow"

    action = stmt.get("Action")
    actions = action if isinstance(action, list) else [action]
    assert "kms:GenerateDataKey" in actions, (
        f"DeployH-36: must grant kms:GenerateDataKey; got {actions}"
    )
    assert "kms:Decrypt" in actions, (
        f"DeployH-36: must grant kms:Decrypt; got {actions}"
    )
    assert not any(a == "kms:*" or a.endswith("*") for a in actions), (
        f"DeployH-36: KMS actions must be exactly enumerated (no wildcard); "
        f"got {actions}"
    )

    # _CfnLoader strips CFN intrinsic tags to raw scalars, so
    # ``!GetAtt TenantKmsKey.Arn`` lands here as the string
    # "TenantKmsKey.Arn". ``!Ref TenantKmsKey`` would land as
    # "TenantKmsKey" (no .Arn suffix), so the suffix is the
    # unambiguous signal we have the GetAtt form.
    resource = stmt.get("Resource")
    assert resource == "TenantKmsKey.Arn", (
        f"DeployH-36: KMS Resource must be !GetAtt TenantKmsKey.Arn "
        f"(not !Ref, not a wildcard, not a different key); got {resource!r}"
    )


def test_deployh35_textract_sns_topic_name_begins_with_amazon_textract():
    """DeployH-35 (2026-12-02): Amazon Textract's async publish layer
    requires the SNS topic name to begin with the literal prefix
    ``AmazonTextract``. If it does not, Textract silently drops every
    publish on job completion -- the completion Lambda never fires,
    and the SFN state machine hangs at ``waitForTaskToken`` until SFN's
    own timeout. No error class surfaces because SNS::Publish returns
    200 to Textract regardless.

    Reference:
      https://docs.aws.amazon.com/textract/latest/dg/api-async.html

    This guard fails fast locally if someone renames the topic to a
    non-conforming prefix. Pair with the logical-resource-id rule:
    the LRI stays ``TextractCompletionTopic`` for internal consistency;
    only the user-visible TopicName carries the AWS-required prefix.
    """
    tree = _cfn()
    topic = tree["Resources"]["TextractCompletionTopic"]
    topic_name_fn = topic["Properties"]["TopicName"]
    # Topic name is !Sub "AmazonTextract-praj-${Env}-completion" --
    # the Sub string literal must start with ``AmazonTextract``
    # regardless of how ${Env} resolves.
    if isinstance(topic_name_fn, dict):
        # YAML short tags survive as {"Fn::Sub": "literal"} in the dict form.
        sub_literal = topic_name_fn.get("Fn::Sub") or topic_name_fn.get("!Sub")
    else:
        sub_literal = topic_name_fn
    assert isinstance(sub_literal, str), (
        f"TextractCompletionTopic.TopicName must be a Sub literal string; "
        f"got {type(topic_name_fn).__name__}: {topic_name_fn!r}"
    )
    assert sub_literal.startswith("AmazonTextract"), (
        f"DeployH-35: TopicName Sub literal must begin with "
        f"'AmazonTextract' or Textract silently drops the publish on "
        f"async completion. Got: {sub_literal!r}"
    )
    # Encryption preserved -- KmsMasterKeyId must still point at the
    # tenant CMK after any future rename.
    assert topic["Properties"].get("KmsMasterKeyId"), (
        "TextractCompletionTopic must remain KMS-encrypted"
    )


def test_deployh34_tenant_kms_key_does_not_grant_textract_service():
    """DeployH-34 (2026-12-02): regression-direction guard. The
    DeployH-33 probe (scripts/probe_textract_outputconfig.ps1) proved
    that InvalidS3ObjectException was caused by Textract's OutputConfig
    write path, NOT by Textract reading the source PDF. The tenant-safe
    fix lives in parse.py (OutputConfig removed), so this CMK must NOT
    grant the Textract service principal. Keeping the CMK blast radius
    narrow is a tenant-isolation invariant.

    If a future edit grants textract.amazonaws.com on TenantKmsKey, it
    reopens the blast-radius risk without justification and this test
    fails fast. Raise the issue in a separate ticket with a concrete
    read path that requires the grant (we do not currently have one).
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
    assert not textract_stmts, (
        "DeployH-34: TenantKmsKey must NOT grant textract.amazonaws.com. "
        "If a Textract flow needs CMK access, remove OutputConfig and "
        "use GetDocumentAnalysis instead (textract_completion_handler.py "
        "pattern). See DeployH-34 Ch.8 narrative."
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
