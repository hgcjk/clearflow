from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from clearflow.services.reconciliation import StatementParseError, _csv_safe, parse_camt053

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "samples"
NS = "urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"


def _entry(
    *,
    e2e: str = "E2E-1",
    amount: str | None = "10.00",
    currency: str = "EUR",
    indicator: str = "CRDT",
    value_date: str = "<ValDt><Dt>2026-01-01</Dt></ValDt>",
    booking_date: str = "",
    extra_tx: str = "",
    details: str | None = None,
    ntry_extra: str = "",
) -> str:
    amount_xml = f'<Amt Ccy="{currency}">{amount}</Amt>' if amount is not None else ""
    details_xml = (
        details
        if details is not None
        else (
            "<NtryDtls><TxDtls><Refs>"
            f"<EndToEndId>{e2e}</EndToEndId>"
            f"</Refs>{extra_tx}</TxDtls></NtryDtls>"
        )
    )
    return (
        "<Ntry>"
        f"{amount_xml}"
        f"<CdtDbtInd>{indicator}</CdtDbtInd>"
        "<Sts><Cd>BOOK</Cd></Sts>"
        f"{booking_date}{value_date}"
        f"{ntry_extra}{details_xml}"
        "</Ntry>"
    )


def _statement(
    entries: str = "",
    *,
    statement_id: str = "STMT-UNIT-1",
    iban: str = "DE89370400440532013000",
    account_extra: str = "<Ccy>EUR</Ccy>",
    extra: str = "",
) -> str:
    return (
        f"<Id>{statement_id}</Id>"
        "<CreDtTm>2026-01-01T18:00:00Z</CreDtTm>"
        f"<Acct><Id><IBAN>{iban}</IBAN></Id>{account_extra}</Acct>"
        f"{extra}{entries}"
    )


def _document(statement_inner: str) -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<Document xmlns="{NS}"><BkToCstmrStmt><Stmt>{statement_inner}</Stmt>'
        "</BkToCstmrStmt></Document>"
    )


def test_parse_clean_sample_has_real_camt053_fields() -> None:
    statement = parse_camt053((SAMPLES / "camt053_clean.xml").read_bytes())
    assert statement.statement_id == "STMT-CLEAN-2026-01-15"
    assert statement.account_iban == "DE89370400440532013000"
    assert statement.currency == "EUR"
    assert statement.created_at == datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
    assert statement.period_start == datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    assert statement.period_end == datetime(2026, 1, 15, 23, 59, 59, tzinfo=UTC)
    assert len(statement.transactions) == 2
    first, second = statement.transactions
    assert first.index == 1
    assert first.end_to_end_id == "E2E-CLEAN-0001"
    assert first.amount == Decimal("1000.0000")
    assert first.currency == "EUR"
    assert first.direction == "credit"
    assert first.value_date == datetime(2026, 1, 15, tzinfo=UTC)
    assert first.booking_date == datetime(2026, 1, 15, tzinfo=UTC)
    assert first.entry_ref == "NTRY-CLEAN-0001"
    assert first.counterparty_name == "Northwind Components GmbH"
    assert first.counterparty_iban == "DE44500105175407324931"
    assert second.direction == "debit"
    assert second.amount == Decimal("250.5000")
    assert second.counterparty_name == "Northwind Components GmbH"


def test_parse_discrepancy_and_missing_duplicate_samples() -> None:
    discrepancies = parse_camt053((SAMPLES / "camt053_discrepancies.xml").read_text(encoding="utf-8"))
    assert discrepancies.statement_id == "STMT-DIFF-2026-01-16"
    assert [tx.end_to_end_id for tx in discrepancies.transactions] == [
        "E2E-MATCH-0001",
        "E2E-AMT-0002",
        "E2E-CUR-0003",
        "E2E-MISSING-0004",
        "E2E-DUP-0005",
        "E2E-DUP-0005",
    ]
    assert discrepancies.transactions[2].currency == "USD"
    assert discrepancies.transactions[3].direction == "debit"
    assert discrepancies.transactions[3].counterparty_name == "Rhein Logistics AG"

    missing_duplicates = parse_camt053((SAMPLES / "camt053_missing_duplicates.xml").read_bytes())
    assert missing_duplicates.statement_id == "STMT-MISSING-DUP-2026-01-17"
    assert len(missing_duplicates.transactions) == 3
    assert missing_duplicates.period_start is not None
    assert missing_duplicates.period_end is not None


def test_parse_minimal_valid_statement_without_entries() -> None:
    statement = parse_camt053(_document(_statement()))
    assert statement.statement_id == "STMT-UNIT-1"
    assert statement.transactions == ()
    assert statement.currency == "EUR"
    assert statement.period_start is None


def test_parse_entry_with_duplicate_same_end_to_end_id_within_ntry() -> None:
    details = (
        "<NtryDtls><TxDtls><Refs><EndToEndId>E2E-SAME</EndToEndId></Refs></TxDtls></NtryDtls>"
        "<NtryDtls><TxDtls><Refs><EndToEndId>E2E-SAME</EndToEndId></Refs></TxDtls></NtryDtls>"
    )
    statement = parse_camt053(_document(_statement(_entry(details=details))))
    assert len(statement.transactions) == 1
    assert statement.transactions[0].end_to_end_id == "E2E-SAME"


def test_parse_entry_falls_back_to_booking_date_and_accepts_datetime_value_date() -> None:
    entry = _entry(
        value_date="<ValDt><DtTm>2026-01-02T12:30:00+02:00</DtTm></ValDt>",
        booking_date="<BookgDt><Dt>2026-01-02</Dt></BookgDt>",
    )
    statement = parse_camt053(_document(_statement(entry)))
    tx = statement.transactions[0]
    assert tx.value_date == datetime(2026, 1, 2, 10, 30, tzinfo=UTC)
    assert tx.booking_date == datetime(2026, 1, 2, tzinfo=UTC)

    fallback_entry = _entry(value_date="", booking_date="<BookgDt><Dt>2026-01-03</Dt></BookgDt>")
    fallback = parse_camt053(_document(_statement(fallback_entry)))
    assert fallback.transactions[0].value_date == datetime(2026, 1, 3, tzinfo=UTC)


def test_parse_rejects_missing_or_invalid_entry_fields() -> None:
    with pytest.raises(StatementParseError, match="exactly one distinct EndToEndId"):
        parse_camt053(
            _document(
                _statement(
                    _entry(
                        details="<NtryDtls><TxDtls><Refs><TxId>NO-E2E</TxId></Refs></TxDtls></NtryDtls>"
                    )
                )
            )
        )
    two_refs = (
        "<NtryDtls><TxDtls><Refs><EndToEndId>A</EndToEndId></Refs></TxDtls></NtryDtls>"
        "<NtryDtls><TxDtls><Refs><EndToEndId>B</EndToEndId></Refs></TxDtls></NtryDtls>"
    )
    with pytest.raises(StatementParseError, match="exactly one distinct EndToEndId"):
        parse_camt053(_document(_statement(_entry(details=two_refs))))
    with pytest.raises(StatementParseError, match="CdtDbtInd"):
        parse_camt053(_document(_statement(_entry(indicator="BOTH"))))
    with pytest.raises(StatementParseError, match="Missing required amount"):
        parse_camt053(_document(_statement(_entry(amount=None))))
    with pytest.raises(StatementParseError, match="Invalid or missing currency"):
        parse_camt053(_document(_statement(_entry(currency="EURO"))))
    for bad_amount in ("-1.00", "0", "1e999999", "not-a-number"):
        with pytest.raises(StatementParseError):
            parse_camt053(_document(_statement(_entry(amount=bad_amount))))
    with pytest.raises(StatementParseError, match="ValDt and BookgDt"):
        parse_camt053(_document(_statement(_entry(value_date=""))))
    with pytest.raises(StatementParseError, match="Invalid ISO date"):
        parse_camt053(_document(_statement(_entry(value_date="<ValDt><Dt>not-a-date</Dt></ValDt>"))))


def test_parse_rejects_invalid_statement_structure() -> None:
    with pytest.raises(StatementParseError, match="empty"):
        parse_camt053(b"   ")
    with pytest.raises(StatementParseError, match="Malformed XML"):
        parse_camt053("<Document>")
    with pytest.raises(StatementParseError, match="Root element"):
        parse_camt053("<Other/>")
    with pytest.raises(StatementParseError, match="BkToCstmrStmt"):
        parse_camt053(f'<Document xmlns="{NS}"/>')
    valid_statement = _statement()
    two_statements = (
        f'<Document xmlns="{NS}"><BkToCstmrStmt>'
        f"<Stmt>{valid_statement}</Stmt><Stmt>{valid_statement}</Stmt>"
        "</BkToCstmrStmt></Document>"
    )
    with pytest.raises(StatementParseError, match="exactly one Stmt"):
        parse_camt053(two_statements)
    with pytest.raises(StatementParseError, match="Missing Stmt/Id"):
        parse_camt053(_document(_statement(statement_id="")))
    with pytest.raises(StatementParseError, match="Missing Stmt/Acct/Id/IBAN"):
        parse_camt053(_document(_statement(iban="")))
    with pytest.raises(StatementParseError, match="Invalid statement account IBAN"):
        parse_camt053(_document(_statement(iban="NOT-AN-IBAN")))
    with pytest.raises(StatementParseError, match="Invalid statement account currency"):
        parse_camt053(_document(_statement(account_extra="<Ccy>EURO</Ccy>")))
    with pytest.raises(StatementParseError, match="Missing required date field: Stmt/CreDtTm"):
        parse_camt053(
            _document(
                '<Id>STMT-NODATE</Id><Acct><Id><IBAN>DE89370400440532013000</IBAN></Id></Acct>'
            )
        )


@pytest.mark.parametrize(
    "payload",
    [
        '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Document/>',
        '<!DOCTYPE Document><Document/>',
        '<!ENTITY xxe "boom"><Document/>',
    ],
)
def test_parse_rejects_dtd_and_entity_declarations(payload: str) -> None:
    with pytest.raises(StatementParseError, match="DTD and ENTITY"):
        parse_camt053(payload)


def test_parse_enforces_maximum_size() -> None:
    payload = _document(_statement()).encode()
    with pytest.raises(StatementParseError, match="size limit"):
        parse_camt053(payload, max_bytes=len(payload) - 1)


def test_csv_safe_prefixes_spreadsheet_formula_triggers() -> None:
    assert _csv_safe(None) == ""
    assert _csv_safe("=CMD()") == "'=CMD()"
    assert _csv_safe("+SUM(A1)") == "'+SUM(A1)"
    assert _csv_safe("-1") == "'-1"
    assert _csv_safe("@import") == "'@import"
    assert _csv_safe("\tvalue") == "'\tvalue"
    assert _csv_safe("\rvalue") == "'\rvalue"
    assert _csv_safe("normal") == "normal"
