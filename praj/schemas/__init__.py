"""Per-tenant schema registry (E1: schema_version is part of the dedupe key).

Each tenant has a catalogue of document kinds; each kind has a versioned
Pydantic model. The registry is the authority on what ``strict`` vs
``relaxed`` tier means per field, which fields are ``pii_structural`` (H1),
and what the neighbour-label list is for the B2 locality check.
"""
from .registry import (
    FieldSpec,
    KindSchema,
    SchemaRegistry,
    get_registry,
)

__all__ = ["FieldSpec", "KindSchema", "SchemaRegistry", "get_registry"]
