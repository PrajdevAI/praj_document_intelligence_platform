"""Schema-driven mapping layer (DeployH-44).

One module, consumed by every stage that touches extracted fields, so the
extractor prompt, the canonical-name mapping, the verifier and the
recovery ladder all derive their behaviour from the same ``KindSchema``:

- ``render_prompt`` -- the extraction prompt, built from the schema's
  field names, descriptions, aliases, required/optional flags and
  line-item columns. Nothing about any specific layout or vendor.
- ``canonicalize`` -- maps the names the model returned onto canonical
  schema names via the schema-declared aliases (exact canonical names win
  over aliases; an alias claimed by two fields is ambiguous and ignored).
  Anything that is not a schema field is kept, with its evidence pointer,
  as an ``additional`` field -- never discarded.
- ``finalize`` -- canonicalize + classify + normalize; returns the
  ``ExtractionResult`` every downstream stage consumes.

Grounding is unchanged: pointers are never invented here and values are
always re-derived from the cited blocks by the B3 copier.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from ..schemas import LINE_ITEMS, FieldSpec, KindSchema
from .extraction import ExtractionResult, Pointer
from .normalize import normalize
from .parsing import Block

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_LINE_ITEM_KEY = re.compile(r"^\s*line[_\s-]*items?\s*\[\s*(\d+)\s*\]\s*\.\s*(.+?)\s*$", re.IGNORECASE)

REQUIRED = "required"
OPTIONAL = "optional"
ADDITIONAL = "additional"
LINE_ITEM = "line_item"


def norm_key(name: str) -> str:
    return _NON_ALNUM.sub("_", (name or "").strip().lower()).strip("_")


def line_item_key(index: int, column: str) -> str:
    return f"{LINE_ITEMS}[{index}].{column}"


def parse_line_item_key(name: str) -> tuple[int, str] | None:
    m = _LINE_ITEM_KEY.match(name or "")
    if not m:
        return None
    return int(m[1]), norm_key(m[2])


def _alias_index(specs: Mapping[str, FieldSpec]) -> dict[str, str]:
    """normalized alias -> canonical name; ambiguous aliases dropped."""
    index: dict[str, str] = {}
    ambiguous: set[str] = set()
    for canonical, spec in specs.items():
        for alias in spec.aliases:
            key = norm_key(alias)
            if not key or key in specs:
                continue  # a canonical name is never an alias of another field
            if key in index and index[key] != canonical:
                ambiguous.add(key)
            index[key] = canonical
    for key in ambiguous:
        index.pop(key, None)
    return index


def classify(name: str, schema: KindSchema) -> str:
    if parse_line_item_key(name) is not None:
        return LINE_ITEM
    spec = schema.fields.get(name)
    if spec is None:
        return ADDITIONAL
    return REQUIRED if spec.required else OPTIONAL


def spec_for(name: str, schema: KindSchema) -> FieldSpec | None:
    """Schema spec for a canonical field or a line-item cell."""
    li = parse_line_item_key(name)
    if li is not None:
        return schema.line_item_columns.get(li[1])
    return schema.fields.get(name)


# ---------- canonicalize -----------------------------------------------------


def canonicalize(
    pointers: Mapping[str, Pointer],
    schema: KindSchema,
) -> tuple[dict[str, Pointer], dict[str, str]]:
    """Return ``(canonical_pointers, mapping)``.

    ``mapping`` records ``returned_name -> stored_name`` for every key whose
    name changed (alias resolution or key normalization).
    """
    field_index = _alias_index(schema.fields)
    column_index = _alias_index(schema.line_item_columns)
    out: dict[str, Pointer] = {}
    mapping: dict[str, str] = {}

    def _put(returned: str, target: str, ptr: Pointer) -> bool:
        if target in out:
            return False
        out[target] = ptr
        if target != returned:
            mapping[returned] = target
        return True

    # Pass 1: exact canonical names (they beat any alias for the same slot).
    for name, ptr in pointers.items():
        if name in schema.fields:
            _put(name, name, ptr)

    # Pass 2: line items, aliases, additional.
    for name, ptr in pointers.items():
        if name in schema.fields:
            continue
        li = parse_line_item_key(name)
        if li is not None:
            idx, col = li
            col = col if col in schema.line_item_columns else column_index.get(col, col)
            _put(name, line_item_key(idx, col), ptr)
            continue
        key = norm_key(name)
        canonical = key if key in schema.fields else field_index.get(key)
        if canonical is not None and _put(name, canonical, ptr):
            continue
        # Not a schema field (or its slot is already filled by a better
        # match): preserve it as an additional field with its evidence.
        if not schema.allow_additional:
            mapping[name] = "__dropped__"
            continue
        target = key or "field"
        n = 2
        while target in out or target in schema.fields:
            target = f"{key}_{n}"
            n += 1
        _put(name, target, ptr)
    return out, mapping


def finalize(
    result: ExtractionResult,
    schema: KindSchema,
    blocks: Sequence[Block],
    *,
    date_order: str | None = None,
) -> ExtractionResult:
    """Canonicalize names, re-copy values from evidence, classify, normalize.

    Idempotent: finalizing an already-final result is a no-op on names.
    """
    from .extraction import copy_value

    pointers, mapping = canonicalize(result.pointers, schema)
    blocks_by_id = {b["id"]: b for b in blocks}
    values: dict[str, str | float] = {}
    normalized: dict[str, str | None] = {}
    classes: dict[str, str] = {}
    old_values = result.values
    reverse = {v: k for k, v in mapping.items()}
    for name, ptr in pointers.items():
        try:
            literal: str | float = copy_value(ptr, blocks_by_id)
        except Exception:  # noqa: BLE001 — unknown block ids: verifier reports it
            literal = old_values.get(reverse.get(name, name), "")
        values[name] = literal
        classes[name] = classify(name, schema)
        spec = spec_for(name, schema)
        kind = spec.kind if spec is not None else "free_text"
        normalized[name] = normalize(kind, str(literal), date_order=date_order).value
    merged_mapping = {**result.mapping, **mapping}
    return ExtractionResult(
        pointers=pointers,
        values=values,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cost_cents=result.cost_cents,
        normalized=normalized,
        field_classes=classes,
        mapping=merged_mapping,
        schema_id=schema.schema_id,
    )


# ---------- prompt ---------------------------------------------------------


def _field_line(name: str, spec: FieldSpec) -> str:
    need = "REQUIRED" if spec.required else "optional"
    parts = [f"- {name} ({spec.kind}, {need})"]
    if spec.description:
        parts.append(f": {spec.description}")
    if spec.aliases:
        parts.append(f" [may be labelled/known as: {', '.join(spec.aliases)}]")
    return "".join(parts)


def render_blocks(blocks: Sequence[Block]) -> list[str]:
    """Compact, deterministic block listing for the prompt.

    - Blocks with no text (PAGE, TABLE, KEY_VALUE_SET ...) are omitted.
    - WORD blocks that are children of a listed LINE/CELL are not repeated
      as rows; instead, a LINE that mixes a label and a value lists its
      word ids so the model can cite just the value (``$536.25``) rather
      than the whole line (``Total Due: $536.25``).
    - CELL blocks carry their table/row/column so line items can be read
      structurally.
    Blocks without ``children`` (digital-PDF parser, legacy checkpoints)
    render exactly as before: ``id | p<page> | text``.
    """
    by_id = {b.get("id"): b for b in blocks}
    covered: set[str] = set()
    for b in blocks:
        if b.get("kind") in ("LINE", "CELL", "MERGED_CELL"):
            covered.update(b.get("children") or ())
    lines: list[str] = []
    for b in blocks:
        bid = b.get("id", "")
        text = (b.get("text") or "").replace("\n", " ").strip()
        if not text or bid in covered:
            continue
        page = b.get("page", 1)
        kind = b.get("kind")
        if kind == "CELL":
            row = f"  {bid} | p{page} | cell t={b.get('table_id', '')} r{b.get('row')} c{b.get('col')} | {text}"
        else:
            row = f"  {bid} | p{page} | {text}"
        children = [c for c in (b.get("children") or ()) if c in by_id]
        if len(children) > 1 and any(ch.isdigit() for ch in text):
            words = ", ".join(f"{c}={by_id[c].get('text', '')!r}" for c in children)
            row += f" || words: {words}"
        lines.append(row)
    return lines


def render_prompt(blocks: Sequence[Block], schema: KindSchema) -> str:
    out = [f"Document kind: {schema.kind} (schema {schema.schema_id})"]
    if schema.description:
        out.append(f"Kind description: {schema.description}")
    out.append("")
    out.append("Canonical fields (use these exact names as keys):")
    for name, spec in schema.fields.items():
        out.append(_field_line(name, spec))
    if schema.line_item_columns:
        cols = ", ".join(
            f"{c} ({s.kind})" for c, s in schema.line_item_columns.items()
        )
        out.append(
            f"Line items: one entry per table row, keys "
            f"\"{LINE_ITEMS}[<row index from 0>].<column>\" with columns: {cols}. "
            "Skip header and total rows."
        )
    out.append("")
    out.append("Available blocks (id | page | text):")
    out.extend(render_blocks(blocks))
    out.append("")
    out.append(
        'Return JSON: {"pointers": {"<canonical field or line item key>": '
        '{"block_ids": ["<id>", ...], "join": "concat_none" | "concat_whitespace" | '
        '"sum" | "pick_first" | null}}, "additional": {"<snake_case_name>": '
        '{"block_ids": [...], "join": ...}}}.'
    )
    out.append(
        "Rules: map each document label to the canonical field with the same "
        "MEANING, whatever wording the document uses. Cite the block(s) holding "
        "ONLY the value (prefer a word id over a whole line that also contains "
        "the label). Single-block pointers use join=null. Use only block ids "
        "listed above. If a field is not on the document, omit it -- never "
        "guess or point at an unrelated block. Put other meaningful "
        "document-specific fields under \"additional\"."
    )
    return "\n".join(out)


# ---------- persistence --------------------------------------------------


def to_record(
    pointers: Mapping[str, Mapping[str, object]] | Mapping[str, Pointer],
    values: Mapping[str, object],
    *,
    normalized: Mapping[str, object] | None = None,
    field_classes: Mapping[str, str] | None = None,
    mapping: Mapping[str, str] | None = None,
) -> dict[str, dict[str, object]]:
    """Build the ``Extraction.record`` JSONB payload.

    Backward compatible: every field keeps the pre-DeployH-44 keys
    ``value``/``block_ids``/``join``; DeployH-44 keys (``normalized``,
    ``field_class``, ``mapped_from``) are added only when known, so readers
    of older records and of the old key set are unaffected.
    """
    normalized = normalized or {}
    field_classes = field_classes or {}
    origin = {v: k for k, v in (mapping or {}).items() if v != "__dropped__"}
    record: dict[str, dict[str, object]] = {}
    for f, p in pointers.items():
        if isinstance(p, Pointer):
            block_ids, join = list(p.block_ids), p.join
        else:
            block_ids, join = list(p.get("block_ids", []) or []), p.get("join")
        entry: dict[str, object] = {"value": values.get(f), "block_ids": block_ids, "join": join}
        if f in normalized:
            entry["normalized"] = normalized[f]
        if f in field_classes:
            entry["field_class"] = field_classes[f]
        if f in origin:
            entry["mapped_from"] = origin[f]
        record[f] = entry
    return record


# ---------- checkpoint (de)serialization ----------------------------------


def result_to_checkpoint(result: ExtractionResult) -> dict[str, object]:
    return {
        "values": dict(result.values),
        "pointers": {
            f: {"block_ids": list(p.block_ids), "join": p.join}
            for f, p in result.pointers.items()
        },
        "cost_cents": result.cost_cents,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        # DeployH-44 keys; absent in older checkpoints.
        "normalized": dict(result.normalized),
        "field_classes": dict(result.field_classes),
        "mapping": dict(result.mapping),
        "schema_id": result.schema_id,
    }


def result_from_checkpoint(chk: Mapping[str, object]) -> ExtractionResult:
    raw_ptrs = chk.get("pointers") or {}
    pointers = {
        f: Pointer(block_ids=tuple(p["block_ids"]), join=p.get("join"))
        for f, p in raw_ptrs.items()  # type: ignore[union-attr]
    }
    return ExtractionResult(
        values=dict(chk.get("values") or {}),  # type: ignore[arg-type]
        pointers=pointers,
        cost_cents=int(chk.get("cost_cents", 0) or 0),  # type: ignore[arg-type]
        input_tokens=int(chk.get("input_tokens", 0) or 0),  # type: ignore[arg-type]
        output_tokens=int(chk.get("output_tokens", 0) or 0),  # type: ignore[arg-type]
        normalized=dict(chk.get("normalized") or {}),  # type: ignore[arg-type]
        field_classes=dict(chk.get("field_classes") or {}),  # type: ignore[arg-type]
        mapping=dict(chk.get("mapping") or {}),  # type: ignore[arg-type]
        schema_id=str(chk.get("schema_id") or ""),
    )
