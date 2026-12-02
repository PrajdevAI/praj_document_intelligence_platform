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
