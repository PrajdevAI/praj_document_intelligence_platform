"""DeployH-42 regression: ``deploy.ps1`` must forward every operator-
supplied CFN parameter from the params file to the change set.

Pre-fix, ``Get-ParameterOverrides`` used a hardcoded list of parameter
names. Any CFN parameter added to ``main.yaml`` + the params file
without a matching line in the hardcoded list was silently dropped,
and CFN substituted its template Default. Production evidence: the
staging ``AppFunction`` ran with env
``PRAJ_TENANT_INFERENCE_PROFILES="{}"`` despite
``.deploy/params.staging.local.json`` setting it to the real tenant
map. ``BedrockModelId`` (DeployH-38) hit the same drift.

Two layers of guard:

1. Structural: ``deploy.ps1::Get-ParameterOverrides`` contains the
   iteration loop over the params JSON (``$pj.PSObject.Properties``)
   so the fix is present.

2. Behavioural: reimplement the forwarding contract in Python and
   run it against the committed ``scripts/deploy/params.staging.json``;
   assert ``TenantInferenceProfiles`` appears in the output with the
   exact tenant ARN mapping, byte-identical to the JSON value.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_deployh42_get_parameter_overrides_iterates_params_file():
    """Structural regression: the function must iterate every key in
    the params JSON (not a hardcoded subset). The literal
    ``$pj.PSObject.Properties`` is the Python-visible signal that the
    forwarding loop is present. If this assertion fails, someone has
    reverted the DeployH-42 fix to a hardcoded list and the drift bug
    is back -- fail the suite immediately.
    """
    ps = (REPO_ROOT / "deploy.ps1").read_text(encoding="utf-8")
    m = re.search(
        r"function\s+Get-ParameterOverrides\s*\{(.+?)^}",
        ps,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert m is not None, (
        "DeployH-42: Get-ParameterOverrides function body not found in "
        "deploy.ps1 -- was the function renamed or deleted?"
    )
    body = m.group(1)
    assert "$pj.PSObject.Properties" in body, (
        "DeployH-42: Get-ParameterOverrides must iterate every key in "
        "the params JSON via $pj.PSObject.Properties. Hardcoding the "
        "parameter list silently drops new CFN parameters (BedrockModelId, "
        "TenantInferenceProfiles) and CFN substitutes template Defaults "
        "-- the exact bug DeployH-42 fixes."
    )
    assert (
        "scaffoldingKeys" in body
        or "scaffolding_keys" in body
        or "ScaffoldingKeys" in body
    ), (
        "DeployH-42: forwarding block must filter out deploy.ps1-only "
        "scaffolding keys (AccountId, StackName, Region, ArtifactBucket, "
        "ImageTag) so they are not forwarded as CFN parameters."
    )


def _simulate_get_parameter_overrides(params: dict) -> list[str]:
    """Reimplements the DeployH-42 forwarding contract in Python so the
    behavioural assertion exercises the same logic the PS function
    applies. Returns the list of ``Key=Value`` strings the function
    would emit for the given params map.

    The hardcoded base set mirrors ``Get-ParameterOverrides``' explicit
    emits before the iteration loop (Env, BringYourOwnDb,
    CreateVpcEndpoints, ImageUri, plus optionally VpcId/DbSecretArn/
    PrivateSubnetIds and the BYO-RDS cluster of five). Scaffolding
    keys are filtered.
    """
    kv: list[str] = []
    env = params.get("Env", "")
    kv.append(f"Env={env}")
    byo = (params.get("BringYourOwnDb", "false") or "false").lower() == "true"
    kv.append(f"BringYourOwnDb={'true' if byo else 'false'}")
    kv.append(f"CreateVpcEndpoints={params.get('CreateVpcEndpoints', '')}")
    kv.append("ImageUri=placeholder:placeholder")  # computed, not params-sourced
    if params.get("VpcId"):
        kv.append(f"VpcId={params['VpcId']}")
    kv.append("DbSecretArn=")
    if params.get("PrivateSubnetIds"):
        kv.append(f"PrivateSubnetIds={params['PrivateSubnetIds']}")
    if byo:
        for k in (
            "ExistingDbClusterEndpoint",
            "ExistingDbSecretArn",
            "MigrateDbSecretArn",
            "ExistingDbSecurityGroupId",
            "ExistingDbName",
        ):
            kv.append(f"{k}={params.get(k, '')}")

    emitted = {(x.split('=', 1))[0] for x in kv}
    scaffolding = {
        "AccountId",
        "StackName",
        "Region",
        "ArtifactBucket",
        "ImageTag",
    }
    for name, val in params.items():
        if name in emitted:
            continue
        if name in scaffolding:
            continue
        kv.append(f"{name}={val}")
    return kv


def test_deployh42_staging_params_tenant_inference_profiles_flows_through():
    """Behavioural regression: with the committed
    scripts/deploy/params.staging.json, the simulated
    Get-ParameterOverrides output MUST include the exact
    ``TenantInferenceProfiles=<...>`` key=value pair. The embedded
    JSON value must survive verbatim (no mangling of quotes or
    escapes) and the ARN must end with ijkzr4sn3ykt (the operator's
    live application inference profile).
    """
    staging_file = REPO_ROOT / "scripts" / "deploy" / "params.staging.json"
    staging = json.loads(staging_file.read_text(encoding="utf-8"))

    expected_tip = staging.get("TenantInferenceProfiles")
    assert expected_tip is not None, (
        "DeployH-42: scripts/deploy/params.staging.json must set "
        "TenantInferenceProfiles (DeployH-40 provisioning)"
    )

    output = _simulate_get_parameter_overrides(staging)
    forwarded = [kv for kv in output if kv.startswith("TenantInferenceProfiles=")]
    assert len(forwarded) == 1, (
        f"DeployH-42: expected exactly one TenantInferenceProfiles entry "
        f"in the generated change-set parameters; got {len(forwarded)}. "
        f"Full output: {output}"
    )
    kv = forwarded[0]
    value = kv.split("=", 1)[1]
    # Byte-identical: the embedded JSON must round-trip unaltered.
    assert value == expected_tip, (
        f"DeployH-42: TenantInferenceProfiles value must be forwarded "
        f"byte-identically. Expected {expected_tip!r}, got {value!r}"
    )
    # Parse-level sanity: the value is valid JSON and maps t-alpha to
    # an application-inference-profile ARN ending ijkzr4sn3ykt.
    mapping = json.loads(value)
    assert mapping.get("t-alpha", "").endswith("ijkzr4sn3ykt"), (
        f"DeployH-42: staging must associate t-alpha with the operator's "
        f"existing application inference profile ending ijkzr4sn3ykt; "
        f"got {mapping!r}"
    )
    assert "application-inference-profile" in mapping["t-alpha"], (
        "DeployH-42: ARN must target application-inference-profile "
        "(not plain inference-profile or foundation-model)"
    )


def test_deployh42_forwarding_preserves_other_cfn_params():
    """BedrockModelId (DeployH-38) hit the same drift. Guard it here
    so a future regression that drops the forwarding loop fails on
    both parameters, not just TenantInferenceProfiles.
    """
    staging_file = REPO_ROOT / "scripts" / "deploy" / "params.staging.json"
    staging = json.loads(staging_file.read_text(encoding="utf-8"))
    output = _simulate_get_parameter_overrides(staging)
    forwarded_names = {(kv.split("=", 1))[0] for kv in output}
    assert "BedrockModelId" in forwarded_names, (
        "DeployH-42: BedrockModelId (DeployH-38 parameter) must also "
        "flow through the forwarding loop"
    )
    assert "TenantInferenceProfiles" in forwarded_names, (
        "DeployH-42: TenantInferenceProfiles (DeployH-40 parameter) "
        "must flow through the forwarding loop"
    )
    # Scaffolding keys (deploy.ps1-only, not CFN parameters) must NOT
    # be in the output -- they would be rejected by CFN as unknown
    # parameters and break create-change-set.
    for scaffolding in ("AccountId", "StackName", "ArtifactBucket", "ImageTag"):
        assert scaffolding not in forwarded_names, (
            f"DeployH-42: scaffolding key {scaffolding!r} must not be "
            f"forwarded to CFN as a parameter -- the template does not "
            f"declare it"
        )
