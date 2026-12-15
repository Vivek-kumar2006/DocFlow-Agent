# docflow-agent

> **Early prototype (v0.1, started December 2026).**
> **Implemented:** CLI agent loop (`agent.py`) using the `google-genai` Interactions API (`gemini-4-hydrogen`), deterministic document tools (`extract_fields`, `check_policy`, `draft_summary`) with Pydantic schemas, guardrails (`MAX_STEPS=8`, up to 2 validation retries per step, `approve`/`reject` pause for amounts over 10,000), JSONL tracing (`runs/trace.jsonl`) with secret redaction, 7 sample documents, scripted `--mock` mode, and `pytest` unit/integration tests (31 passing). Live Gemini API mode is implemented in code, but not yet verified end-to-end (no API key has been run against it yet).
> **Planned:** Redis state, FastAPI service, MCP server, and an evaluation set.

A small learning prototype that reads a short business document (such as a campaign brief or contract summary), extracts key fields with deterministic Python tools, checks simple policy rules, pauses for human confirmation before high-value summaries, and logs every step to a JSONL trace. Built directly with the official Gemini Python SDK—no agent frameworks.

---

## Problem

Reviewing short business documents often requires extracting a few structured fields (parties, monetary amount, currency, start/end dates), checking whether anything is missing or violates basic rules (such as an amount over 10,000 or reversed dates), and drafting a concise approval summary. Giving an LLM free-form control without validation or approval pauses makes it easy to silently accept bad arguments or skip human sign-off on high-value items. `docflow-agent` demonstrates a minimal tool-calling loop with strict Pydantic validation, explicit step limits, a human-in-the-loop gate, and step-by-step tracing.

---

## How It Works

```text
  [Business Document (.txt or --text)]
                   |
                   v
      +-------------------------+
      |   Gemini / Mock LLM     | <--- returns tool call or final text
      |  (MAX_STEPS = 8 turns)  |
      +------------+------------+
                   |
         tool call | (or no tool call -> finish)
                   v
      +-------------------------+
      |  Pydantic Validation    | -- invalid (up to 2 retries/step) --> return error to LLM
      |  (guardrails.py)        |
      +------------+------------+
                   | valid
                   v
      +-------------------------+
      | Risk Check (amount>10k) | -- yes --> [Prompt: approve / reject]
      | before draft_summary    |                  |           |
      +------------+------------+             approve       reject --> [Stop & report]
                   |                               |
                   v <-----------------------------+
      +-------------------------+
      | Deterministic Tool      | --> append JSON line to runs/trace.jsonl
      | (tools.py)              | --> send function_result back to LLM
      +-------------------------+
```

1. **Tools ([`tools.py`](tools.py))**: Plain deterministic Python functions with Pydantic input/output models (`extract_fields`, `check_policy`, `draft_summary`). No LLM calls happen inside tools.
2. **Guardrails ([`guardrails.py`](guardrails.py))**: Enforces `DEFAULT_MAX_STEPS = 8`, validates tool arguments before execution (allowing up to `2` retries per step on validation errors), and prompts for `approve` or `reject` before `draft_summary` when `amount > 10,000`.
3. **Trace ([`trace.py`](trace.py))**: Appends one JSON line per step to `runs/trace.jsonl` (step number, tool name, redacted arguments, validation result, approval decision, latency in ms, and token usage when reported by Gemini).
4. **Agent Loop ([`agent.py`](agent.py))**: Orchestrates turns via `google-genai`'s Interactions API (`gemini-4-hydrogen`) or `MockModelClient` (`--mock` / `DOCFLOW_MOCK_LLM=true`).

---

## Setup

Requires **Python 3.11+**.

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set GEMINI_API_KEY=...
```

**macOS / Linux (bash/zsh):**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set GEMINI_API_KEY=...
```

Run the test suite (runs offline using deterministic tools and mock mode):

```bash
pytest -v
```

Run the agent in **mock mode** (no API key required):

```bash
python agent.py samples/01_normal_campaign.txt --mock
```

Run the agent with **Gemini** (requires `GEMINI_API_KEY` in `.env`):

```bash
python agent.py samples/01_normal_campaign.txt
```

---

## Example Run

Real output captured from running `agent.py` in `--mock` mode (live Gemini API output has not been captured yet because no API key has been configured):

### 1. Normal document (`samples/01_normal_campaign.txt`)

```text
> .venv\Scripts\python.exe agent.py samples/01_normal_campaign.txt --mock
[MOCK MODE] Running with scripted tool-call sequence (no API calls).

[completed] (run_id=78028e1e, steps=4)
Approval Summary
----------------
Status: CLEAR - No policy issues found.
Parties: Acme Corp, Bright Media LLC
Amount: 6,500.00 USD
Term: 2026-04-01 to 2026-06-30
Issues:
- None

Trace written to: runs\trace.jsonl
```

### 2. High-value document requiring human approval (`samples/02_high_value_contract.txt`)

```text
> "approve" | .venv\Scripts\python.exe agent.py samples/02_high_value_contract.txt --mock
[MOCK MODE] Running with scripted tool-call sequence (no API calls).

[GUARDRAIL] Human approval required: Document amount (24,500.00 USD) exceeds 10,000.
Type 'approve' to continue or 'reject' to stop: 
[completed] (run_id=bc3f711e, steps=4)
Approval Summary
----------------
Status: APPROVAL REQUIRED
Parties: Vertex Health Systems, CloudScale Advisory Inc
Amount: 24,500.00 USD
Term: 2026-05-01 to 2026-10-31
Issues:
- Amount (24,500.00 USD) exceeds 10,000 and requires human approval.

Trace written to: runs\trace.jsonl
```

Sample lines written to `runs/trace.jsonl` during the second run (`token_usage` is `null` in mock mode and populated when reported by the Gemini API):

```json
{"timestamp":"2026-12-14T05:43:20.986305+00:00","run_id":"bc3f711e","step":2,"tool_name":"check_policy","arguments":{"fields":{"parties":["Vertex Health Systems","CloudScale Advisory Inc"],"amount":24500.0,"currency":"USD","start_date":"2026-05-01","end_date":"2026-10-31"}},"validation_result":"valid","validation_error":null,"approval_result":null,"latency_ms":0.12,"token_usage":null}
{"timestamp":"2026-12-14T05:43:20.987897+00:00","run_id":"bc3f711e","step":3,"tool_name":"draft_summary","arguments":{"fields":{"parties":["Vertex Health Systems","CloudScale Advisory Inc"],"amount":24500.0,"currency":"USD","start_date":"2026-05-01","end_date":"2026-10-31"},"issues":["Amount (24,500.00 USD) exceeds 10,000 and requires human approval."]},"validation_result":"valid","validation_error":null,"approval_result":"approved","latency_ms":0.11,"token_usage":null}
```

---

## Limitations

This is an early learning prototype with several known limitations:

- **Live Gemini mode not yet verified end-to-end**: `GeminiInteractionsClient` is implemented against `google-genai` (`3.9.0`) and `gemini-4-hydrogen`, but has not yet been executed against a live `GEMINI_API_KEY`.
- **Brittle regex extraction (`extract_fields`)**: Extraction relies on labels (`Parties:`, `Budget:`, `Start Date:`, `End Date:`) or simple `between X and Y` clauses. Unstructured prose without labels often yields empty `parties` or `null` fields.
- **Single-amount assumption**: `_extract_amount_and_currency` picks the first matching currency/amount in the text. Documents with multiple line items, discounts, or milestone amounts can be misread as only the first value.
- **No currency conversion**: `check_policy` checks `amount > 10,000` on the raw number regardless of currency (for example, `10,000 INR` and `10,000 USD` are treated identically).
- **Strict date parsing**: Numeric slash dates like `03/04/2026` and vague ranges like `Q3 2026` intentionally parse as `null` rather than guessing `MM/DD` vs `DD/MM`, which causes `check_policy` to flag them as missing/ambiguous.
- **Trailing punctuation on party names**: Cleaning splits strips trailing periods (for example, `CloudScale Advisory Inc.` becomes `CloudScale Advisory Inc`).
- **Local CLI only**: No persistence across runs, no API retry/backoff for transient network errors, and interactive approval assumes terminal `stdin`.

---

## Roadmap

- **Redis state**: Persist intermediate run state and paused approval requests so runs can resume asynchronously.
- **FastAPI**: Expose document review and approval endpoints over HTTP instead of CLI-only stdin prompts.
- **MCP server**: Package `extract_fields`, `check_policy`, and `draft_summary` behind a Model Context Protocol server.
- **Evaluation set**: Add a labeled benchmark suite measuring extraction accuracy, policy recall, and live LLM tool-call reliability.
