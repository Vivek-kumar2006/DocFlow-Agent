"""JSONL execution tracing for docflow-agent."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

DEFAULT_TRACE_PATH = Path("runs/trace.jsonl")

_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|secret|password|passwd|auth[_-]?token|access[_-]?token|bearer)",
    re.IGNORECASE,
)
_GEMINI_KEY_VALUE_RE = re.compile(r"AIza[0-9A-Za-z_-]{20,}")


class TraceStep(BaseModel):
    """Single step record appended as one JSON line to runs/trace.jsonl."""

    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
    )
    run_id: str
    step: int
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    validation_result: Literal["valid", "invalid", "not_applicable"] = "not_applicable"
    validation_error: str | None = None
    approval_result: Literal["approved", "rejected"] | None = None
    latency_ms: float = 0.0
    token_usage: dict[str, int] | None = None


def redact_secrets(value: Any) -> Any:
    """Recursively mask secret keys and API-key-like strings before logging."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            if _SECRET_KEY_RE.search(str(key)):
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = redact_secrets(item)
        return sanitized

    if isinstance(value, list):
        return [redact_secrets(item) for item in value]

    if isinstance(value, str):
        return _GEMINI_KEY_VALUE_RE.sub("[REDACTED_API_KEY]", value)

    return value


def append_trace(entry: TraceStep, trace_path: Path | str = DEFAULT_TRACE_PATH) -> Path:
    """Redact any sensitive fields and append one JSON line to the trace file."""
    target = Path(trace_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    safe_entry = entry.model_copy(
        update={
            "arguments": redact_secrets(entry.arguments),
            "validation_error": redact_secrets(entry.validation_error),
        }
    )

    with target.open("a", encoding="utf-8") as fh:
        fh.write(safe_entry.model_dump_json() + "\n")

    return target
