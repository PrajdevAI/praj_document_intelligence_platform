"""I1 — cost-per-doc emitter + OTel setup.

A single module. The emitter accumulates stage spend in-process and flushes
one row per stage to ``cost_per_doc`` via ``CostRepo``. Prod additionally
emits a CloudWatch custom metric; the adapter interface is ``emit_metric``.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ..data.models import CostPerDoc
from ..data.repositories import CostRepo

try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
except ImportError:  # pragma: no cover
    trace = None  # type: ignore[assignment]

_LOG = logging.getLogger(__name__)
_OTEL_CONFIGURED = False


def configure_tracer() -> None:
    """Idempotent OTel setup — a console exporter in dev, swap in OTLP in prod."""
    global _OTEL_CONFIGURED
    if _OTEL_CONFIGURED or trace is None:
        return
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    _OTEL_CONFIGURED = True


def get_tracer(name: str) -> Any:
    configure_tracer()
    if trace is None:  # pragma: no cover
        return _NullTracer()
    return trace.get_tracer(name)


class _NullTracer:
    @contextmanager
    def start_as_current_span(self, name: str, **kwargs: Any) -> Iterator[Any]:
        yield self

    def set_attribute(self, *a: Any, **kw: Any) -> None:
        pass


@dataclass
class StageCost:
    stage: str
    cost_cents: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class CostLedger:
    """Per-document in-memory ledger. Flush writes rows + optional metric.

    Spend-cap enforcement (D2) is a thin helper: ``check_cap(limit_cents)``
    raises ``SpendCapExceeded`` once the running total crosses ``limit_cents``.
    """

    def __init__(
        self,
        document_id: str,
        tenant_id: str,
        attempt_no: int = 1,
        *,
        entries: list[dict] | None = None,
    ) -> None:
        self.document_id = document_id
        self.tenant_id = tenant_id
        self.attempt_no = attempt_no
        self._stages: dict[str, StageCost] = {}
        for e in entries or []:
            self._stages[e["stage"]] = StageCost(
                stage=e["stage"],
                cost_cents=int(e.get("cost_cents", 0)),
                input_tokens=int(e.get("input_tokens", 0)),
                output_tokens=int(e.get("output_tokens", 0)),
            )

    @property
    def entries(self) -> list[dict]:
        """X2 — flat list for S3 round-trip via ``LedgerStore``."""
        return [
            {
                "stage": s.stage,
                "cost_cents": s.cost_cents,
                "input_tokens": s.input_tokens,
                "output_tokens": s.output_tokens,
            }
            for s in self._stages.values()
        ]

    def add(
        self,
        stage: str,
        *,
        cost_cents: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        sc = self._stages.setdefault(stage, StageCost(stage=stage))
        sc.cost_cents += cost_cents
        sc.input_tokens += input_tokens
        sc.output_tokens += output_tokens

    @property
    def total_cents(self) -> int:
        return sum(s.cost_cents for s in self._stages.values())

    def check_cap(self, limit_cents: int) -> None:
        from ..errors import SpendCapExceeded

        if self.total_cents > limit_cents:
            raise SpendCapExceeded(
                f"document {self.document_id}: spent {self.total_cents}c > cap {limit_cents}c"
            )

    def would_exceed(self, estimate_cents: int, limit_cents: int) -> bool:
        """D2 pre-flight — would running +estimate_cents cross the cap?"""
        return (self.total_cents + estimate_cents) > limit_cents

    def flush(self, repo: CostRepo) -> None:
        for s in self._stages.values():
            repo.add(
                CostPerDoc(
                    document_id=self.document_id,
                    tenant_id=self.tenant_id,
                    stage=s.stage,
                    attempt_no=self.attempt_no,
                    cost_cents=s.cost_cents,
                    input_tokens=s.input_tokens,
                    output_tokens=s.output_tokens,
                )
            )
        _LOG.info(
            "cost_per_doc",
            extra={
                "document_id": self.document_id,
                "tenant_id": self.tenant_id,
                "total_cents": self.total_cents,
                "stages": {s.stage: s.cost_cents for s in self._stages.values()},
            },
        )
