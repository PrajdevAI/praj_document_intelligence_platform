"""Bedrock-backed pointer extractor.

Implements the ``Extractor`` Protocol via Amazon Bedrock's ``converse`` API
with Instructor-style JSON schema output. Per-tenant inference profile
routing (H3) is applied when the settings' ``tenant_inference_profiles``
map names the tenant.

Design notes
============
- The adapter is intentionally thin: it builds the request, calls
  ``bedrock-runtime.converse``, parses the JSON, hands the parsed pointers
  to the existing B3 ``copy_value`` deterministic copier, and surfaces the
  Pydantic-validation failure path to the recovery ladder.
- Local tests never touch AWS. They use ``botocore.stub.Stubber`` (or moto
  where it supports Bedrock) via the injected ``client`` argument.
- The optional ``PRAJ_BEDROCK_ENDPOINT_URL`` env var lets a developer
  point this at a localstack / moto bedrock-runtime endpoint without any
  code change.
- Retries on schema-validation failure use ``settings.instructor_max_retries``
  (G1). On the last failure the extractor raises ``ValidationFailed`` and
  the recovery ladder catches it.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import boto3
from botocore.config import Config as BotoConfig
from pydantic import BaseModel, Field, ValidationError, field_validator

from ..config import Settings, get_settings
from ..errors import BedrockThrottled, ValidationFailed
from ..schemas import KindSchema
from .extraction import JOIN_RULES, ExtractionResult, Pointer, copy_value
from .parsing import Block
from .schema_mapping import finalize, render_prompt


def _is_throttle(exc: Exception) -> bool:
    """DeployH-23 — detect Bedrock throttling across botocore error shapes.

    AWS surfaces throttling as:
      - botocore ClientError with ``response.Error.Code`` in
        {ThrottlingException, TooManyRequestsException,
         ServiceUnavailableException, ProvisionedThroughputExceededException}.
      - A typed exception class with one of the above names.
    Match the stable ``response.Error.Code`` field first (opaque across
    SDK versions) and fall back to the class name.
    """
    err = getattr(exc, "response", None)
    _codes = {
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailableException",
        "ProvisionedThroughputExceededException",
    }
    if isinstance(err, dict):
        code = (err.get("Error") or {}).get("Code", "")
        if code in _codes:
            return True
    return type(exc).__name__ in _codes | {"ThrottledException"}

_LOG = logging.getLogger(__name__)


# ---------- Request-side JSON schema (Instructor-style) -----------------


class _PointerJson(BaseModel):
    """Schema the model must fill. Keeps the surface tiny on purpose."""

    block_ids: list[str] = Field(min_length=1)
    join: str | None = None

    @field_validator("join")
    @classmethod
    def _validate_join(cls, v: str | None) -> str | None:
        if v is not None and v not in JOIN_RULES:
            raise ValueError(f"unknown join rule: {v}")
        return v


class _ExtractionJson(BaseModel):
    """Top-level model: ``{field_name: {block_ids, join}}``.

    DeployH-44: ``additional`` carries document-specific fields outside the
    schema; optional so pre-DeployH-44 response shapes still validate.
    """

    pointers: dict[str, _PointerJson]
    additional: dict[str, _PointerJson] = Field(default_factory=dict)

    @field_validator("pointers", "additional")
    @classmethod
    def _validate_pointers(cls, v: dict[str, _PointerJson]) -> dict[str, _PointerJson]:
        for name, p in v.items():
            if len(p.block_ids) == 1 and p.join is not None:
                raise ValueError(f"{name}: single-block pointer must have join=None")
        return v


# ---------- Adapter ------------------------------------------------------


def _build_bedrock_client(settings: Settings) -> Any:
    """Honour ``PRAJ_BEDROCK_ENDPOINT_URL`` so moto/localstack can be targeted."""
    endpoint = os.environ.get("PRAJ_BEDROCK_ENDPOINT_URL") or None
    session = boto3.Session(region_name=settings.bedrock_region)
    return session.client(
        "bedrock-runtime",
        endpoint_url=endpoint,
        config=BotoConfig(
            retries={"max_attempts": 3, "mode": "standard"},
            read_timeout=30,
            connect_timeout=5,
        ),
    )


def _pointer_prompt(blocks: Sequence[Block], kind: str, field_names: Sequence[str]) -> str:
    """Compose the user message. Deterministic order: block id, page, text.

    We never send bbox or other layout hints — the adapter's job is pointer
    extraction, not visual reasoning. Vision_fallback is a separate branch.
    """
    body_lines = [f"Document kind: {kind}", "Fields to extract: " + ", ".join(field_names), ""]
    body_lines.append("Available blocks (id | page | text):")
    for b in blocks:
        bid = b.get("id", "")
        page = b.get("page", 1)
        text = (b.get("text") or "").replace("\n", " ")
        body_lines.append(f"  {bid} | p{page} | {text}")
    body_lines.append("")
    body_lines.append(
        'Return JSON matching {"pointers": {"<field_name>": '
        '{"block_ids": ["<id>", ...], "join": "concat_none" | "concat_whitespace" | '
        '"sum" | "pick_first" | null}}}. '
        "Single-block pointers must use join=null. Use only block ids listed above. "
        "Do not invent values; name the blocks that contain each field."
    )
    return "\n".join(body_lines)


def _parse_converse_response(resp: Mapping[str, Any]) -> str:
    """Extract the text block from a Bedrock converse response."""
    output = resp.get("output") or {}
    message = output.get("message") or {}
    content_list = message.get("content") or []
    for item in content_list:
        if isinstance(item, dict) and "text" in item:
            return item["text"]
    raise ValidationFailed("bedrock converse response had no text content")


def _pick_json(text: str) -> dict[str, Any]:
    """Tolerate the common case where the model wraps JSON in prose / fences."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Strip ```json fences if present.
    stripped = text.strip()
    for fence in ("```json", "```JSON", "```"):
        if stripped.startswith(fence):
            stripped = stripped[len(fence):].lstrip()
            break
    if stripped.endswith("```"):
        stripped = stripped[:-3].rstrip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValidationFailed(f"bedrock response was not JSON: {exc}") from exc


@dataclass
class BedrockExtractor:
    """Production extractor. Pass a pre-built ``client`` in tests."""

    client: Any = None  # boto3 bedrock-runtime client; None means build from settings
    tenant_id: str = ""
    settings: Settings | None = None
    # Instrumentation surfaces so CostLedger can attribute tokens.
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cents: int = 0
    # Fields hint — when empty the adapter falls back to a generic prompt.
    # Legacy path only: superseded by ``schema`` when that is set.
    field_names: tuple[str, ...] = field(default_factory=tuple)
    # DeployH-44 — the resolved, versioned schema (same object the verifier
    # and recovery ladder receive). When set, the prompt is built from it
    # and the result is canonicalized + normalized against it.
    schema: KindSchema | None = None

    def __post_init__(self) -> None:
        self.settings = self.settings or get_settings()
        if self.client is None:
            self.client = _build_bedrock_client(self.settings)

    # --- Extractor Protocol --------------------------------------------

    def extract(self, blocks: Sequence[Block], *, kind: str) -> ExtractionResult:
        settings = self.settings
        assert settings is not None  # for the type checker
        model_id = self._resolve_model_id(settings)
        schema = self.schema if (self.schema is not None and self.schema.kind == kind) else None
        if schema is not None:
            prompt = render_prompt(blocks, schema)
        else:
            prompt = _pointer_prompt(blocks, kind, self.field_names or ("ALL",))
        known_ids = {b.get("id") for b in blocks}

        last_error: Exception | None = None
        parsed: _ExtractionJson | None = None
        tokens_in = 0
        tokens_out = 0

        attempts = max(1, int(settings.instructor_max_retries) + 1)
        # DeployH-24 (2026-12-01): Bedrock Guardrails content-filtering.
        # When a guardrail ID is configured, every converse call passes
        # guardrailConfig; Bedrock applies the guardrail server-side
        # before the model sees the prompt and before the user sees the
        # response. No-op when the id is None (pre-DeployH-24 behavior).
        converse_kwargs: dict[str, Any] = {
            "modelId": model_id,
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            # DeployH-44: line-item pointers need more output room than the
            # four-field legacy prompt; 2048 truncated multi-row invoices.
            "inferenceConfig": {
                "temperature": 0.0,
                "maxTokens": 4096 if schema is not None else 2048,
            },
        }
        if settings.bedrock_guardrail_id:
            converse_kwargs["guardrailConfig"] = {
                "guardrailIdentifier": settings.bedrock_guardrail_id,
                "guardrailVersion": settings.bedrock_guardrail_version,
                # ECC advisory (post-DeployH-24 review): trace="enabled"
                # so blocked calls carry the policy / content details in
                # the guardrailResult. Without this, Bedrock blocks are
                # opaque in CloudTrail -- auditors see "blocked" but
                # not which policy fired or what content tripped it.
                # Negligible cost on unblocked calls.
                "trace": "enabled",
            }
        for attempt in range(attempts):
            try:
                resp = self.client.converse(**converse_kwargs)
            except Exception as exc:  # noqa: BLE001 — boto3/botocore raise diverse concrete types; retry on all
                last_error = exc
                _LOG.warning(
                    "bedrock converse failed",
                    extra={
                        "attempt": attempt + 1,
                        "error": exc.__class__.__name__,
                        "error_detail_len": len(str(exc)),
                    },
                )
                continue

            usage = resp.get("usage") or {}
            tokens_in += int(usage.get("inputTokens", 0) or 0)
            tokens_out += int(usage.get("outputTokens", 0) or 0)

            try:
                text = _parse_converse_response(resp)
                raw = _pick_json(text)
                parsed = _ExtractionJson.model_validate(raw)
                # DeployH-44: a pointer to a block id that is not on the
                # document is a hallucination -- retry rather than let it
                # reach the copier.
                unknown = sorted(
                    {
                        bid
                        for group in (parsed.pointers, parsed.additional)
                        for pj in group.values()
                        for bid in pj.block_ids
                        if bid not in known_ids
                    }
                )
                if unknown:
                    parsed = None
                    raise ValidationFailed(f"pointer cites {len(unknown)} unknown block id(s)")
                break
            except (ValidationFailed, ValidationError) as exc:
                last_error = exc
                _LOG.info(
                    "bedrock extractor validation retry",
                    extra={
                        "attempt": attempt + 1,
                        "error": exc.__class__.__name__,
                        "error_detail_len": len(str(exc)),
                    },
                )
                # Next iteration retries. Instructor-equivalent bounded retry.
                continue

        self.input_tokens = tokens_in
        self.output_tokens = tokens_out

        if parsed is None:
            # DeployH-23: classify the exhaustion cause so the ASL Retry
            # block can fire correctly. ThrottlingException exhausted =>
            # BedrockThrottled (ASL retries 3x with 5s backoff); every
            # other exhaustion stays ValidationFailed (recovery ladder
            # then picks it up).
            if last_error is not None and _is_throttle(last_error):
                raise BedrockThrottled(
                    f"bedrock throttled across {attempts} attempts: "
                    f"{type(last_error).__name__}"
                ) from last_error
            raise ValidationFailed(
                f"bedrock extractor exhausted {attempts} attempts: {last_error!r}"
            )

        # Translate to the domain Pointer type and let the copier produce values.
        pointers: dict[str, Pointer] = {}
        for fname, pj in parsed.pointers.items():
            pointers[fname] = Pointer(block_ids=tuple(pj.block_ids), join=pj.join)
        for fname, pj in parsed.additional.items():
            key = fname if fname not in pointers else f"{fname}_additional"
            pointers[key] = Pointer(block_ids=tuple(pj.block_ids), join=pj.join)

        blocks_by_id = {b["id"]: b for b in blocks}
        values: dict[str, str | float] = {}
        for fname, ptr in pointers.items():
            values[fname] = copy_value(ptr, blocks_by_id)

        result = ExtractionResult(
            pointers=pointers,
            values=values,
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cost_cents=self.cost_cents,
        )
        if schema is not None:
            result = finalize(result, schema, blocks)
        return result

    # --- H3: per-tenant Bedrock inference-profile allowlist -------------

    def _resolve_model_id(self, settings: Settings) -> str:
        """Prefer a tenant-specific inference profile if the allowlist names one.

        ``tenant_inference_profiles`` is a ``{tenant_id: profile_or_model_id}``
        map. When the entry is a comma-separated list we pick the first; the
        IAM guard-rail policy (see ``infra/iam/app-stage-execution.json``) is
        the hard enforcement — this adapter is the defence-in-depth.

        DeployH-41 (2026-12-03): fail-closed semantics. If the operator has
        provisioned per-tenant routing (``tenant_inference_profiles`` is
        non-empty) then every tenant that reaches this path MUST have an
        entry, or the extractor raises ``ConfigError``. Pre-fix the method
        fell back to ``settings.bedrock_model_id`` on miss, which under
        DeployH-39/40's tenant-tagged IAM meant the call bypassed the
        app-profile gate and hit ``AccessDeniedException`` on the system
        cross-region inference profile. The fail-closed path surfaces the
        misconfiguration at the stage boundary with a clear error, not
        later as an opaque IAM denial. An empty map (dev / unit-test
        default) still falls back to the global model id so test suites
        that never touch H3 keep working.
        """
        profiles = settings.tenant_inference_profiles or {}
        tid = self.tenant_id
        # Empty map => the H3 mechanism is not provisioned in this env.
        # Fall back to the global default (dev / unit-test path).
        if not profiles:
            return settings.bedrock_model_id
        # Map populated but call has no tenant context: fail closed.
        if not tid:
            from ..errors import ConfigError
            raise ConfigError(
                "bedrock extractor: tenant_inference_profiles is "
                "provisioned but BedrockExtractor.tenant_id is empty; "
                "the stage dispatcher must pass tenant_id through "
                "build_deps (see DeployH-41)."
            )
        # Map populated and tenant missing: fail closed. Do NOT fall back
        # to the global model id -- that would silently bypass the
        # tenant-tagged IAM gate and surface as AccessDeniedException.
        allowed = profiles.get(tid)
        if not allowed:
            from ..errors import ConfigError
            raise ConfigError(
                f"bedrock extractor: tenant {tid!r} has no entry in "
                f"tenant_inference_profiles (keys: "
                f"{sorted(profiles)}); provision an application "
                f"inference profile ARN for this tenant in the "
                f"TenantInferenceProfiles CFN parameter."
            )
        # Accept either a string or a comma-separated allowlist.
        if isinstance(allowed, str):
            first = allowed.split(",")[0].strip()
            if first:
                return first
            from ..errors import ConfigError
            raise ConfigError(
                f"bedrock extractor: tenant_inference_profiles entry "
                f"for {tid!r} is empty after parsing"
            )
        from ..errors import ConfigError
        raise ConfigError(
            f"bedrock extractor: tenant_inference_profiles entry for "
            f"{tid!r} must be a string ARN; got {type(allowed).__name__}"
        )
