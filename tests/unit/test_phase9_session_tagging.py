"""Phase 9 — per-tenant SFN session tagging (SEC-H4 primary enforcement).

The IAM session-tag condition is only meaningful if the SFN execution
actually runs under a session that carries ``aws:PrincipalTag/tenant_id``.
These tests cover the three claim points:

1. IngestLambda inline handler calls ``sts.assume_role`` with the right
   tenant-tag + ``TransitiveTagKeys=["tenant_id"]`` before
   ``start_execution``.
2. The IAM policy JSON on ``infra/iam/step-functions.json`` keys its
   S3 tag-match on ``aws:PrincipalTag/tenant_id`` (defence-in-depth note
   removed).
3. ``infra/cloudformation/main.yaml`` carries the new
   ``SfnExecutionRole`` with trust that permits
   ``sts:TagSession`` from the IngestLambda role, the fixed role names,
   and the ``PRAJ_SFN_EXECUTION_ROLE_ARN`` env var on IngestLambda.

Note: moto's IAM policy simulator does not evaluate
``aws:PrincipalTag`` conditions, so the "forged tenant-tag session is
rejected" claim is asserted structurally against the policy JSON rather
than by a live simulation.
"""
from __future__ import annotations

import json
import re
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MAIN_YAML = (REPO / "infra" / "cloudformation" / "main.yaml").read_text()
SFN_IAM = json.loads(
    (REPO / "infra" / "iam" / "step-functions.json").read_text()
)


# ---------- 1. IngestLambda inline-handler shape -------------------------


def _extract_ingest_inline() -> str:
    """Pull the IngestLambda ``ZipFile: |`` block out of main.yaml.

    Strip the 10-space YAML indent manually; ``textwrap.dedent`` is
    defeated by blank lines that don't share the prefix.
    """
    # DOTALL on the lead; the body pattern itself must NOT let .* eat
    # newlines or the capture runs past the end of the ZipFile block.
    lead = re.search(r"IngestLambda:\s*\n.*?ZipFile:\s*\|\n", MAIN_YAML, re.DOTALL)
    assert lead is not None, "IngestLambda ZipFile start not found"
    body_lines: list[str] = []
    for line in MAIN_YAML[lead.end():].splitlines(keepends=True):
        if line.startswith("          "):
            body_lines.append(line[10:])
        elif line.strip() == "":
            body_lines.append("\n")
        else:
            break
    return "".join(body_lines)


def test_ingest_inline_calls_assume_role_with_tenant_tag(monkeypatch):
    """Load the inline handler as a module, stub boto3, drive handler()."""
    src = _extract_ingest_inline()

    # Fake clients capture what the handler calls.
    sts_calls: list[dict] = []
    sfn_calls: list[dict] = []
    s3_tagging = {
        "TagSet": [{"Key": "prajai:tenant", "Value": "t-alpha"}]
    }
    s3_head = {"ETag": '"deadbeef"'}  # single-part etag, no multipart fallback

    class _FakeS3:
        def get_object_tagging(self, **kw): return s3_tagging
        def head_object(self, **kw): return s3_head
        def get_object(self, **kw): return {"Body": types.SimpleNamespace(
            read=lambda: b"x")}

    class _FakeSfn:
        def start_execution(self, **kw):
            sfn_calls.append(kw)
            return {"executionArn": "arn:...:exec:1"}

    class _FakeSts:
        def assume_role(self, **kw):
            sts_calls.append(kw)
            return {"Credentials": {
                "AccessKeyId": "AKIA", "SecretAccessKey": "SEC",
                "SessionToken": "TOK",
            }}

    class _FakeBoto3:
        @staticmethod
        def client(name, **kw):
            if name == "s3": return _FakeS3()
            if name == "sts": return _FakeSts()
            if name == "stepfunctions": return _FakeSfn()
            raise AssertionError(f"unexpected client: {name}")

    # Build a module namespace, injecting the fake boto3 BEFORE exec.
    mod_ns: dict = {
        "__name__": "ingest_inline_under_test",
        "boto3": _FakeBoto3,
    }
    # The inline handler does `import boto3` at the top; override via env.
    import sys
    sys.modules["boto3"] = _FakeBoto3  # type: ignore[assignment]
    monkeypatch.setenv("PIPELINE_ARN", "arn:aws:states:us-east-1:111:stateMachine:sm")
    monkeypatch.setenv(
        "PRAJ_SFN_EXECUTION_ROLE_ARN",
        "arn:aws:iam::111:role/praj-dev-sfn-execution",
    )
    try:
        exec(compile(src, "<ingest-inline>", "exec"), mod_ns)  # noqa: S102 — handler lives as CFN inline ZipFile text, not an importable module
        event = {"Records": [{"body": {
            "Records": [{"s3": {
                "bucket": {"name": "praj-dev-ingest"},
                "object": {"key": "uploads/t-alpha/doc.pdf"},
            }}]
        }}]}
        result = mod_ns["handler"](event, None)
    finally:
        sys.modules.pop("boto3", None)

    assert result == {"processed": 1}
    # Assume-role call shape.
    assert len(sts_calls) == 1
    call = sts_calls[0]
    assert call["RoleArn"] == "arn:aws:iam::111:role/praj-dev-sfn-execution"
    assert call["RoleSessionName"].startswith("praj-t-alpha-")
    assert len(call["RoleSessionName"]) <= 64
    assert call["Tags"] == [{"Key": "tenant_id", "Value": "t-alpha"}]
    assert call["TransitiveTagKeys"] == ["tenant_id"]
    # SFN start_execution carries the valid StagePayload.
    assert len(sfn_calls) == 1
    payload = json.loads(sfn_calls[0]["input"])
    assert payload["tenant_id"] == "t-alpha"
    assert payload["attempt_no"] == 1


# ---------- 2. IAM policy structural assertions --------------------------


def test_sfn_iam_tag_condition_resolves_against_principal_tag():
    """The S3 tag conditions key on aws:PrincipalTag/tenant_id, which only
    resolves if the session itself is tenant-tagged (Phase 9)."""
    read_sid = next(
        s for s in SFN_IAM["Statement"] if s.get("Sid") == "ReadCheckpointsTenantScopedC9"
    )
    cond = read_sid["Condition"]["StringEquals"]
    assert cond["s3:ExistingObjectTag/prajai:tenant"] == "${aws:PrincipalTag/tenant_id}"

    write_sid = next(
        s for s in SFN_IAM["Statement"] if s.get("Sid") == "WriteCheckpoints"
    )
    cond = write_sid["Condition"]["StringEquals"]
    assert cond["s3:RequestObjectTag/prajai:tenant"] == "${aws:PrincipalTag/tenant_id}"


def test_sfn_iam_comment_names_phase9_as_primary():
    """Phase 9 flipped the comment from 'defence-in-depth only' to primary."""
    comment = SFN_IAM["_comment"]
    assert "Phase 9" in comment
    assert "sts:TagSession" in comment
    # Old "primary enforcement is in-handler" wording must be gone.
    assert "primary enforcement is in-handler" not in comment


def test_forged_tenant_tag_trust_condition_restricts_tag_keys():
    """FP-C1 — SfnExecutionRole trust Condition must restrict sts:TagKeys
    to exactly ["tenant_id"]. A forged assume_role with an extra key
    (e.g. admin) must be rejected by the trust itself, not relied on
    being filtered downstream.
    """
    # The trust lives in main.yaml, not step-functions.json.
    assert "TrustIngestLambdaWithTenantTag" in MAIN_YAML
    # Locate the trust Condition block for the Phase-9 statement. Grep
    # for the pattern immediately after the TrustIngestLambda Sid.
    trust_block = MAIN_YAML.split("TrustIngestLambdaWithTenantTag", 1)[1]
    # The body up to the next Sid: or Policies: ends the trust statement.
    stop = min(
        (trust_block.find(s) for s in ("\n      Policies:", "\n        - Sid:")
         if trust_block.find(s) > 0),
        default=len(trust_block),
    )
    trust_block = trust_block[:stop]
    assert "ForAllValues:StringEquals:" in trust_block
    assert 'sts:TagKeys: ["tenant_id"]' in trust_block
    assert 'aws:RequestTag/tenant_id: "*"' in trust_block


def test_ingest_lambda_grant_restricts_tag_keys_too():
    """FP-C1 (caller side) -- the IngestLambdaRole statement that grants
    sts:AssumeRole+sts:TagSession must carry the same TagKeys condition
    so an in-process forged tag cannot pass the caller-side IAM check."""
    # Grep around the sts:TagSession action for the condition block.
    idx = MAIN_YAML.find("ingest-lambda-inline")
    assert idx > 0
    inline_block = MAIN_YAML[idx:idx + 4000]
    assert "sts:TagSession" in inline_block
    assert 'sts:TagKeys: ["tenant_id"]' in inline_block


def test_ingest_inline_rejects_invalid_tenant_id_charset(monkeypatch):
    """FP-C1 (validator) -- a prajai:tenant tag with a character outside
    [A-Za-z0-9_-] raises BEFORE assume_role is called."""
    src = _extract_ingest_inline()

    sts_calls: list[dict] = []
    sfn_calls: list[dict] = []
    s3_tagging = {
        # Forge: injection attempt via session-tag key character set.
        "TagSet": [{"Key": "prajai:tenant", "Value": "t-alpha; evil"}]
    }

    class _FakeS3:
        def get_object_tagging(self, **kw): return s3_tagging
        def head_object(self, **kw): return {"ETag": '"deadbeef"'}
        def get_object(self, **kw):
            import types as t
            return {"Body": t.SimpleNamespace(read=lambda: b"x")}

    class _FakeSts:
        def assume_role(self, **kw):
            sts_calls.append(kw)
            raise AssertionError("assume_role must not fire on invalid tenant_id")

    class _FakeSfn:
        def start_execution(self, **kw):
            sfn_calls.append(kw)
            raise AssertionError("start_execution must not fire on invalid tenant_id")

    class _FakeBoto3:
        @staticmethod
        def client(name, **kw):
            if name == "s3": return _FakeS3()
            if name == "sts": return _FakeSts()
            if name == "stepfunctions": return _FakeSfn()
            raise AssertionError(f"unexpected client: {name}")

    import sys
    sys.modules["boto3"] = _FakeBoto3  # type: ignore[assignment]
    monkeypatch.setenv("PIPELINE_ARN", "arn:aws:states:us-east-1:111:stateMachine:sm")
    monkeypatch.setenv(
        "PRAJ_SFN_EXECUTION_ROLE_ARN",
        "arn:aws:iam::111:role/praj-dev-sfn-execution",
    )
    try:
        mod_ns: dict = {"__name__": "ingest_inline_validator"}
        exec(compile(src, "<ingest-inline>", "exec"), mod_ns)  # noqa: S102 — handler lives as CFN inline ZipFile text, not an importable module
        event = {"Records": [{"body": {
            "Records": [{"s3": {
                "bucket": {"name": "praj-dev-ingest"},
                "object": {"key": "uploads/t-alpha/doc.pdf"},
            }}]
        }}]}
        with pytest.raises(ValueError, match="invalid tenant_id"):
            mod_ns["handler"](event, None)
    finally:
        sys.modules.pop("boto3", None)
    assert sts_calls == []
    assert sfn_calls == []


# ---------- FP-C2 — SfnExecutionRole policy inlined, not empty -----------


def test_sfn_execution_role_policy_statements_inlined():
    """FP-C2 -- the CFN SfnExecutionRole inline policy must carry every
    Sid from step-functions.json. Empty policy is the bug this test
    prevents.

    Shortcut: match Sid: substrings inside the SfnExecutionRole block via
    text search rather than parse the CFN with its intrinsic-function
    short-tags. The reference policy in step-functions.json is JSON and
    parses cleanly; the authoritative Sid list comes from there.
    """
    # Locate the SfnExecutionRole block up to the next top-level resource.
    start = MAIN_YAML.index("SfnExecutionRole:")
    # Find the DocumentPipeline that follows -- rough but reliable bound.
    end = MAIN_YAML.index("DocumentPipeline:", start)
    role_block = MAIN_YAML[start:end]

    # Every Sid from step-functions.json must appear inlined.
    reference_sids = [s["Sid"] for s in SFN_IAM["Statement"] if "Sid" in s]
    assert reference_sids, "step-functions.json has no Sids"
    for sid in reference_sids:
        assert f"Sid: {sid}" in role_block, (
            f"SfnExecutionRole missing Sid {sid!r} from step-functions.json"
        )

    # The deployed path must carry a non-empty Statement list -- trailing
    # 'Statement: []' is the shape this test exists to forbid.
    assert "Statement: []" not in role_block
    # Sanity: the per-statement count in CFN should be >= the reference.
    cfn_sid_count = role_block.count("- Sid:")
    assert cfn_sid_count >= len(reference_sids), (
        f"SfnExecutionRole has {cfn_sid_count} Sids; "
        f"reference has {len(reference_sids)}"
    )


# ---------- FP-C3 — ASL embedded (not placeholder) -----------------------


def test_cfn_document_pipeline_asl_has_full_graph():
    """FP-C3 -- the deployed DefinitionString must carry the real state
    graph, not the Pass->End placeholder. Rough proxy: count state names
    appearing as JSON object keys inside the DocumentPipeline resource."""
    # Locate the DocumentPipeline block.
    start = MAIN_YAML.index("DocumentPipeline:")
    # End at the next top-level resource key.
    rest = MAIN_YAML[start:]
    # Find the DefinitionString body.
    assert "DefinitionString: |" in rest
    ds_start = rest.index("DefinitionString: |")
    # Read the indented YAML block-scalar body (simple: until next line
    # at 2-space or lower indent that isn't blank).
    lines = rest[ds_start:].splitlines()[1:]
    body_lines: list[str] = []
    for line in lines:
        if line.strip() == "":
            body_lines.append(line)
            continue
        if line.startswith("        "):  # 8+ spaces -> block body
            body_lines.append(line)
            continue
        break
    body = "\n".join(body_lines)
    # Required states must all appear.
    expected = [
        "Arrival", "DedupeCheck", "ParseChoice", "ParseSync", "ParseAsync",
        "Classify", "Extract", "Verify", "BumpNonHumanAttempts",
        "CheckAttemptLimit", "Recover", "IncrementAttemptOnRecover",
        "Persist", "ExportEvidence", "EnqueueReview", "ReviewFailed", "Done",
    ]
    for state in expected:
        assert f'"{state}"' in body, f"state missing from embedded ASL: {state}"
    # Must reference the stage alias (not a hard-coded ARN).
    assert "${AppFunctionStageArn}" in body
    assert ":function:praj-" not in body  # no hard-coded function ARN


def test_cfn_document_pipeline_definition_substitutions_maps_stage_alias():
    """FP-C3 -- DefinitionSubstitutions passes the alias ARN via !Ref."""
    assert "DefinitionSubstitutions:" in MAIN_YAML
    assert "AppFunctionStageArn: !Ref AppFunctionStageAlias" in MAIN_YAML


# ---------- 3. CFN wiring assertions -------------------------------------


def test_cfn_declares_sfn_execution_role_with_phase9_trust():
    """SfnExecutionRole must trust both states.amazonaws.com AND the
    IngestLambda role with sts:TagSession."""
    assert "SfnExecutionRole:" in MAIN_YAML
    assert 'RoleName: !Sub "praj-${Env}-sfn-execution"' in MAIN_YAML
    # Trust for IngestLambda with session-tag.
    assert "TrustIngestLambdaWithTenantTag" in MAIN_YAML
    assert "sts:TagSession" in MAIN_YAML
    # DocumentPipeline hangs off SfnExecutionRole.
    assert "RoleArn: !GetAtt SfnExecutionRole.Arn" in MAIN_YAML
    # Old Role name retired.
    assert "StepFunctionsRole:" not in MAIN_YAML


def test_cfn_ingest_lambda_has_execution_role_env_and_grant():
    """Env var + grant to assume the SfnExecutionRole."""
    assert "PRAJ_SFN_EXECUTION_ROLE_ARN: !GetAtt SfnExecutionRole.Arn" in MAIN_YAML
    assert 'RoleName: !Sub "praj-${Env}-ingest-lambda"' in MAIN_YAML
    assert "praj-${Env}-sfn-execution" in MAIN_YAML


def test_cfn_orphan_sweeper_resources_present():
    """Orphan-sweeper CFN scaffolding."""
    for expected in (
        "OrphanSweeperFunction:",
        "OrphanSweeperRole:",
        "OrphanSweeperSchedule:",
        "OrphanSweeperInvokePermission:",
        "ScheduleExpression: rate(1 hour)",
        'Command: ["praj.workflow.orphan_sweeper.handler"]',
    ):
        assert expected in MAIN_YAML, f"missing: {expected}"
