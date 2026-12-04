"""In-process schema registry.

The book (Ch.5, Phase 3) moves schemas into Aurora. For dev + Phase 0 we
hold them in memory with a small API that the extraction + verifier layers
already use; the Phase 3 implementation swaps the backing store without
changing callers.

DeployH-44 (2026-12-04): the registry is the single source of truth for
the extractor prompt, the canonical-name mapping, the verifier and the
recovery ladder. Every consumer resolves the schema through
``SchemaRegistry.resolve`` so all four see the same versioned field set.

Field metadata added in DeployH-44 (all defaulted, so pre-existing
``FieldSpec``/``KindSchema`` constructions are unchanged):

- ``description`` -- what the field means. Sent to the model so it maps
  document labels to canonical fields by meaning, not by position.
- ``aliases`` -- alternative names a model or upstream system may use for
  the field (``company_name`` -> ``vendor_name``). Data, not code: tenants
  extend them via ``register_extension``.
- ``KindSchema.line_item_columns`` -- column specs for structured line
  items, addressed as ``line_items[<i>].<column>``.
- ``KindSchema.consistency_rules`` -- advisory arithmetic cross-checks
  (sum of line amounts vs subtotal, subtotal + tax vs total).
- ``KindSchema.allow_additional`` -- whether document-specific fields
  outside the schema are preserved (with evidence) as ``additional``.

Tenant isolation: an extension registered for tenant A is only ever
merged into schemas resolved for tenant A.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

LINE_ITEMS = "line_items"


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
    # DeployH-44 — semantic mapping metadata.
    description: str = ""
    aliases: tuple[str, ...] = ()
    # DeployH-44 (Option 2) — party/entity fields. ``header_entity`` lets an
    # UNLABELLED value satisfy B2 when the verifier's header-entity evidence
    # holds (header section, not a counterparty section, organisation-like,
    # unique). ``counterparty_labels`` name the OTHER parties' sections
    # (bill to, ship to, ...); a value cited from one of them always fails.
    header_entity: bool = False
    counterparty_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConsistencyRule:
    """Advisory arithmetic check: ``target`` ≈ sum(operands).

    ``operands`` name schema fields, or ``line_items.<column>`` for the sum
    of a line-item column. The rule is evaluated only when the target and
    every operand are present -- an absent operand is never treated as 0,
    because that would be fabricating a value.
    """

    target: str
    operands: tuple[str, ...]
    tolerance: float = 0.01


@dataclass(frozen=True)
class KindSchema:
    """One document kind within a tenant's registry."""

    kind: str
    version: int
    pii_structural: bool
    fields: Mapping[str, FieldSpec]
    # DeployH-44 additions (defaulted => backward compatible).
    description: str = ""
    line_item_columns: Mapping[str, FieldSpec] = field(default_factory=dict)
    consistency_rules: tuple[ConsistencyRule, ...] = ()
    allow_additional: bool = True
    # Extension provenance: "" for a base schema, else "<tenant>.v<n>".
    extension_id: str = ""

    @property
    def schema_id(self) -> str:
        """Stable identifier recorded with every extraction."""
        base = f"{self.kind}:v{self.version}"
        return f"{base}+{self.extension_id}" if self.extension_id else base


@dataclass(frozen=True)
class SchemaExtension:
    """Tenant-specific additions layered over a base schema.

    ``fields`` add new fields or replace a base field of the same name
    (e.g. make ``po_number`` required for one tenant). ``aliases`` adds
    tenant vocabulary to existing fields without redefining them.
    """

    kind: str
    version: int
    fields: Mapping[str, FieldSpec] = field(default_factory=dict)
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    line_item_columns: Mapping[str, FieldSpec] = field(default_factory=dict)


class SchemaRegistry:
    """Threadsafe (read-mostly) per-tenant schema store."""

    def __init__(self) -> None:
        # (tenant_id, kind) -> KindSchema
        self._store: dict[tuple[str, str], KindSchema] = {}
        # (tenant_id, kind) -> SchemaExtension
        self._extensions: dict[tuple[str, str], SchemaExtension] = {}

    def register(self, tenant_id: str, schema: KindSchema) -> None:
        self._store[(tenant_id, schema.kind)] = schema

    def register_extension(self, tenant_id: str, ext: SchemaExtension) -> None:
        if not tenant_id or tenant_id == "__default__":
            raise ValueError("schema extensions are tenant-scoped; tenant_id required")
        self._extensions[(tenant_id, ext.kind)] = ext

    def get(self, tenant_id: str, kind: str) -> KindSchema:
        key = (tenant_id, kind)
        if key not in self._store:
            raise KeyError(f"no schema registered for tenant={tenant_id!r} kind={kind!r}")
        return self._store[key]

    def has(self, tenant_id: str, kind: str) -> bool:
        return (tenant_id, kind) in self._store

    def kinds(self, tenant_id: str) -> tuple[str, ...]:
        return tuple(k for (tid, k) in self._store if tid == tenant_id)

    def resolve(self, tenant_id: str, kind: str) -> KindSchema:
        """The one lookup every pipeline consumer uses.

        Order: the tenant's own full schema, else ``__default__``; then the
        tenant's extension (if any) is merged on top. Raises ``KeyError``
        when neither a tenant nor a default schema exists for ``kind``.
        """
        if self.has(tenant_id, kind):
            base = self.get(tenant_id, kind)
        else:
            base = self.get("__default__", kind)
        ext = self._extensions.get((tenant_id, kind))
        if ext is None:
            return base
        return _merge(base, ext, tenant_id)


def _merge(base: KindSchema, ext: SchemaExtension, tenant_id: str) -> KindSchema:
    fields: dict[str, FieldSpec] = dict(base.fields)
    for name, extra in ext.aliases.items():
        if name in fields:
            spec = fields[name]
            merged = tuple(dict.fromkeys((*spec.aliases, *extra)))
            fields[name] = replace(spec, aliases=merged)
    fields.update(ext.fields)
    columns = dict(base.line_item_columns)
    columns.update(ext.line_item_columns)
    return replace(
        base,
        fields=fields,
        line_item_columns=columns,
        extension_id=f"{tenant_id}.v{ext.version}",
    )


_REGISTRY: SchemaRegistry | None = None


def get_registry() -> SchemaRegistry:
    """Process-wide singleton. Tests build their own via ``SchemaRegistry()``."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = SchemaRegistry()
        _install_defaults(_REGISTRY)
    return _REGISTRY


# ---------- Default schemas ------------------------------------------------
#
# The invoice schema keeps version 1 and its four original strict, required
# fields byte-for-byte compatible (same names, tiers, labels, joins), so
# documents already stored under invoice:v1 and the dedupe key
# (tenant_id, file_hash, schema_version) are unaffected. DeployH-44 only
# ADDS optional fields, descriptions and aliases.

_MONEY_JOINS = ("concat_none", "sum")

# Section labels that introduce a party OTHER than the invoice issuer.
_COUNTERPARTY_LABELS = (
    "bill to", "billed to", "invoice to", "ship to", "shipped to", "sold to",
    "deliver to", "delivery to", "customer", "buyer", "client", "consignee",
    "attention", "attn",
)


def _money(name: str, desc: str, labels: tuple[str, ...], aliases: tuple[str, ...] = (),
           *, required: bool = False, tier: str = "relaxed") -> FieldSpec:
    return FieldSpec(
        name=name, tier=tier, kind="money", neighbour_labels=labels,
        allowed_joins=_MONEY_JOINS, required=required, tolerance=0.01,
        description=desc, aliases=aliases,
    )


def _optional(name: str, kind: str, desc: str, labels: tuple[str, ...] = (),
              aliases: tuple[str, ...] = ()) -> FieldSpec:
    return FieldSpec(
        name=name, tier="relaxed", kind=kind, neighbour_labels=labels,
        required=False, description=desc, aliases=aliases,
    )


_LINE_ITEM_COLUMNS: dict[str, FieldSpec] = {
    "description": _optional(
        "description", "free_text", "Item / service description of the line.",
        aliases=("item", "item_description", "product", "service", "particulars"),
    ),
    "quantity": _optional(
        "quantity", "number", "Quantity of units on the line.",
        aliases=("qty", "units", "count"),
    ),
    "unit_price": _money(
        "unit_price", "Price per single unit on the line.", (),
        aliases=("rate", "price", "unit_cost", "price_each"),
    ),
    "amount": _money(
        "amount", "Line total (quantity x unit price) for this line.", (),
        aliases=("line_total", "total", "extended_price", "line_amount", "net_amount"),
    ),
}


def _install_defaults(reg: SchemaRegistry) -> None:
    """Seed the registry with the default document kinds."""
    invoice = KindSchema(
        kind="invoice",
        version=1,
        pii_structural=True,
        description="A bill issued by a seller (vendor) to a buyer requesting payment.",
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number",
                tier="strict",
                kind="identifier",
                neighbour_labels=("invoice no.", "invoice #", "inv #", "bill #",
                                  "invoice no", "invoice number", "bill no", "inv no"),
                allowed_joins=("concat_none",),
                description="The seller's unique identifier for this invoice.",
                aliases=("invoice_no", "invoice_id", "inv_no", "bill_number", "document_number"),
            ),
            "invoice_date": FieldSpec(
                name="invoice_date",
                tier="strict",
                kind="date",
                neighbour_labels=("invoice date", "date", "dated"),
                allowed_joins=("concat_none",),
                description="The date the invoice was issued (not the due date).",
                aliases=("date", "issue_date", "date_of_issue", "billing_date"),
            ),
            "vendor_name": FieldSpec(
                name="vendor_name",
                tier="strict",
                kind="free_text",
                neighbour_labels=("vendor", "supplier", "from"),
                allowed_joins=("concat_whitespace",),
                description=(
                    "Legal or trading name of the party ISSUING the invoice and "
                    "receiving payment (seller/supplier) -- usually the letterhead. "
                    "Never the bill-to / customer party."
                ),
                aliases=("company_name", "supplier_name", "seller_name", "vendor",
                         "supplier", "seller", "issuer_name", "from_name", "biller_name"),
                header_entity=True,
                counterparty_labels=_COUNTERPARTY_LABELS,
            ),
            "total_amount": FieldSpec(
                name="total_amount",
                tier="strict",
                kind="money",
                neighbour_labels=("total", "amount due", "grand total", "amount payable",
                                  "balance due", "balance"),
                allowed_joins=("concat_none", "sum"),
                description=(
                    "Final amount payable for the invoice including tax "
                    "(the grand total / balance due)."
                ),
                aliases=("total_due", "amount_due", "grand_total", "invoice_total",
                         "balance_due", "total", "total_payable", "amount_payable"),
            ),
            # DeployH-44 optional fields. Absent on the document => absent
            # in the result; never inferred.
            "due_date": _optional(
                "due_date", "date", "Date by which payment is due.",
                ("due date", "payment due", "due"), ("payment_due_date", "pay_by"),
            ),
            "customer_name": _optional(
                "customer_name", "free_text",
                "Name of the party being billed (bill-to / buyer / customer).",
                ("bill to", "billed to", "customer", "sold to"),
                ("bill_to", "bill_to_name", "buyer_name", "client_name", "sold_to"),
            ),
            "vendor_address": _optional(
                "vendor_address", "free_text", "Postal address of the issuing vendor.",
                aliases=("supplier_address", "seller_address", "company_address"),
            ),
            "purchase_order_number": _optional(
                "purchase_order_number", "identifier",
                "Buyer's purchase-order reference quoted on the invoice.",
                ("po", "p.o.", "purchase order"), ("po_number", "po_no", "order_number"),
            ),
            "currency": _optional(
                "currency", "enum", "ISO currency code or symbol the amounts are in.",
                aliases=("currency_code",),
            ),
            "subtotal": _money(
                "subtotal", "Sum of line amounts before tax, shipping and discounts.",
                ("subtotal", "sub-total", "sub total", "net total"),
                ("sub_total", "net_amount", "amount_before_tax", "taxable_amount"),
            ),
            "tax_amount": _money(
                "tax_amount", "Total tax charged (VAT / GST / sales tax).",
                ("tax", "vat", "gst", "sales tax"),
                ("tax", "vat", "gst", "sales_tax", "vat_amount", "gst_amount", "total_tax"),
            ),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=(
            ConsistencyRule(target="subtotal", operands=("line_items.amount",)),
            ConsistencyRule(target="total_amount", operands=("subtotal", "tax_amount")),
        ),
    )
    reg.register("__default__", invoice)

    reg.register("__default__", KindSchema(
        kind="purchase_order",
        version=1,
        pii_structural=True,
        description="A buyer's order to a supplier for goods or services.",
        fields={
            "po_number": FieldSpec(
                name="po_number", tier="strict", kind="identifier",
                neighbour_labels=("po", "p.o.", "purchase order", "order no"),
                allowed_joins=("concat_none",),
                description="The buyer's unique purchase-order number.",
                aliases=("purchase_order_number", "order_number", "po_no", "po_id"),
            ),
            "order_date": FieldSpec(
                name="order_date", tier="strict", kind="date",
                neighbour_labels=("date", "order date", "po date"),
                allowed_joins=("concat_none",),
                description="Date the purchase order was issued.",
                aliases=("po_date", "date", "issue_date"),
            ),
            "buyer_name": FieldSpec(
                name="buyer_name", tier="strict", kind="free_text",
                neighbour_labels=("buyer", "bill to", "ship to", "from"),
                allowed_joins=("concat_whitespace",),
                description="Organisation placing the order (the issuer of the PO).",
                aliases=("company_name", "customer_name", "purchaser", "ordered_by"),
            ),
            "supplier_name": FieldSpec(
                name="supplier_name", tier="relaxed", kind="free_text",
                neighbour_labels=("vendor", "supplier", "to"),
                allowed_joins=("concat_whitespace",), required=False,
                description="Supplier the order is addressed to.",
                aliases=("vendor_name", "vendor", "supplier", "seller_name"),
            ),
            "total_amount": _money(
                "total_amount", "Total order value.", ("total", "grand total", "order total"),
                ("total", "order_total", "grand_total", "po_total"),
                required=True, tier="strict",
            ),
            "delivery_date": _optional(
                "delivery_date", "date", "Requested delivery date.",
                ("delivery date", "deliver by", "ship date"), ("ship_date", "required_by"),
            ),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
        consistency_rules=(
            ConsistencyRule(target="total_amount", operands=("line_items.amount",)),
        ),
    ))

    reg.register("__default__", KindSchema(
        kind="receipt",
        version=1,
        pii_structural=True,
        description="Proof of a completed payment issued by a merchant.",
        fields={
            "merchant_name": FieldSpec(
                name="merchant_name", tier="strict", kind="free_text",
                neighbour_labels=(),
                allowed_joins=("concat_whitespace",),
                description="Store or business that issued the receipt.",
                aliases=("company_name", "store_name", "vendor_name", "seller_name", "merchant"),
            ),
            "transaction_date": FieldSpec(
                name="transaction_date", tier="strict", kind="date",
                neighbour_labels=("date",),
                allowed_joins=("concat_none",),
                description="Date of the purchase.",
                aliases=("date", "purchase_date", "receipt_date"),
            ),
            "total_amount": _money(
                "total_amount", "Total amount paid.", ("total", "amount paid", "paid"),
                ("total", "total_paid", "amount_paid", "grand_total"),
                required=True, tier="strict",
            ),
            "tax_amount": _money(
                "tax_amount", "Tax included in the total.", ("tax", "vat", "gst"),
                ("tax", "vat", "gst"),
            ),
            "payment_method": _optional(
                "payment_method", "enum", "How the receipt was paid (cash, card, ...).",
                ("paid by", "payment", "card"), ("tender", "paid_by"),
            ),
            "receipt_number": _optional(
                "receipt_number", "identifier", "Receipt / transaction reference.",
                ("receipt", "trans", "txn", "ref"), ("transaction_id", "receipt_no", "reference"),
            ),
        },
        line_item_columns=_LINE_ITEM_COLUMNS,
    ))
