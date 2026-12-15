"""Arize Phoenix OpenTelemetry + OpenInference instrumentation for PydanticAI.

Phoenix is strictly an observability layer: if the collector is unavailable or
disabled, AgencyOps continues running without error.
"""

from __future__ import annotations

import logging
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from domainkit.config import AppConfig

logger = logging.getLogger(__name__)

_INSTRUMENTED = False
_TRACER_PROVIDER: TracerProvider | None = None


def setup_phoenix_telemetry(config: AppConfig) -> bool:
    """Configure OTLP HTTP export to Arize Phoenix and instrument PydanticAI.

    Safe to call multiple times; never raises if Phoenix is down.

    Args:
        config: Application configuration containing Phoenix settings.

    Returns:
        True if telemetry is active, False otherwise.
    """
    global _INSTRUMENTED, _TRACER_PROVIDER

    if not config.phoenix_enabled:
        return False

    if _INSTRUMENTED:
        return True

    try:
        endpoint = f"{config.phoenix_collector_endpoint.rstrip('/')}/v1/traces"
        resource = Resource.create(
            {
                "service.name": config.phoenix_project_name,
                "openinference.project.name": config.phoenix_project_name,
            }
        )
        from openinference.instrumentation.pydantic_ai import OpenInferenceSpanProcessor
        from pydantic_ai import Agent

        provider = TracerProvider(resource=resource)
        provider.add_span_processor(OpenInferenceSpanProcessor())
        exporter = OTLPSpanExporter(endpoint=endpoint, timeout=2.0)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(provider)

        Agent.instrument_all()
        _TRACER_PROVIDER = provider
        _INSTRUMENTED = True
        return True
    except Exception as exc:
        logger.warning("Phoenix telemetry setup skipped: %s", exc)
        return False


def get_tracer() -> Any:
    """Return an OpenTelemetry tracer for AgencyOps."""
    return trace.get_tracer("domainkit.agencyops")


def flush_telemetry() -> None:
    """Flush pending spans to Phoenix without raising if collector is down."""
    if _TRACER_PROVIDER is not None:
        try:
            _TRACER_PROVIDER.force_flush(timeout_millis=1500)
        except Exception:
            pass
