"""Praj Document Intelligence Platform.

Package layout mirrors the five-layer architecture from the Project Book Ch.3:

- ``praj.access``   — top floor: FastAPI + auth.
- ``praj.workflow`` — Step-Functions-shaped orchestrator.
- ``praj.engines``  — parsers, OCR, extraction, verifier.
- ``praj.data``     — persistence + tenancy.
- ``praj.learning`` — correction log, promotion gate, split invariant.

Supporting horizontals:

- ``praj.evidence`` — K1 evidence-pack export + signer + ``praj-verify`` CLI.
- ``praj.obs``      — logging, tracing, cost (I1).
- ``praj.schema_registry`` — per-tenant catalogue of document kinds.
"""

__version__ = "0.1.0"
