"""12-factor env config loader. No hardcoded secrets — every sensitive
value is read from the process environment, never from a file in the repo.

See ``.env.example`` for the full list of variables and their meaning.
"""
from __future__ import annotations

import json
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache


def _get(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    if val is None or val == "":
        return default
    return val


def _get_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise RuntimeError(f"config: {name} must be an integer, got {raw!r}")


def _get_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return list(default)
    return [part.strip() for part in raw.split(",") if part.strip()]


def _get_json(name: str, default: dict) -> dict:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return dict(default)
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"config: {name} must be valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"config: {name} must be a JSON object")  # noqa: TRY004 — config-loader error category is RuntimeError project-wide
    return value


@dataclass(frozen=True)
class Settings:
    env: str
    log_level: str
    service_name: str

    db_url: str

    auth_provider: str
    jwt_issuer: str
    jwt_audience: str
    jwt_secret: str  # dev stub — rotated in prod via Secrets Manager
    jwt_default_ttl_minutes: int

    s3_bucket: str
    s3_raw_prefix: str
    s3_evidence_prefix: str
    s3_endpoint_url: str | None

    per_doc_spend_cap_cents: int
    max_extract_call_cost_cents: int

    bedrock_model_id: str
    bedrock_region: str
    instructor_max_retries: int

    pii_default_on_kinds: tuple[str, ...]

    kms_signer_key_arn: str | None
    kms_signer_algorithm: str

    # X14 — Textract async wiring. Set by CFN on the app Lambda env.
    textract_sns_topic_arn: str | None = None
    textract_role_arn: str | None = None
    ingest_bucket: str = "praj-dev-ingest"

    tenant_inference_profiles: Mapping[str, str] = field(default_factory=dict)

    # DeployH-24 (2026-12-01): Bedrock Guardrails content-filtering.
    # CFN already wires PRAJ_BEDROCK_GUARDRAIL_ID on AppFunction env
    # (pre-existing dead wire); this field + the extractor read close
    # the loop. When the id is set, BedrockExtractor passes
    # guardrailConfig to every Converse call. None (default) = no
    # guardrail = pre-DeployH-24 behavior. Placed at end of dataclass
    # to preserve the required/defaulted field-order invariant.
    bedrock_guardrail_id: str | None = None
    bedrock_guardrail_version: str = "DRAFT"

    @property
    def is_prod(self) -> bool:
        return self.env.lower() == "prod"


_SECRETS_ARN_PREFIX_CACHE: str | None = None


def _expected_secrets_arn_prefix(region: str) -> str | None:
    """Return the ``arn:aws:secretsmanager:<region>:<account>:secret:`` prefix
    this Lambda is authorised to read, or None if STS is unavailable. The
    prefix is cached per-process because sts:GetCallerIdentity is a cold-path
    network call."""
    global _SECRETS_ARN_PREFIX_CACHE
    if _SECRETS_ARN_PREFIX_CACHE is not None:
        return _SECRETS_ARN_PREFIX_CACHE
    try:
        import boto3  # local import
        account = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
    except Exception:  # noqa: BLE001 — boto3/sts unavailable (local dev, missing creds): skip prefix cache
        return None
    _SECRETS_ARN_PREFIX_CACHE = f"arn:aws:secretsmanager:{region}:{account}:secret:"
    return _SECRETS_ARN_PREFIX_CACHE


def _fetch_secret_json(arn: str, region: str) -> dict:
    """Validate the ARN and return the parsed SecretString JSON."""
    import boto3  # local import

    prefix = _expected_secrets_arn_prefix(region)
    if prefix is not None and not arn.startswith(prefix):
        raise RuntimeError(
            f"refusing to fetch secret outside caller account/region: {arn}"
        )
    payload = boto3.client("secretsmanager", region_name=region).get_secret_value(SecretId=arn)
    return json.loads(payload["SecretString"])


def _hydrate_from_secrets_manager() -> None:
    """When PRAJ_DB_SECRET_ARN is set (Lambda cold-start path), pull the
    JSON secret and populate PRAJ_DB_URL / PRAJ_JWT_SECRET from it, unless
    those env vars are already set. If PRAJ_JWT_SECRET_ARN is also set, the
    jwt_secret from that dedicated secret overrides the one from the DB
    secret — so write access to the DB secret alone cannot forge JWTs.
    If PRAJ_MIGRATE_TOKEN_ARN is set, PRAJ_MIGRATE_TOKEN is populated from
    the ``jwt_secret``-shaped field there (field name reused for brevity).
    Boto3 is only imported when needed."""
    db_arn = os.environ.get("PRAJ_DB_SECRET_ARN")
    if not db_arn:
        return
    try:
        import boto3  # noqa: F401  local import — not a dev-time dep path
    except ImportError:
        return
    region = os.environ.get("AWS_REGION") or os.environ.get("PRAJ_BEDROCK_REGION") or "us-east-1"
    data = _fetch_secret_json(db_arn, region)
    if not os.environ.get("PRAJ_DB_URL") and data.get("db_url"):
        os.environ["PRAJ_DB_URL"] = data["db_url"]
    # Infra-H -- some operator-managed secrets ship only the broken-out
    # JSON fields (username/password/host/port/dbname) and no pre-built
    # db_url. Assemble postgresql+psycopg://... from the parts so the
    # Lambda cold-start does not need a secret update to reach the DB.
    if not os.environ.get("PRAJ_DB_URL"):
        parts = {k: data.get(k) for k in ("username", "password", "host", "port", "dbname")}
        if all(parts.values()):
            from urllib.parse import quote
            os.environ["PRAJ_DB_URL"] = (
                "postgresql+psycopg://{u}:{p}@{h}:{port}/{db}".format(
                    u=quote(str(parts["username"]), safe=""),
                    p=quote(str(parts["password"]), safe=""),
                    h=parts["host"],
                    port=parts["port"],
                    db=parts["dbname"],
                )
            )
    if not os.environ.get("PRAJ_JWT_SECRET") and data.get("jwt_secret"):
        os.environ["PRAJ_JWT_SECRET"] = data["jwt_secret"]

    jwt_arn = os.environ.get("PRAJ_JWT_SECRET_ARN")
    if jwt_arn:
        jwt_data = _fetch_secret_json(jwt_arn, region)
        # Dedicated secret wins over whatever the DB secret contained.
        if jwt_data.get("jwt_secret"):
            os.environ["PRAJ_JWT_SECRET"] = jwt_data["jwt_secret"]

    mig_arn = os.environ.get("PRAJ_MIGRATE_TOKEN_ARN")
    if mig_arn and not os.environ.get("PRAJ_MIGRATE_TOKEN"):
        mig_data = _fetch_secret_json(mig_arn, region)
        token = mig_data.get("migrate_token") or mig_data.get("token")
        if token:
            os.environ["PRAJ_MIGRATE_TOKEN"] = token


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Read settings from environment. Cached — call ``get_settings.cache_clear()``
    in tests to re-read after env mutation."""
    _hydrate_from_secrets_manager()
    env = _get("PRAJ_ENV", "dev") or "dev"

    # Dev-only JWT secret fallback: generate per-process if not provided.
    # Prod must set PRAJ_JWT_SECRET (via Secrets Manager in the runbook).
    jwt_secret = os.environ.get("PRAJ_JWT_SECRET")
    if not jwt_secret:
        if env.lower() == "prod":
            raise RuntimeError("PRAJ_JWT_SECRET must be set in prod")
        jwt_secret = secrets.token_urlsafe(48)

    auth_provider = _get("PRAJ_AUTH_PROVIDER", "local-jwt") or "local-jwt"
    if env.lower() == "prod" and auth_provider == "local-jwt":
        raise RuntimeError(
            "local-jwt not allowed in prod; configure cognito adapter"
        )

    return Settings(
        env=env,
        log_level=_get("PRAJ_LOG_LEVEL", "INFO") or "INFO",
        service_name=_get("PRAJ_SERVICE_NAME", "praj-document-intelligence")
        or "praj-document-intelligence",
        db_url=_get("PRAJ_DB_URL", "sqlite:///./praj_dev.sqlite")
        or "sqlite:///./praj_dev.sqlite",
        auth_provider=auth_provider,
        jwt_issuer=_get("PRAJ_JWT_ISSUER", "praj-dev") or "praj-dev",
        jwt_audience=_get("PRAJ_JWT_AUDIENCE", "praj-api") or "praj-api",
        jwt_secret=jwt_secret,
        jwt_default_ttl_minutes=_get_int("PRAJ_JWT_DEFAULT_TTL_MINUTES", 15),
        s3_bucket=_get("PRAJ_S3_BUCKET", "praj-dev-ingest") or "praj-dev-ingest",
        s3_raw_prefix=_get("PRAJ_S3_RAW_PREFIX", "raw/") or "raw/",
        s3_evidence_prefix=_get("PRAJ_S3_EVIDENCE_PREFIX", "evidence/") or "evidence/",
        s3_endpoint_url=os.environ.get("PRAJ_S3_ENDPOINT_URL") or None,
        per_doc_spend_cap_cents=_get_int("PRAJ_PER_DOC_SPEND_CAP_CENTS", 50),
        max_extract_call_cost_cents=_get_int("PRAJ_MAX_EXTRACT_CALL_COST_CENTS", 20),
        # DeployH-38 (2026-12-03): default advanced from
        # anthropic.claude-3-haiku-20240307-v1:0 (EOL -- Bedrock returns
        # ResourceNotFoundException "This model version has reached the
        # end of its life") to the Haiku 4.5 cross-region inference
        # profile. CFN wires this via PRAJ_BEDROCK_MODEL_ID from the
        # BedrockModelId parameter (main.yaml AppFunction env). Keep the
        # two literals byte-identical so the fallback-on-empty path
        # matches the primary default.
        bedrock_model_id=_get(
            "PRAJ_BEDROCK_MODEL_ID",
            "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        )
        or "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrock_region=_get("PRAJ_BEDROCK_REGION", "us-east-1") or "us-east-1",
        instructor_max_retries=_get_int("PRAJ_INSTRUCTOR_MAX_RETRIES", 1),
        pii_default_on_kinds=tuple(
            _get_list("PRAJ_PII_DEFAULT_ON_KINDS", ["invoice", "bank_statement", "payslip"])
        ),
        kms_signer_key_arn=os.environ.get("PRAJ_KMS_SIGNER_KEY_ARN") or None,
        kms_signer_algorithm=_get("PRAJ_KMS_SIGNER_ALGORITHM", "RSASSA_PSS_SHA_256")
        or "RSASSA_PSS_SHA_256",
        textract_sns_topic_arn=os.environ.get("PRAJ_TEXTRACT_TOPIC_ARN") or None,
        textract_role_arn=os.environ.get("PRAJ_TEXTRACT_ROLE_ARN") or None,
        ingest_bucket=_get("PRAJ_INGEST_BUCKET", _get("PRAJ_S3_BUCKET", "praj-dev-ingest"))
        or "praj-dev-ingest",
        tenant_inference_profiles=_get_json("PRAJ_TENANT_INFERENCE_PROFILES", {}),
        # DeployH-24: Bedrock Guardrails. Guardrail ID is only applied
        # when set; version defaults to "DRAFT" per the AWS SDK default.
        bedrock_guardrail_id=os.environ.get("PRAJ_BEDROCK_GUARDRAIL_ID") or None,
        bedrock_guardrail_version=_get("PRAJ_BEDROCK_GUARDRAIL_VERSION", "DRAFT") or "DRAFT",
    )
