"""CLI agent loop for docflow-agent using the official Gemini Interactions API."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Protocol

from dotenv import load_dotenv
from google import genai
from pydantic import BaseModel, Field

from guardrails import (
    DEFAULT_MAX_STEPS,
    MAX_RETRIES_PER_STEP,
    MaxStepsExceededError,
    can_retry_validation,
    check_risky_tool_call,
    check_step_limit,
    prompt_for_approval,
    validate_tool_args,
)
from tools import check_policy, draft_summary, extract_fields
from trace import DEFAULT_TRACE_PATH, TraceStep, append_trace

DEFAULT_MODEL = "gemini-4-hydrogen"

SYSTEM_PROMPT = """You are DocFlow, a careful business document review assistant.
For any document you receive, follow these steps in order:
1. Call `extract_fields` with the raw document text.
2. Call `check_policy` with the extracted fields. Never invent or guess missing or ambiguous dates/amounts; pass null when unknown.
3. Call `draft_summary` with the extracted fields and the policy issues list.
4. Once `draft_summary` succeeds, reply concisely with the drafted approval summary.
"""

_EXTRACTED_FIELDS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "parties": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Named parties or organizations involved in the document.",
        },
        "amount": {
            "type": ["number", "null"],
            "description": "Non-negative monetary amount, or null if missing.",
        },
        "currency": {
            "type": ["string", "null"],
            "description": "3-letter currency code (e.g. USD, EUR), or null if unknown.",
        },
        "start_date": {
            "type": ["string", "null"],
            "description": "Start date in YYYY-MM-DD format, or null if missing or ambiguous.",
        },
        "end_date": {
            "type": ["string", "null"],
            "description": "End date in YYYY-MM-DD format, or null if missing or ambiguous.",
        },
    },
    "required": ["parties", "amount", "currency", "start_date", "end_date"],
}

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "extract_fields",
        "description": "Deterministically extract parties, amount, currency, start_date, and end_date from raw document text.",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Raw text of the business document.",
                }
            },
            "required": ["text"],
        },
    },
    {
        "type": "function",
        "name": "check_policy",
        "description": "Check extracted fields against business policy rules and return issues plus whether approval is required.",
        "parameters": {
            "type": "object",
            "properties": {
                "fields": _EXTRACTED_FIELDS_SCHEMA,
            },
            "required": ["fields"],
        },
    },
    {
        "type": "function",
        "name": "draft_summary",
        "description": "Draft a short plain-text approval summary from extracted fields and policy issues.",
        "parameters": {
            "type": "object",
            "properties": {
                "fields": _EXTRACTED_FIELDS_SCHEMA,
                "issues": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of policy issues returned by check_policy.",
                },
            },
            "required": ["fields", "issues"],
        },
    },
]

TOOL_FUNCTIONS: dict[str, Callable[..., BaseModel]] = {
    "extract_fields": extract_fields,
    "check_policy": check_policy,
    "draft_summary": draft_summary,
}


class ModelToolCall(BaseModel):
    """Normalized representation of a tool call requested by a model."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelTurnResponse(BaseModel):
    """Normalized response from one model turn."""

    interaction_id: str | None = None
    tool_calls: list[ModelToolCall] = Field(default_factory=list)
    output_text: str | None = None
    token_usage: dict[str, int] | None = None


class ModelClient(Protocol):
    """Minimal interface for live Gemini and future mock model clients."""

    def create_turn(
        self,
        turn_input: Any,
        previous_interaction_id: str | None = None,
    ) -> ModelTurnResponse:
        """Send one turn to the model and return normalized tool calls or text."""
        ...


class AgentResult(BaseModel):
    """Final outcome of an agent run."""

    run_id: str
    status: Literal["completed", "rejected", "max_steps_reached", "validation_failed"]
    output: str
    steps_taken: int
    trace_path: str


def _extract_token_usage(usage: Any) -> dict[str, int] | None:
    """Convert Gemini Usage object into a compact integer dictionary if available."""
    if usage is None:
        return None
    mapping = {
        "input_tokens": getattr(usage, "total_input_tokens", None),
        "output_tokens": getattr(usage, "total_output_tokens", None),
        "total_tokens": getattr(usage, "total_tokens", None),
    }
    cleaned = {k: int(v) for k, v in mapping.items() if v is not None}
    return cleaned or None


class GeminiInteractionsClient:
    """Thin adapter around the official google-genai Interactions API."""

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL) -> None:
        self._client = genai.Client(api_key=api_key)
        self._model = model

    def create_turn(
        self,
        turn_input: Any,
        previous_interaction_id: str | None = None,
    ) -> ModelTurnResponse:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "input": turn_input,
            "tools": TOOL_DECLARATIONS,
            "system_instruction": SYSTEM_PROMPT,
        }
        if previous_interaction_id is not None:
            kwargs["previous_interaction_id"] = previous_interaction_id

        interaction = self._client.interactions.create(**kwargs)

        tool_calls: list[ModelToolCall] = []
        for step in getattr(interaction, "steps", None) or []:
            if getattr(step, "type", None) == "function_call":
                raw_args = getattr(step, "arguments", None)
                args_dict = dict(raw_args) if isinstance(raw_args, dict) else {}
                tool_calls.append(
                    ModelToolCall(
                        id=str(getattr(step, "id", "")),
                        name=str(getattr(step, "name", "")),
                        arguments=args_dict,
                    )
                )

        return ModelTurnResponse(
            interaction_id=getattr(interaction, "id", None),
            tool_calls=tool_calls,
            output_text=getattr(interaction, "output_text", None),
            token_usage=_extract_token_usage(getattr(interaction, "usage", None)),
        )


class MockModelClient:
    """Scripted mock model client that replays the 3-tool flow without an API key."""

    def __init__(self) -> None:
        self._turn = 0
        self._fields: dict[str, Any] = {}

    @staticmethod
    def _parse_first_result(turn_input: Any) -> dict[str, Any]:
        if isinstance(turn_input, list) and turn_input:
            result_blocks = turn_input[0].get("result") or []
            if result_blocks:
                return json.loads(result_blocks[0].get("text", "{}"))
        return {}

    def create_turn(
        self,
        turn_input: Any,
        previous_interaction_id: str | None = None,
    ) -> ModelTurnResponse:
        self._turn += 1

        if self._turn == 1:
            text = str(turn_input)
            marker = "\n\n"
            doc_text = text.split(marker, 1)[1] if marker in text else text
            return ModelTurnResponse(
                interaction_id="mock_turn_1",
                tool_calls=[
                    ModelToolCall(
                        id="mock_call_1",
                        name="extract_fields",
                        arguments={"text": doc_text},
                    )
                ],
            )

        payload = self._parse_first_result(turn_input)

        if self._turn == 2:
            self._fields = payload
            return ModelTurnResponse(
                interaction_id="mock_turn_2",
                tool_calls=[
                    ModelToolCall(
                        id="mock_call_2",
                        name="check_policy",
                        arguments={"fields": self._fields},
                    )
                ],
            )

        if self._turn == 3:
            issues = payload.get("issues", [])
            return ModelTurnResponse(
                interaction_id="mock_turn_3",
                tool_calls=[
                    ModelToolCall(
                        id="mock_call_3",
                        name="draft_summary",
                        arguments={"fields": self._fields, "issues": issues},
                    )
                ],
            )

        summary = payload.get("summary", "")
        return ModelTurnResponse(
            interaction_id=f"mock_turn_{self._turn}",
            tool_calls=[],
            output_text=summary,
        )


def _is_truthy_env(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def build_live_client(model: str | None = None) -> GeminiInteractionsClient:
    """Load GEMINI_API_KEY from .env/environment and return a Gemini client."""
    load_dotenv()
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "your_gemini_api_key_here":
        raise RuntimeError(
            "GEMINI_API_KEY is missing. Copy .env.example to .env and add your Gemini API key, "
            "or run with --mock (or DOCFLOW_MOCK_LLM=true)."
        )
    chosen_model = model or os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
    return GeminiInteractionsClient(api_key=api_key, model=chosen_model)


def run_agent(
    document_text: str,
    model_client: ModelClient,
    max_steps: int = DEFAULT_MAX_STEPS,
    trace_path: Path | str = DEFAULT_TRACE_PATH,
    approval_fn: Callable[[str], Literal["approved", "rejected"]] = prompt_for_approval,
) -> AgentResult:
    """Run the tool-calling loop with validation retries, approval pauses, and tracing."""
    run_id = uuid.uuid4().hex[:8]
    previous_interaction_id: str | None = None
    next_input: Any = f"Please review this business document:\n\n{document_text}"
    step_num = 0
    consecutive_validation_errors = 0
    last_summary: str | None = None

    while True:
        step_num += 1
        try:
            check_step_limit(step_num, max_steps=max_steps)
        except MaxStepsExceededError as exc:
            append_trace(
                TraceStep(
                    run_id=run_id,
                    step=step_num,
                    tool_name=None,
                    validation_result="not_applicable",
                    validation_error=str(exc),
                ),
                trace_path=trace_path,
            )
            return AgentResult(
                run_id=run_id,
                status="max_steps_reached",
                output=str(exc),
                steps_taken=step_num - 1,
                trace_path=str(trace_path),
            )

        turn_start = time.perf_counter()
        response = model_client.create_turn(
            next_input,
            previous_interaction_id=previous_interaction_id,
        )
        llm_latency_ms = round((time.perf_counter() - turn_start) * 1000, 2)
        previous_interaction_id = response.interaction_id

        if not response.tool_calls:
            append_trace(
                TraceStep(
                    run_id=run_id,
                    step=step_num,
                    tool_name=None,
                    validation_result="not_applicable",
                    latency_ms=llm_latency_ms,
                    token_usage=response.token_usage,
                ),
                trace_path=trace_path,
            )
            final_text = (response.output_text or last_summary or "").strip()
            return AgentResult(
                run_id=run_id,
                status="completed",
                output=final_text,
                steps_taken=step_num,
                trace_path=str(trace_path),
            )

        function_results: list[dict[str, Any]] = []
        for idx, call in enumerate(response.tool_calls):
            turn_ms = llm_latency_ms if idx == 0 else 0.0
            outcome = validate_tool_args(call.name, call.arguments)

            if not outcome.ok or outcome.validated_args is None:
                consecutive_validation_errors += 1
                error_msg = outcome.error_message or "Unknown validation error."
                append_trace(
                    TraceStep(
                        run_id=run_id,
                        step=step_num,
                        tool_name=call.name,
                        arguments=call.arguments,
                        validation_result="invalid",
                        validation_error=error_msg,
                        latency_ms=turn_ms,
                        token_usage=response.token_usage if idx == 0 else None,
                    ),
                    trace_path=trace_path,
                )

                # Allow up to MAX_RETRIES_PER_STEP retries after the first failure.
                if not can_retry_validation(consecutive_validation_errors - 1):
                    return AgentResult(
                        run_id=run_id,
                        status="validation_failed",
                        output=(
                            f"Stopped: tool '{call.name}' failed validation after "
                            f"{MAX_RETRIES_PER_STEP} retries. Last error: {error_msg}"
                        ),
                        steps_taken=step_num,
                        trace_path=str(trace_path),
                    )

                function_results.append(
                    {
                        "type": "function_result",
                        "name": call.name,
                        "call_id": call.id,
                        "result": [{"type": "text", "text": json.dumps({"error": error_msg})}],
                    }
                )
                continue

            consecutive_validation_errors = 0

            is_risky, reason = check_risky_tool_call(call.name, outcome.validated_args)
            approval_result: Literal["approved", "rejected"] | None = None
            if is_risky:
                approval_result = approval_fn(reason or "High-value document requires approval.")
                if approval_result == "rejected":
                    append_trace(
                        TraceStep(
                            run_id=run_id,
                            step=step_num,
                            tool_name=call.name,
                            arguments=call.arguments,
                            validation_result="valid",
                            approval_result="rejected",
                            latency_ms=turn_ms,
                            token_usage=response.token_usage if idx == 0 else None,
                        ),
                        trace_path=trace_path,
                    )
                    return AgentResult(
                        run_id=run_id,
                        status="rejected",
                        output=f"Stopped: action '{call.name}' rejected by user ({reason}).",
                        steps_taken=step_num,
                        trace_path=str(trace_path),
                    )

            tool_start = time.perf_counter()
            tool_fn = TOOL_FUNCTIONS[call.name]
            tool_output = tool_fn(**outcome.validated_args)
            tool_ms = round((time.perf_counter() - tool_start) * 1000, 2)
            payload = tool_output.model_dump(mode="json")

            if call.name == "draft_summary":
                last_summary = payload.get("summary")

            append_trace(
                TraceStep(
                    run_id=run_id,
                    step=step_num,
                    tool_name=call.name,
                    arguments=call.arguments,
                    validation_result="valid",
                    approval_result=approval_result,
                    latency_ms=round(turn_ms + tool_ms, 2),
                    token_usage=response.token_usage if idx == 0 else None,
                ),
                trace_path=trace_path,
            )

            function_results.append(
                {
                    "type": "function_result",
                    "name": call.name,
                    "call_id": call.id,
                    "result": [{"type": "text", "text": json.dumps(payload)}],
                }
            )

        next_input = function_results


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="docflow-agent",
        description="Review a short business document with Gemini tool calling and guardrails.",
    )
    source_group = parser.add_mutually_exclusive_group(required=True)
    source_group.add_argument("file", nargs="?", help="Path to a document text file.")
    source_group.add_argument("--text", help="Inline document text to review.")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use scripted mock LLM mode instead of calling Gemini (no API key needed).",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"Maximum agent turns before stopping (default: {DEFAULT_MAX_STEPS}).",
    )
    parser.add_argument(
        "--trace-path",
        default=str(DEFAULT_TRACE_PATH),
        help=f"Path to JSONL trace file (default: {DEFAULT_TRACE_PATH}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for running docflow-agent."""
    load_dotenv()
    args = _parse_args(argv)

    if args.text is not None:
        document_text = args.text
    else:
        doc_path = Path(args.file)
        if not doc_path.is_file():
            print(f"Error: document file not found: {doc_path}", file=sys.stderr)
            return 1
        document_text = doc_path.read_text(encoding="utf-8")

    use_mock = args.mock or _is_truthy_env("DOCFLOW_MOCK_LLM")
    if use_mock:
        print("[MOCK MODE] Running with scripted tool-call sequence (no API calls).")
        client: ModelClient = MockModelClient()
    else:
        try:
            client = build_live_client()
        except RuntimeError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 1

    result = run_agent(
        document_text=document_text,
        model_client=client,
        max_steps=args.max_steps,
        trace_path=args.trace_path,
    )

    print(f"\n[{result.status}] (run_id={result.run_id}, steps={result.steps_taken})")
    print(result.output)
    print(f"\nTrace written to: {result.trace_path}")
    return 0 if result.status == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
