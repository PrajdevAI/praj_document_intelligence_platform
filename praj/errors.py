"""Typed exceptions.

Rule of thumb: raise a specific subclass at the boundary, let plain
``ValueError`` / ``TypeError`` propagate for internal bugs.
"""


class PrajError(Exception):
    """Base class for all Praj-raised errors."""


class ConfigError(PrajError):
    pass


class TenancyError(PrajError):
    """Raised when a request would cross tenant boundaries."""


class AuthError(PrajError):
    pass


class ValidationFailed(PrajError):
    """Raised when the verifier rejects an extraction (not a bug — a signal).

    H5 — carries a stable error code + field name. The code is a short
    machine-readable constant (``"field_mismatch"``, ``"evidence_missing"``,
    ``"locality_mismatch"``) so SFN Catch and the EnqueueReview stage can
    route by code without parsing message text. The message never contains
    document content — only the code and field.
    """

    def __init__(
        self, msg: str = "", *, code: str | None = None, field: str | None = None
    ) -> None:
        self.code = code
        self.field = field
        super().__init__(msg or f"{code}:{field}" if code and field else msg)


class EvidenceMismatch(ValidationFailed):
    """The cited block does not contain the extracted value (B1/B2)."""


class SpendCapExceeded(PrajError):
    """D2 — per-document spend cap tripped."""


class NotSupportedYet(PrajError):
    """Stub adapters raise this instead of silently returning fake data."""


class SplitInvariantError(PrajError):
    """C2 — a split-column constraint was violated."""


class PromotionGateError(PrajError):
    pass


class ParseFailed(PrajError):
    """H2 — the parser could not produce usable blocks (ASL catches this
    and routes to EnqueueReview with reason=parse_failed)."""


class BedrockThrottled(PrajError):
    """DeployH-23 — Bedrock Converse / InvokeModel returned ThrottlingException.

    The ASL Extract state has a Retry block for ``Praj.BedrockThrottled``
    (``intervalSeconds=5, maxAttempts=3, backoffRate=2.0``). The extractor
    raises this instead of letting the raw botocore error propagate so
    the SFN-side retry can fire after botocore's own 3-attempt standard
    retry chain is exhausted. The Lambda-to-SFN error-type mapping that
    would make ``Praj.BedrockThrottled`` actually match this class is a
    separate open item; raising a typed exception clarifies intent today
    and sets up the eventual wire-up.
    """


class NeedsHuman(PrajError):
    """C4 — recover ladder exhausted; the document needs human review."""


class SchemaVersionDrift(PrajError):
    """H3 — the payload's ``schema_version`` differs from the version the
    document was registered with. The ASL catches this to EnqueueReview
    with a flag; an operator reprocesses under a new ``document_id`` at
    the new schema. Orphaned checkpoints are S3-lifecycle-TTL'd at 90d."""


# DeployH-24 (2026-12-01): Lambda-to-SFN error-type contract.
#
# The ASL (infra/stepfunctions/document-pipeline.asl.json) matches
# Retry/Catch blocks against the `Praj.<Name>` prefix, but Python's
# default `errorType` in the Lambda response is `type(exc).__name__`
# (the unqualified class name, e.g. "ValidationFailed"). Without this
# alignment, every ASL `ErrorEquals: ["Praj.X"]` pattern silently missed
# -- errors fell through as `States.TaskFailed` and Retry blocks never
# fired. Validated empirically against the DeployH-20..22 chain.
#
# The fix is to set `__name__` on each exception class after
# definition. The Python Lambda runtime reads `type(exc).__name__`
# verbatim for the errorType field (see awslambdaric.lambda_runtime_
# exception.FaultException formatting). Setting `__name__ = "Praj.X"`
# makes the error marshal as `errorType: Praj.X` -- the ASL Retry on
# `Praj.BedrockThrottled`, `Praj.ValidationFailed`, etc. now match.
#
# Safe because (verified by grep against this repo):
#   - `isinstance(exc, ValidationFailed)` still works (class identity
#     is unchanged, only the display name changes).
#   - `pytest.raises(ValidationFailed)` still works for the same
#     reason.
#   - No code in this repo does an equality compare on these specific
#     class names (`exc.__class__.__name__ == "ValidationFailed"` --
#     zero hits).
#   - The `_is_throttle` helper at bedrock_extractor.py:64 checks AWS
#     SDK class names against a disjoint string set (ThrottlingException
#     etc.); our own BedrockThrottled is never matched by that helper
#     (not a boto3 class), so renaming it has no effect there.
#   - Pure cosmetic improvement for the log-formatting sites
#     (access/__init__.py, orphan_sweeper.py) -- they now log the
#     project-namespaced name which is a better signal.
#
# Two other `Praj.X` strings reach the ASL via explicit
# send_task_failure(error="Praj.X") calls (access/__init__.py:419,
# textract_completion_handler.py:197). Those already string-match the
# ASL; the rename aligns the Python-raised side with the same
# convention.
#
# ECC advisory (post-DeployH-24 review): also set __qualname__ so
# Sentry/ELK fingerprints match the ASL/CloudWatch error names. Sentry
# derives its issue title from type(exc).__qualname__ (not __name__);
# without this, CloudWatch would show "Praj.ValidationFailed" while
# Sentry would show "ValidationFailed" for the same incident.
_RENAMED = (
    ValidationFailed,
    EvidenceMismatch,
    ParseFailed,
    SpendCapExceeded,
    SchemaVersionDrift,
    NeedsHuman,
    BedrockThrottled,
)
for _cls in _RENAMED:
    _praj_name = f"Praj.{_cls.__name__}"
    _cls.__name__ = _praj_name
    _cls.__qualname__ = _praj_name
