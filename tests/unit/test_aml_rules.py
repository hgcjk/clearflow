from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from clearflow.core.config import get_settings
from clearflow.services.aml import (
    AmlRuleParameters,
    SanctionsList,
    assess_transaction,
    load_sanctions_list,
    normalize_name,
)

ROOT = Path(__file__).resolve().parents[2]
SANCTIONS_PATH = ROOT / "samples" / "sanctions_list.json"


@pytest.fixture
def sanctions() -> SanctionsList:
    return SanctionsList.from_file(SANCTIONS_PATH, fuzzy_threshold=0.86)


@pytest.fixture
def params() -> AmlRuleParameters:
    return AmlRuleParameters()


def test_normalize_name_strips_diacritics_punctuation_and_extra_spaces() -> None:
    assert normalize_name("  IVÁN   Pétrov, Jr. ") == "ivan petrov jr"
    assert normalize_name("Müller & Söhne GmbH") == "muller sohne gmbh"
    assert normalize_name("---") == ""


def test_sanctions_list_loads_seeded_sample() -> None:
    loaded = load_sanctions_list(get_settings())
    assert len(loaded.entries) == 4
    assert {"IR", "KP", "SY"}.issubset(loaded.country_codes)
    assert loaded.fuzzy_threshold == pytest.approx(0.86)


def test_sanctions_screening_matches_exact_alias_fuzzy_and_country(sanctions: SanctionsList) -> None:
    exact = sanctions.screen("IVAN PETROV", "DE44500105175407324931")
    assert exact is not None
    assert exact.reason == "name"
    assert exact.matched_name == "Ivan Petrov"
    assert exact.similarity == 1.0

    alias = sanctions.screen("Ivan V. Petrov", "DE44500105175407324931")
    assert alias is not None
    assert alias.reason == "name"

    fuzzy = sanctions.screen("Ivan Petrovv", "DE44500105175407324931")
    assert fuzzy is not None
    assert fuzzy.reason == "name"
    assert fuzzy.similarity >= 0.86

    country_only = sanctions.screen("Clean Trading GmbH", "IR820540102680020817909002")
    assert country_only is not None
    assert country_only.reason == "country"
    assert country_only.iban_country == "IR"

    both = sanctions.screen("Ivan Petrov", "IR820540102680020817909002")
    assert both is not None
    assert both.reason == "name_and_country"


def test_sanctions_screening_returns_none_for_non_matching_party(sanctions: SanctionsList) -> None:
    assert sanctions.screen("Alpine Machinery GmbH", "DE02120300000000202051") is None
    assert sanctions.screen("", "DE02120300000000202051") is None
    assert sanctions.screen("Ivan Petrov", "") is not None


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"names": "Ivan Petrov"},
        {"names": [{"name": "  "}]},
        {"names": [{"name": "Ivan", "aliases": "Ivan V"}]},
        {"names": [{"name": "Ivan"}], "country_codes": "IR"},
    ],
)
def test_sanctions_list_rejects_malformed_files(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError):
        SanctionsList.from_file(path)


def test_assess_high_value_threshold_is_strictly_greater_than(
    sanctions: SanctionsList, params: AmlRuleParameters
) -> None:
    at_limit = assess_transaction(
        amount_eur=Decimal("10000.0000"),
        recent_eur_amounts=[],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    assert not at_limit.triggered
    assert at_limit.risk_score == 0

    above_limit = assess_transaction(
        amount_eur=Decimal("10000.0001"),
        recent_eur_amounts=[],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    assert above_limit.triggered
    assert [hit.rule for hit in above_limit.hits] == ["high_value"]
    assert above_limit.risk_score == 40
    assert above_limit.hits[0].details["threshold_eur"] == "10000.0000"


def test_assess_structuring_requires_three_qualifying_transfers_and_cumulative_threshold(
    sanctions: SanctionsList, params: AmlRuleParameters
) -> None:
    before_third = assess_transaction(
        amount_eur=Decimal("9000"),
        recent_eur_amounts=[Decimal("7000"), Decimal("8000")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    # cumulative is 24,000, but only two transactions have occurred so far
    assert [hit.rule for hit in before_third.hits] == ["structuring_smurfing"]
    assert before_third.hits[0].details["qualifying_transaction_count"] == 3

    below_lower_bound = assess_transaction(
        amount_eur=Decimal("6999.99"),
        recent_eur_amounts=[Decimal("7000"), Decimal("8000")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    assert not below_lower_bound.triggered

    above_upper_bound = assess_transaction(
        amount_eur=Decimal("10000"),
        recent_eur_amounts=[Decimal("7000"), Decimal("8000")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    assert not above_upper_bound.triggered

    non_qualifying = assess_transaction(
        amount_eur=Decimal("7000"),
        recent_eur_amounts=[Decimal("100"), Decimal("200"), Decimal("7000")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=params,
        sanctions=sanctions,
    )
    assert not non_qualifying.triggered


def test_assess_structuring_respects_custom_cumulative_threshold(sanctions: SanctionsList) -> None:
    custom = AmlRuleParameters(
        structuring_lower_eur=Decimal("1000"),
        structuring_upper_eur=Decimal("2000"),
        structuring_cumulative_threshold_eur=Decimal("4000"),
        structuring_min_transactions=3,
    )
    below = assess_transaction(
        amount_eur=Decimal("1500"),
        recent_eur_amounts=[Decimal("1000"), Decimal("1500")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=custom,
        sanctions=sanctions,
    )
    assert not below.triggered  # 4,000 is not strictly greater than the threshold

    above = assess_transaction(
        amount_eur=Decimal("1600"),
        recent_eur_amounts=[Decimal("1000"), Decimal("1500")],
        counterparty_name="Alpine Machinery GmbH",
        counterparty_iban="DE02120300000000202051",
        params=custom,
        sanctions=sanctions,
    )
    assert [hit.rule for hit in above.hits] == ["structuring_smurfing"]
    assert above.hits[0].details["cumulative_amount_eur"] == "4100.0000"


def test_assess_combines_rules_and_caps_risk_score(
    sanctions: SanctionsList, params: AmlRuleParameters
) -> None:
    assessment = assess_transaction(
        amount_eur=Decimal("15000"),
        recent_eur_amounts=[Decimal("7000"), Decimal("7500"), Decimal("8000")],
        counterparty_name="Ivan Petrov",
        counterparty_iban="IR820540102680020817909002",
        params=params,
        sanctions=sanctions,
    )
    assert {hit.rule for hit in assessment.hits} == {
        "high_value",
        "structuring_smurfing",
        "sanctions_screening",
    }
    assert assessment.risk_score == 100
    sanctions_hit = next(hit for hit in assessment.hits if hit.rule == "sanctions_screening")
    assert sanctions_hit.details["match_reason"] == "name_and_country"
    assert sanctions_hit.details["program"] == "EU-SIM-2026-001"


def test_assess_sanctions_only_and_unknown_rule_details(
    sanctions: SanctionsList, params: AmlRuleParameters
) -> None:
    assessment = assess_transaction(
        amount_eur=Decimal("100"),
        recent_eur_amounts=[],
        counterparty_name="Ivan Petrov",
        counterparty_iban="DE44500105175407324931",
        params=params,
        sanctions=sanctions,
    )
    assert [hit.rule for hit in assessment.hits] == ["sanctions_screening"]
    assert assessment.risk_score == 70


def test_rule_parameters_load_from_settings() -> None:
    settings = get_settings()
    loaded = AmlRuleParameters.from_settings(settings)
    assert loaded.high_value_threshold_eur == settings.aml_high_value_threshold_eur
    assert loaded.structuring_min_transactions == settings.aml_structuring_min_transactions
    assert loaded.sanctions_fuzzy_threshold == settings.aml_sanctions_fuzzy_threshold
