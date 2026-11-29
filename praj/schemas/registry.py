"""In-process schema registry.

The book (Ch.5, Phase 3) moves schemas into Aurora. For dev + Phase 0 we
hold them in memory with a small API that the extraction + verifier layers
already use; the Phase 3 implementation swaps the backing store without
changing callers.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class FieldSpec:
    """Minimum per-field metadata the pipeline needs."""

    name: str
    tier: str  # strict | relaxed
    kind: str  # money | date | identifier | enum | free_text | number
    # B2 locality — neighbour-label candidates (lowercase match).
    neighbour_labels: tuple[str, ...] = ()
    # Allowed join rules for B3 (empty means any rule is acceptable).
    allowed_joins: tuple[str, ...] = ()
    required: bool = True
    tolerance: float = 0.0  # relaxed-tier numeric tolerance, absolute


@dataclass(frozen=True)
class KindSchema:
    """One document kind within a tenant's registry."""

    kind: str
    version: int
    pii_structural: bool
    fields: Mapping[str, FieldSpec]


class SchemaRegistry:
    """Threadsafe (read-mostly) per-tenant schema store."""

    def __init__(self) -> None:
        # (tenant_id, kind) -> KindSchema
        self._store: dict[tuple[str, str], KindSchema] = {}

    def register(self, tenant_id: str, schema: KindSchema) -> None:
        self._store[(tenant_id, schema.kind)] = schema

    def get(self, tenant_id: str, kind: str) -> KindSchema:
        key = (tenant_id, kind)
        if key not in self._store:
            raise KeyError(f"no schema registered for tenant={tenant_id!r} kind={kind!r}")
        return self._store[key]

    def has(self, tenant_id: str, kind: str) -> bool:
        return (tenant_id, kind) in self._store

    def kinds(self, tenant_id: str) -> tuple[str, ...]:
        return tuple(k for (tid, k) in self._store if tid == tenant_id)


_REGISTRY: SchemaRegistry | None = None


def get_registry() -> SchemaRegistry:
    """Process-wide singleton. Tests build their own via ``SchemaRegistry()``."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = SchemaRegistry()
        _install_defaults(_REGISTRY)
    return _REGISTRY


def _install_defaults(reg: SchemaRegistry) -> None:
    """Seed the registry with an ``invoice`` schema so the e2e test has one.

    The book's canonical example. Kept minimal on purpose.
    """
    invoice = KindSchema(
        kind="invoice",
        version=1,
        pii_structural=True,
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number",
                tier="strict",
                kind="identifier",
                neighbour_labels=("invoice no.", "invoice #", "inv #", "bill #"),
                allowed_joins=("concat_none",),
            ),
            "invoice_date": FieldSpec(
                name="invoice_date",
                tier="strict",
                kind="date",
                neighbour_labels=("invoice date", "date", "dated"),
                allowed_joins=("concat_none",),
            ),
            "vendor_name": FieldSpec(
                name="vendor_name",
                tier="strict",
                kind="free_text",
                neighbour_labels=("vendor", "supplier", "from"),
                allowed_joins=("concat_whitespace",),
            ),
            "total_amount": FieldSpec(
                name="total_amount",
                tier="strict",
                kind="money",
                neighbour_labels=("total", "amount due", "grand total"),
                allowed_joins=("concat_none", "sum"),
            ),
        },
    )
    reg.register("__default__", invoice)
