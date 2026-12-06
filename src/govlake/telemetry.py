"""OpenTelemetry tracing for governed requests.

One span per data request, carrying who asked what, the generated SQL, masking, row filters,
suppression, cost and outcome. Result values are never attributes.

Spans are written to `<home>/audit/spans.jsonl`, never to stdout (stdout is the MCP channel in
stdio mode). If OTEL_EXPORTER_OTLP_ENDPOINT is set and the `otlp` extra is installed, spans are
also sent to that collector. The hash-chained audit.jsonl remains the record of truth; tracing
is best effort and its failures never block an answer or an audit event.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

from govlake import __version__
from govlake.config import Settings

log = logging.getLogger(__name__)
TRACER_NAME = "govlake"


class JsonlSpanExporter(SpanExporter):
    """Append each finished span as one JSON line."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            with self._lock, self.path.open("a", encoding="utf-8", newline="\n") as f:
                for span in spans:
                    f.write(span.to_json(indent=None) + "\n")
            return SpanExportResult.SUCCESS
        except OSError:
            log.exception("could not write spans")
            return SpanExportResult.FAILURE


def spans_path(settings: Settings) -> Path:
    return settings.audit_log.parent / "spans.jsonl"


def build_provider(settings: Settings) -> TracerProvider:
    resource = Resource.create({"service.name": "govlake", "service.version": __version__})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(JsonlSpanExporter(spans_path(settings))))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
        except ImportError:
            log.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set but the 'otlp' extra is missing")
        else:
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


def tracer(provider: TracerProvider | None = None) -> trace.Tracer:
    return (provider or trace.get_tracer_provider()).get_tracer(TRACER_NAME, __version__)
