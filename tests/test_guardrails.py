"""Unit tests for guardrails.py and trace.py."""

import json
from pathlib import Path

import pytest

from guardrails import (
    DEFAULT_MAX_STEPS,
    MAX_RETRIES_PER_STEP,
    MaxStepsExceededError,
    can_retry_validation,
    check_risky_tool_call,
    check_step_limit,
    is_risky_amount,
    prompt_for_approval,
    validate_tool_args,
)
from trace import TraceStep, append_trace


def test_check_step_limit_allows_up_to_max_steps() -> None:
    check_step_limit(1, max_steps=DEFAULT_MAX_STEPS)
    check_step_limit(DEFAULT_MAX_STEPS, max_steps=DEFAULT_MAX_STEPS)


def test_check_step_limit_raises_when_exceeded() -> None:
    with pytest.raises(MaxStepsExceededError, match="maximum step limit"):
        check_step_limit(9, max_steps=8)


def test_can_retry_validation_respects_budget() -> None:
    assert can_retry_validation(0) is True
    assert can_retry_validation(1) is True
    assert can_retry_validation(MAX_RETRIES_PER_STEP) is False


def test_validate_tool_args_valid_check_policy() -> None:
    outcome = validate_tool_args(
        "check_policy",
        {
            "fields": {
                "parties": ["Acme Corp"],
                "amount": 5000,
                "currency": "USD",
                "start_date": "2026-03-01",
                "end_date": "2026-04-01",
            }
        },
    )
    assert outcome.ok is True
    assert outcome.error_message is None
    assert outcome.validated_args is not None
    assert outcome.validated_args["fields"]["amount"] == 5000.0


def test_validate_tool_args_rejects_invalid_date_and_negative_amount() -> None:
    outcome = validate_tool_args(
        "check_policy",
        {
            "fields": {
                "parties": ["Acme Corp"],
                "amount": -100,
                "currency": "USD",
                "start_date": "not-a-date",
                "end_date": "2026-04-01",
            }
        },
    )
    assert outcome.ok is False
    assert outcome.error_message is not None
    assert "Validation failed for 'check_policy'" in outcome.error_message
    assert "fields.amount" in outcome.error_message
    assert "fields.start_date" in outcome.error_message


def test_validate_tool_args_rejects_unknown_tool() -> None:
    outcome = validate_tool_args("delete_database", {"confirm": True})
    assert outcome.ok is False
    assert "Unknown tool 'delete_database'" in (outcome.error_message or "")


def test_risky_amount_and_tool_call_detection() -> None:
    assert is_risky_amount(10000.0) is False
    assert is_risky_amount(10000.01) is True
    assert is_risky_amount(None) is False

    # check_policy is read-only inspection, so it does not trigger approval by itself.
    risky_check, _ = check_risky_tool_call(
        "check_policy",
        {"fields": {"amount": 15000.0, "currency": "USD"}},
    )
    assert risky_check is False

    # draft_summary for an amount > 10,000 triggers the approval guardrail.
    risky_draft, reason = check_risky_tool_call(
        "draft_summary",
        {"fields": {"amount": 15000.0, "currency": "USD"}, "issues": []},
    )
    assert risky_draft is True
    assert reason is not None and "15,000.00 USD" in reason


def test_prompt_for_approval_accepts_approve_after_invalid_input() -> None:
    answers = iter(["maybe", "APPROVE"])
    messages: list[str] = []
    decision = prompt_for_approval(
        "Amount exceeds 10,000",
        input_fn=lambda _: next(answers),
        output_fn=messages.append,
    )
    assert decision == "approved"
    assert any("Please enter exactly 'approve' or 'reject'" in msg for msg in messages)


def test_prompt_for_approval_handles_reject_and_eof() -> None:
    assert (
        prompt_for_approval("Amount exceeds 10,000", input_fn=lambda _: "reject", output_fn=lambda _: None)
        == "rejected"
    )

    def raise_eof(_: str) -> str:
        raise EOFError

    assert (
        prompt_for_approval("Amount exceeds 10,000", input_fn=raise_eof, output_fn=lambda _: None)
        == "rejected"
    )


def test_append_trace_writes_jsonl_and_redacts_secrets(tmp_path: Path) -> None:
    trace_file = tmp_path / "runs" / "trace.jsonl"
    entry = TraceStep(
        run_id="run-123",
        step=1,
        tool_name="extract_fields",
        arguments={
            "text": "Key AIzaSyDUMMYKEY12345678901234567890",
            "api_key": "super-secret-value",
        },
        validation_result="valid",
        approval_result=None,
        latency_ms=12.4,
        token_usage={"input_tokens": 100, "output_tokens": 25, "total_tokens": 125},
    )
    append_trace(entry, trace_path=trace_file)

    lines = trace_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["run_id"] == "run-123"
    assert parsed["step"] == 1
    assert parsed["tool_name"] == "extract_fields"
    assert parsed["arguments"]["api_key"] == "[REDACTED]"
    assert "[REDACTED_API_KEY]" in parsed["arguments"]["text"]
    assert parsed["token_usage"]["total_tokens"] == 125
