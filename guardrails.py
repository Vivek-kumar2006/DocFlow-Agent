"""Guardrails for step limits, Pydantic argument validation, and human approval."""

from __future__ import annotations

from typing import Any, Callable, Literal

from pydantic import BaseModel, Field, ValidationError

from tools import (
    APPROVAL_THRESHOLD,
    CheckPolicyInput,
    DraftSummaryInput,
    ExtractFieldsInput,
)

DEFAULT_MAX_STEPS = 8
MAX_RETRIES_PER_STEP = 2

TOOL_INPUT_SCHEMAS: dict[str, type[BaseModel]] = {
    "extract_fields": ExtractFieldsInput,
    "check_policy": CheckPolicyInput,
    "draft_summary": DraftSummaryInput,
}


class MaxStepsExceededError(RuntimeError):
    """Raised when the agent loop exceeds the configured step limit."""


class ValidationOutcome(BaseModel):
    """Result of validating raw tool arguments against a Pydantic input schema."""

    ok: bool
    validated_args: dict[str, Any] | None = None
    error_message: str | None = None


def check_step_limit(step: int, max_steps: int = DEFAULT_MAX_STEPS) -> None:
    """Stop execution if the current step exceeds max_steps."""
    if max_steps < 1:
        raise ValueError("max_steps must be at least 1.")
    if step > max_steps:
        raise MaxStepsExceededError(
            f"Stopped: reached maximum step limit ({max_steps}) before completing the task."
        )


def can_retry_validation(retries_used: int, max_retries: int = MAX_RETRIES_PER_STEP) -> bool:
    """Return True if another validation retry is allowed for the current step."""
    return retries_used < max_retries


def validate_tool_args(tool_name: str, raw_args: Any) -> ValidationOutcome:
    """Validate raw tool arguments using the tool's Pydantic input schema."""
    schema = TOOL_INPUT_SCHEMAS.get(tool_name)
    if schema is None:
        valid_names = ", ".join(sorted(TOOL_INPUT_SCHEMAS))
        return ValidationOutcome(
            ok=False,
            error_message=f"Unknown tool '{tool_name}'. Available tools: {valid_names}.",
        )

    if not isinstance(raw_args, dict):
        return ValidationOutcome(
            ok=False,
            error_message=(
                f"Invalid arguments for '{tool_name}': expected a JSON object, "
                f"got {type(raw_args).__name__}."
            ),
        )

    try:
        parsed = schema.model_validate(raw_args)
    except ValidationError as exc:
        # Format errors concisely so the LLM can repair its arguments on retry.
        details = "; ".join(
            f"{'.'.join(str(part) for part in err['loc']) or 'input'}: {err['msg']}"
            for err in exc.errors()
        )
        return ValidationOutcome(
            ok=False,
            error_message=f"Validation failed for '{tool_name}': {details}",
        )

    return ValidationOutcome(
        ok=True,
        validated_args=parsed.model_dump(mode="python"),
    )


def is_risky_amount(amount: float | None) -> bool:
    """Return True if a monetary amount exceeds the human-approval threshold."""
    return amount is not None and amount > APPROVAL_THRESHOLD


def check_risky_tool_call(tool_name: str, validated_args: dict[str, Any]) -> tuple[bool, str | None]:
    """Identify whether a validated tool call requires human approval before execution.

    Only actions that finalize or act on a high-value document (draft_summary)
    pause for approval so extract_fields and check_policy can inspect it first.
    """
    if tool_name != "draft_summary":
        return False, None

    fields = validated_args.get("fields") or {}
    amount = fields.get("amount") if isinstance(fields, dict) else getattr(fields, "amount", None)
    currency = (
        fields.get("currency") if isinstance(fields, dict) else getattr(fields, "currency", None)
    )

    if is_risky_amount(amount):
        currency_label = currency or "unknown currency"
        reason = (
            f"Document amount ({amount:,.2f} {currency_label}) exceeds "
            f"{APPROVAL_THRESHOLD:,.0f}."
        )
        return True, reason

    return False, None


def prompt_for_approval(
    reason: str,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> Literal["approved", "rejected"]:
    """Pause and ask the user to type 'approve' or 'reject' before a risky step."""
    output_fn(f"\n[GUARDRAIL] Human approval required: {reason}")
    while True:
        try:
            reply = input_fn("Type 'approve' to continue or 'reject' to stop: ").strip().lower()
        except EOFError:
            # Non-interactive stdin cannot confirm risky actions, so fail closed.
            output_fn("[GUARDRAIL] No interactive input available; treating as rejected.")
            return "rejected"

        if reply == "approve":
            return "approved"
        if reply == "reject":
            return "rejected"
        output_fn("Please enter exactly 'approve' or 'reject'.")
