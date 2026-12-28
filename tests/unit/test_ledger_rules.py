from __future__ import annotations

from decimal import Decimal

import pytest

from clearflow.core.errors import UnbalancedEntryError, UnprocessableError
from clearflow.models.enums import Currency, LineDirection
from clearflow.models.ledger import Account
from clearflow.services.ledger import (
    LineDraft,
    _system_spec,
    all_system_account_codes,
    quantize_money,
    quantize_rate,
    validate_double_entry_lines,
)


def _account(account_id: int, currency: str = "EUR", code: str | None = None) -> Account:
    return Account(
        id=account_id,
        account_code=code or f"ACC_{account_id}",
        owner_name="Test Owner",
        iban=None,
        currency=currency,
        balance=Decimal("0.0000"),
        status="active",
    )


def test_quantize_money_uses_round_half_up_and_four_places() -> None:
    assert quantize_money(Decimal("1.00505")) == Decimal("1.0051")
    assert quantize_money(Decimal("1.00004")) == Decimal("1.0000")
    assert quantize_money(Decimal("-1.00005")) == Decimal("-1.0001")
    assert quantize_money(Decimal("100")) == Decimal("100.0000")


@pytest.mark.parametrize("bad_value", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")])
def test_quantize_money_rejects_non_finite_values(bad_value: Decimal) -> None:
    with pytest.raises(UnprocessableError):
        quantize_money(bad_value)


def test_quantize_rate_uses_eight_places() -> None:
    assert quantize_rate(Decimal("1.075")) == Decimal("1.07500000")
    assert quantize_rate(Decimal("0.123456785")) == Decimal("0.12345679")
    with pytest.raises(UnprocessableError):
        quantize_rate(Decimal("NaN"))


def test_validate_double_entry_accepts_balanced_same_currency_lines() -> None:
    source = _account(1)
    destination = _account(2)
    summary = validate_double_entry_lines(
        [
            LineDraft(source, LineDirection.DEBIT, Decimal("12.50"), Currency.EUR),
            LineDraft(destination, LineDirection.CREDIT, Decimal("12.50"), Currency.EUR),
        ]
    )
    assert summary == {"EUR": {"debit": "12.5000", "credit": "12.5000"}}


def test_validate_double_entry_balances_each_currency_independently() -> None:
    source = _account(1, "EUR")
    destination = _account(2, "USD")
    clearing_eur = _account(3, "EUR", "SYS_FX_CLEARING_EUR")
    clearing_usd = _account(4, "USD", "SYS_FX_CLEARING_USD")
    pnl = _account(5, "USD", "SYS_FX_PNL_USD")
    summary = validate_double_entry_lines(
        [
            LineDraft(source, LineDirection.DEBIT, Decimal("100"), Currency.EUR),
            LineDraft(clearing_eur, LineDirection.CREDIT, Decimal("100"), Currency.EUR),
            LineDraft(clearing_usd, LineDirection.DEBIT, Decimal("108"), Currency.USD),
            LineDraft(destination, LineDirection.CREDIT, Decimal("107.50"), Currency.USD),
            LineDraft(pnl, LineDirection.CREDIT, Decimal("0.50"), Currency.USD),
        ]
    )
    assert summary["EUR"] == {"debit": "100.0000", "credit": "100.0000"}
    assert summary["USD"] == {"debit": "108.0000", "credit": "108.0000"}


def test_validate_double_entry_rejects_unbalanced_entry() -> None:
    with pytest.raises(UnbalancedEntryError, match="Unbalanced journal entry for EUR"):
        validate_double_entry_lines(
            [
                LineDraft(_account(1), LineDirection.DEBIT, Decimal("100.00"), Currency.EUR),
                LineDraft(_account(2), LineDirection.CREDIT, Decimal("99.99"), Currency.EUR),
            ]
        )


def test_validate_double_entry_rejects_one_line_and_non_positive_amounts() -> None:
    with pytest.raises(UnbalancedEntryError, match="at least two"):
        validate_double_entry_lines(
            [LineDraft(_account(1), LineDirection.DEBIT, Decimal("1"), Currency.EUR)]
        )
    with pytest.raises(UnbalancedEntryError, match="strictly positive"):
        validate_double_entry_lines(
            [
                LineDraft(_account(1), LineDirection.DEBIT, Decimal("0"), Currency.EUR),
                LineDraft(_account(2), LineDirection.CREDIT, Decimal("0"), Currency.EUR),
            ]
        )


def test_validate_double_entry_rejects_account_currency_mismatch() -> None:
    with pytest.raises(UnprocessableError, match="does not match account"):
        validate_double_entry_lines(
            [
                LineDraft(_account(1, "EUR"), LineDirection.DEBIT, Decimal("5"), Currency.USD),
                LineDraft(_account(2, "USD"), LineDirection.CREDIT, Decimal("5"), Currency.USD),
            ]
        )


def test_validate_double_entry_rejects_zero_debit_with_positive_credit() -> None:
    with pytest.raises(UnbalancedEntryError, match="Unbalanced journal entry for USD"):
        validate_double_entry_lines(
            [
                LineDraft(_account(1, "USD"), LineDirection.DEBIT, Decimal("5"), Currency.USD),
                LineDraft(_account(2, "USD"), LineDirection.DEBIT, Decimal("5"), Currency.USD),
                LineDraft(_account(3, "USD"), LineDirection.CREDIT, Decimal("10.01"), Currency.USD),
            ]
        )


def test_system_account_catalog_is_complete_and_validated() -> None:
    codes = all_system_account_codes()
    assert len(codes) == 12
    assert len(set(codes)) == 12
    assert "SYS_AML_SUSPENSE_EUR" in codes
    assert "SYS_FX_CLEARING_USD" in codes
    assert "SYS_FX_PNL_CNY" in codes
    assert "SYS_OPENING_EQUITY_EUR" in codes
    spec = _system_spec("SYS_AML_SUSPENSE_EUR")
    assert spec["currency"] == "EUR"
    assert spec["balance"] == Decimal("0.0000")
    assert spec["owner_name"] == "ClearFlow AML Suspense"
    with pytest.raises(UnprocessableError):
        _system_spec("SYS_UNKNOWN_EUR")
    with pytest.raises(UnprocessableError):
        _system_spec("SYS_FX_PNL_GBP")
