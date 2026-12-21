"""
Phase 9 — structured logging + per-request correlation.

This requires NO GCP library and no cost decision: Cloud Run automatically
ships everything the container writes to stdout/stderr to Cloud Logging, and
if that line is valid JSON with a "severity" key, Cloud Logging indexes it as
a structured log (levels, filterable fields) without the code having to talk
to any logging API directly. That is why there is no Protocol/Fake/Real
here: a single standard-library formatter works the same locally and in
production.

The correlation id (request_id) makes it possible, given a turn with
reported odd behavior, to find every log line of that specific turn —
redaction, Guard Router classification, agent decision, Post-Guard —
without guessing by timestamp.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def set_request_id(request_id: str) -> None:
    _request_id_var.set(request_id)


def get_request_id() -> str:
    return _request_id_var.get()


class StructuredJsonFormatter(logging.Formatter):
    """One JSON line per record, with 'severity' in the vocabulary Cloud
    Logging recognizes (DEBUG/INFO/WARNING/ERROR/CRITICAL already match
    Python's levelname values, so no mapping is needed)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "request_id": getattr(record, "request_id", get_request_id()),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
        }
        # Structured fields passed as logger.info(..., extra={"fields": {...}})
        # become top-level jsonPayload keys in Cloud Logging, which is what the
        # log-based metrics in infra/monitoring.tf extract (e.g.
        # jsonPayload.latency_ms). Reserved keys above are never overwritten.
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            for key, value in fields.items():
                payload.setdefault(key, value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_structured_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for existing_handler in list(root.handlers):
        root.removeHandler(existing_handler)
    handler = logging.StreamHandler()
    handler.setFormatter(StructuredJsonFormatter())
    root.addHandler(handler)
