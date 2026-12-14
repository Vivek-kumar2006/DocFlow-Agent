"""Unit tests for tools.py."""

from datetime import date

import pytest
from pydantic import ValidationError

from tools import (
    ExtractedFields,
    check_policy,
    draft_summary,
    extract_fields,
)


def test_extract_fields_normal_document() -> None:
    doc = (
        "Campaign Brief: Q1 Launch\n"
        "Parties: Acme Corp and Bright Media LLC\n"
        "Budget: $7,500 USD\n"
        "Start Date: 2026-03-01\n"
        "End Date: 2026-05-31\n"
    )
    result = extract_fields(doc)
    assert result.parties == ["Acme Corp", "Bright Media LLC"]
    assert result.amount == 7500.0
    assert result.currency == "USD"
    assert result.start_date == date(2026, 3, 1)
    assert result.end_date == date(2026, 5, 31)


def test_extract_fields_missing_amount_and_ambiguous_date() -> None:
    doc = (
        "Client: Northwind Traders\n"
        "Vendor: Riverstone Consulting\n"
        "Budget: TBD\n"
        "Start Date: 03/04/2026\n"
        "End Date: Q3 2026\n"
    )
    result = extract_fields(doc)
    assert result.parties == ["Northwind Traders", "Riverstone Consulting"]
    assert result.amount is None
    assert result.currency is None
    assert result.start_date is None
    assert result.end_date is None


def test_extract_fields_month_name_dates_and_euro() -> None:
    doc = (
        "Agreement between Oakwood Studio and Pixel Forge.\n"
        "Total Fee: €12,000\n"
        "Term: March 1, 2026 to April 15, 2026\n"
    )
    result = extract_fields(doc)
    assert result.parties == ["Oakwood Studio", "Pixel Forge"]
    assert result.amount == 12000.0
    assert result.currency == "EUR"
    assert result.start_date == date(2026, 3, 1)
    assert result.end_date == date(2026, 4, 15)


def test_extract_fields_rejects_empty_text() -> None:
    with pytest.raises(ValidationError):
        extract_fields("")


def test_check_policy_clean_document() -> None:
    fields = ExtractedFields(
        parties=["Acme Corp", "Bright Media"],
        amount=8500.0,
        currency="USD",
        start_date=date(2026, 1, 10),
        end_date=date(2026, 2, 10),
    )
    result = check_policy(fields)
    assert result.issues == []
    assert result.requires_approval is False


def test_check_policy_over_threshold_requires_approval() -> None:
    fields = ExtractedFields(
        parties=["Acme Corp"],
        amount=10001.0,
        currency="USD",
        start_date=date(2026, 1, 10),
        end_date=date(2026, 2, 10),
    )
    result = check_policy(fields)
    assert result.requires_approval is True
    assert any("requires human approval" in issue for issue in result.issues)


def test_check_policy_exactly_10000_does_not_require_approval() -> None:
    fields = ExtractedFields(
        parties=["Acme Corp"],
        amount=10000.0,
        currency="USD",
        start_date=date(2026, 1, 10),
        end_date=date(2026, 2, 10),
    )
    result = check_policy(fields)
    assert result.requires_approval is False
    assert result.issues == []


def test_check_policy_missing_fields_and_reversed_dates() -> None:
    fields = ExtractedFields(
        parties=[],
        amount=None,
        currency=None,
        start_date=date(2026, 5, 1),
        end_date=date(2026, 4, 1),
    )
    result = check_policy(fields)
    assert any("Missing monetary amount" in issue for issue in result.issues)
    assert any("before start_date" in issue for issue in result.issues)


def test_check_policy_rejects_invalid_date_format() -> None:
    with pytest.raises(ValidationError):
        check_policy(
            {
                "parties": ["Acme"],
                "amount": 500,
                "currency": "USD",
                "start_date": "Q2 2026",
                "end_date": "2026-06-30",
            }
        )


def test_draft_summary_formats_clean_and_flagged() -> None:
    fields = ExtractedFields(
        parties=["Acme Corp", "Beta LLC"],
        amount=15000.0,
        currency="USD",
        start_date=date(2026, 3, 1),
        end_date=date(2026, 6, 1),
    )
    policy = check_policy(fields)
    out = draft_summary(fields, policy.issues)
    assert "APPROVAL REQUIRED" in out.summary
    assert "Acme Corp, Beta LLC" in out.summary
    assert "15,000.00 USD" in out.summary
    assert "2026-03-01 to 2026-06-01" in out.summary
