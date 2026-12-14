"""Integration tests for agent.py loop, mock mode, retries, and sample docs."""

import json
from pathlib import Path
from typing import Any

import pytest

from agent import MockModelClient, ModelToolCall, ModelTurnResponse, main, run_agent

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "samples"


class ScriptedClient:
    """Helper model client that replays a fixed list of ModelTurnResponse objects."""

    def __init__(self, turns: list[ModelTurnResponse]) -> None:
        self._turns = list(turns)
        self.received_inputs: list[Any] = []

    def create_turn(
        self,
        turn_input: Any,
        previous_interaction_id: str | None = None,
    ) -> ModelTurnResponse:
        self.received_inputs.append(turn_input)
        return self._turns.pop(0)


def test_mock_mode_normal_sample(tmp_path: Path) -> None:
    doc = (SAMPLES_DIR / "01_normal_campaign.txt").read_text(encoding="utf-8")
    trace_file = tmp_path / "trace.jsonl"

    result = run_agent(
        document_text=doc,
        model_client=MockModelClient(),
        trace_path=trace_file,
    )

    assert result.status == "completed"
    assert result.steps_taken == 4
    assert "CLEAR - No policy issues found." in result.output
    assert "6,500.00 USD" in result.output

    lines = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()]
    assert [entry["tool_name"] for entry in lines] == [
        "extract_fields",
        "check_policy",
        "draft_summary",
        None,
    ]


def test_mock_mode_high_value_sample_approved_and_rejected(tmp_path: Path) -> None:
    doc = (SAMPLES_DIR / "02_high_value_contract.txt").read_text(encoding="utf-8")

    approved_trace = tmp_path / "approved.jsonl"
    approved = run_agent(
        document_text=doc,
        model_client=MockModelClient(),
        trace_path=approved_trace,
        approval_fn=lambda _: "approved",
    )
    assert approved.status == "completed"
    assert "APPROVAL REQUIRED" in approved.output
    assert "24,500.00 USD" in approved.output

    approved_entries = [
        json.loads(line) for line in approved_trace.read_text(encoding="utf-8").splitlines()
    ]
    assert approved_entries[2]["approval_result"] == "approved"

    rejected_trace = tmp_path / "rejected.jsonl"
    rejected = run_agent(
        document_text=doc,
        model_client=MockModelClient(),
        trace_path=rejected_trace,
        approval_fn=lambda _: "rejected",
    )
    assert rejected.status == "rejected"
    assert "rejected by user" in rejected.output

    rejected_entries = [
        json.loads(line) for line in rejected_trace.read_text(encoding="utf-8").splitlines()
    ]
    assert rejected_entries[-1]["approval_result"] == "rejected"


@pytest.mark.parametrize(
    ("filename", "expected_snippet"),
    [
        ("03_missing_amount.txt", "Missing monetary amount."),
        ("04_ambiguous_date.txt", "Missing or ambiguous start_date"),
        ("05_end_before_start.txt", "is before start_date"),
        ("06_boundary_exact_10k.txt", "CLEAR - No policy issues found."),
        ("07_missing_end_date.txt", "Missing or ambiguous end_date"),
    ],
)
def test_mock_mode_edge_case_samples(
    tmp_path: Path, filename: str, expected_snippet: str
) -> None:
    doc = (SAMPLES_DIR / filename).read_text(encoding="utf-8")
    result = run_agent(
        document_text=doc,
        model_client=MockModelClient(),
        trace_path=tmp_path / "trace.jsonl",
    )
    assert result.status == "completed"
    assert expected_snippet in result.output


def test_agent_retries_validation_error_and_recovers(tmp_path: Path) -> None:
    client = ScriptedClient(
        turns=[
            # Turn 1: invalid date string triggers validation error returned to model.
            ModelTurnResponse(
                interaction_id="t1",
                tool_calls=[
                    ModelToolCall(
                        id="c1",
                        name="check_policy",
                        arguments={
                            "fields": {
                                "parties": ["Acme"],
                                "amount": 5000,
                                "currency": "USD",
                                "start_date": "Q2 2026",
                                "end_date": "2026-06-30",
                            }
                        },
                    )
                ],
            ),
            # Turn 2: corrected arguments succeed.
            ModelTurnResponse(
                interaction_id="t2",
                tool_calls=[
                    ModelToolCall(
                        id="c2",
                        name="check_policy",
                        arguments={
                            "fields": {
                                "parties": ["Acme"],
                                "amount": 5000,
                                "currency": "USD",
                                "start_date": None,
                                "end_date": "2026-06-30",
                            }
                        },
                    )
                ],
            ),
            ModelTurnResponse(interaction_id="t3", tool_calls=[], output_text="Done."),
        ]
    )

    trace_file = tmp_path / "retry_trace.jsonl"
    result = run_agent("Sample doc", model_client=client, trace_path=trace_file)

    assert result.status == "completed"
    assert result.output == "Done."
    # Confirm the validation error message was sent back to the model on turn 2.
    second_input = client.received_inputs[1]
    assert "Validation failed for 'check_policy'" in second_input[0]["result"][0]["text"]


def test_agent_stops_after_exceeding_two_validation_retries(tmp_path: Path) -> None:
    bad_turn = ModelTurnResponse(
        interaction_id="bad",
        tool_calls=[ModelToolCall(id="c", name="extract_fields", arguments={"text": ""})],
    )
    client = ScriptedClient(turns=[bad_turn, bad_turn, bad_turn])
    result = run_agent("Doc", model_client=client, trace_path=tmp_path / "trace.jsonl")

    assert result.status == "validation_failed"
    assert "failed validation after 2 retries" in result.output


def test_agent_stops_at_max_steps(tmp_path: Path) -> None:
    loop_turn = ModelTurnResponse(
        interaction_id="loop",
        tool_calls=[ModelToolCall(id="c", name="extract_fields", arguments={"text": "Hi"})],
    )
    client = ScriptedClient(turns=[loop_turn, loop_turn, loop_turn])
    result = run_agent(
        "Doc",
        model_client=client,
        max_steps=2,
        trace_path=tmp_path / "trace.jsonl",
    )

    assert result.status == "max_steps_reached"
    assert result.steps_taken == 2


def test_cli_mock_flag_and_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    trace_file = tmp_path / "cli_trace.jsonl"
    sample = SAMPLES_DIR / "01_normal_campaign.txt"

    exit_code = main([str(sample), "--mock", "--trace-path", str(trace_file)])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "[MOCK MODE]" in captured.out
    assert "[completed]" in captured.out

    monkeypatch.setenv("DOCFLOW_MOCK_LLM", "true")
    exit_code_env = main([str(sample), "--trace-path", str(trace_file)])
    assert exit_code_env == 0
