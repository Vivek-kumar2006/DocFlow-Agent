"""Deterministic document tools and Pydantic schemas for docflow-agent."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

APPROVAL_THRESHOLD = 10_000.0

_SYMBOL_TO_CURRENCY = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
}

_MONTH_NAMES = (
    "January|February|March|April|May|June|July|August|September|October|November|December|"
    "Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
)

# Matches ISO dates (YYYY-MM-DD) or unambiguous month-name dates (e.g. "March 1, 2026" or "1 March 2026").
# Numeric slash dates like 03/04/2026 are intentionally excluded because day/month order is ambiguous.
_UNAMBIGUOUS_DATE_RE = re.compile(
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|(?:{_MONTH_NAMES})\s+\d{{1,2}},\s+\d{{4}}|\d{{1,2}}\s+(?:{_MONTH_NAMES})\s+\d{{4}})\b",
    re.IGNORECASE,
)


class ExtractFieldsInput(BaseModel):
    """Input schema for extract_fields."""

    text: str = Field(..., min_length=1, description="Raw text of the business document.")


class ExtractedFields(BaseModel):
    """Structured fields extracted from a business document."""

    parties: list[str] = Field(
        default_factory=list,
        description="Named parties or organizations involved in the document.",
    )
    amount: float | None = Field(
        default=None,
        ge=0,
        description="Monetary amount if clearly stated, otherwise null.",
    )
    currency: str | None = Field(
        default=None,
        description="3-letter currency code (e.g., USD, EUR) if known, otherwise null.",
    )
    start_date: date | None = Field(
        default=None,
        description="Start date in YYYY-MM-DD format, or null if missing or ambiguous.",
    )
    end_date: date | None = Field(
        default=None,
        description="End date in YYYY-MM-DD format, or null if missing or ambiguous.",
    )


class CheckPolicyInput(BaseModel):
    """Input schema for check_policy."""

    fields: ExtractedFields = Field(..., description="Extracted document fields to check.")


class PolicyCheckResult(BaseModel):
    """Output schema for check_policy."""

    issues: list[str] = Field(
        default_factory=list,
        description="Policy violations or missing/invalid field issues.",
    )
    requires_approval: bool = Field(
        default=False,
        description="True when the amount exceeds the approval threshold.",
    )


class DraftSummaryInput(BaseModel):
    """Input schema for draft_summary."""

    fields: ExtractedFields = Field(..., description="Extracted document fields.")
    issues: list[str] = Field(
        default_factory=list,
        description="List of issues returned by check_policy.",
    )


class DraftSummaryOutput(BaseModel):
    """Output schema for draft_summary."""

    summary: str = Field(..., description="Short human-readable approval summary.")


def _parse_unambiguous_date(raw: str) -> date | None:
    """Parse an unambiguous date string into a date object, or return None."""
    cleaned = raw.strip()
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            # Handle "Sept" which Python strptime does not accept as %b.
            normalized = re.sub(r"\bSept\b", "Sep", cleaned, flags=re.IGNORECASE)
            return datetime.strptime(normalized, fmt).date()
        except ValueError:
            continue
    return None


def _extract_parties(text: str) -> list[str]:
    """Extract party names from labeled lines or 'between X and Y' clauses."""
    parties: list[str] = []

    for line in text.splitlines():
        label_match = re.match(
            r"^\s*(?:Parties|Between|Client|Vendor|Partner|Agency|Customer|Supplier)\s*:\s*(.+)$",
            line,
            re.IGNORECASE,
        )
        if label_match:
            raw_value = label_match.group(1).strip()
            parts = re.split(r"\s*(?:,|;|\band\b|&)\s*", raw_value)
            for part in parts:
                cleaned = part.strip().rstrip(".")
                if cleaned and cleaned.lower() not in {"tbd", "n/a", "none"}:
                    parties.append(cleaned)

    if parties:
        # Preserve order while deduplicating.
        return list(dict.fromkeys(parties))

    between_match = re.search(
        r"\bbetween\s+([A-Z][A-Za-z0-9 .&-]+?)\s+and\s+([A-Z][A-Za-z0-9 .&-]+?)(?:[.,;\n]|$)",
        text,
    )
    if between_match:
        return [between_match.group(1).strip(), between_match.group(2).strip()]

    return []


def _extract_amount_and_currency(text: str) -> tuple[float | None, str | None]:
    """Extract monetary amount and currency when explicitly marked."""
    # Pattern 1: Currency symbol or code before number (e.g. "$12,500", "USD 8,000.50")
    prefix_match = re.search(
        r"(?:(USD|EUR|GBP|INR|CAD|AUD)|([$€£₹]))\s*(\d[\d,]*(?:\.\d{1,2})?)\b",
        text,
        re.IGNORECASE,
    )
    if prefix_match:
        code, symbol, num_str = prefix_match.groups()
        currency = code.upper() if code else _SYMBOL_TO_CURRENCY.get(symbol or "")
        return float(num_str.replace(",", "")), currency

    # Pattern 2: Number followed by currency code (e.g. "12,500 USD")
    suffix_match = re.search(
        r"\b(\d[\d,]*(?:\.\d{1,2})?)\s*(USD|EUR|GBP|INR|CAD|AUD)\b",
        text,
        re.IGNORECASE,
    )
    if suffix_match:
        num_str, code = suffix_match.groups()
        return float(num_str.replace(",", "")), code.upper()

    # Pattern 3: Labeled numeric amount without currency symbol/code (e.g. "Amount: 5000")
    label_match = re.search(
        r"^\s*(?:Amount|Budget|Total(?:\s+Fee)?|Fee|Value|Cost|Price)\s*:\s*(\d[\d,]*(?:\.\d{1,2})?)\s*$",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    if label_match:
        return float(label_match.group(1).replace(",", "")), None

    return None, None


def _extract_dates(text: str) -> tuple[date | None, date | None]:
    """Extract start and end dates from labeled lines or clear date pairs."""
    start_date: date | None = None
    end_date: date | None = None

    for line in text.splitlines():
        start_match = re.match(
            r"^\s*(?:Start\s*Date|Effective\s*Date|Starts?|From)\s*:\s*(.+)$",
            line,
            re.IGNORECASE,
        )
        if start_match:
            found = _UNAMBIGUOUS_DATE_RE.search(start_match.group(1))
            if found:
                start_date = _parse_unambiguous_date(found.group(0))
            continue

        end_match = re.match(
            r"^\s*(?:End\s*Date|Expiration\s*Date|Ends?|Until|Through|To)\s*:\s*(.+)$",
            line,
            re.IGNORECASE,
        )
        if end_match:
            found = _UNAMBIGUOUS_DATE_RE.search(end_match.group(1))
            if found:
                end_date = _parse_unambiguous_date(found.group(0))
            continue

        range_match = re.match(
            r"^\s*(?:Dates?|Term|Period|Duration)\s*:\s*(.+)$",
            line,
            re.IGNORECASE,
        )
        if range_match:
            matches = _UNAMBIGUOUS_DATE_RE.findall(range_match.group(1))
            if len(matches) >= 1 and start_date is None:
                start_date = _parse_unambiguous_date(matches[0])
            if len(matches) >= 2 and end_date is None:
                end_date = _parse_unambiguous_date(matches[1])

    # Fallback: if neither label matched, pick first two unambiguous dates in prose
    if start_date is None and end_date is None:
        all_dates = [
            parsed
            for raw in _UNAMBIGUOUS_DATE_RE.findall(text)
            if (parsed := _parse_unambiguous_date(raw)) is not None
        ]
        if len(all_dates) >= 2:
            start_date, end_date = all_dates[0], all_dates[1]

    return start_date, end_date


def extract_fields(text: str) -> ExtractedFields:
    """Deterministically extract parties, amount, currency, and dates from text."""
    validated = ExtractFieldsInput(text=text)
    parties = _extract_parties(validated.text)
    amount, currency = _extract_amount_and_currency(validated.text)
    start_date, end_date = _extract_dates(validated.text)
    return ExtractedFields(
        parties=parties,
        amount=amount,
        currency=currency,
        start_date=start_date,
        end_date=end_date,
    )


def check_policy(fields: ExtractedFields | dict[str, Any]) -> PolicyCheckResult:
    """Validate extracted fields against simple deterministic business rules."""
    validated = CheckPolicyInput(fields=fields)
    f = validated.fields
    issues: list[str] = []
    requires_approval = False

    if f.amount is None:
        issues.append("Missing monetary amount.")
    elif f.amount > APPROVAL_THRESHOLD:
        requires_approval = True
        currency_label = f.currency or "unknown currency"
        issues.append(
            f"Amount ({f.amount:,.2f} {currency_label}) exceeds "
            f"{APPROVAL_THRESHOLD:,.0f} and requires human approval."
        )

    if f.start_date is None:
        issues.append("Missing or ambiguous start_date (expected YYYY-MM-DD).")
    if f.end_date is None:
        issues.append("Missing or ambiguous end_date (expected YYYY-MM-DD).")

    if f.start_date is not None and f.end_date is not None and f.end_date < f.start_date:
        issues.append(
            f"end_date ({f.end_date.isoformat()}) is before "
            f"start_date ({f.start_date.isoformat()})."
        )

    return PolicyCheckResult(issues=issues, requires_approval=requires_approval)


def draft_summary(
    fields: ExtractedFields | dict[str, Any],
    issues: list[str],
) -> DraftSummaryOutput:
    """Draft a short, plain-text approval summary from extracted fields and issues."""
    validated = DraftSummaryInput(fields=fields, issues=issues)
    f = validated.fields

    parties_str = ", ".join(f.parties) if f.parties else "None detected"
    if f.amount is not None:
        amount_str = f"{f.amount:,.2f} {f.currency}".strip() if f.currency else f"{f.amount:,.2f}"
    else:
        amount_str = "Missing"

    start_str = f.start_date.isoformat() if f.start_date else "Missing"
    end_str = f.end_date.isoformat() if f.end_date else "Missing"

    if not validated.issues:
        status = "CLEAR - No policy issues found."
        issues_block = "- None"
    elif f.amount is not None and f.amount > APPROVAL_THRESHOLD:
        status = "APPROVAL REQUIRED"
        issues_block = "\n".join(f"- {issue}" for issue in validated.issues)
    else:
        status = "NEEDS REVIEW - Policy/completeness issues found."
        issues_block = "\n".join(f"- {issue}" for issue in validated.issues)

    summary = (
        f"Approval Summary\n"
        f"----------------\n"
        f"Status: {status}\n"
        f"Parties: {parties_str}\n"
        f"Amount: {amount_str}\n"
        f"Term: {start_str} to {end_str}\n"
        f"Issues:\n{issues_block}"
    )
    return DraftSummaryOutput(summary=summary)
