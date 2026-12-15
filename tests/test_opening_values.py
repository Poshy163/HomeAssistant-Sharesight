"""A screened historical close is safer than deriving one from a return."""

from datetime import date

import pytest

from custom_components.sharesight.opening_values import _closing_value, _targets

TODAY = date(2026, 12, 15)
REPORT = {
    "portfolio_id": 101,
    "currency": {"code": "AUD"},
    "include_sales": True,
    "start_date": TODAY.isoformat(),
    "end_date": TODAY.isoformat(),
}
BALANCE = {
    "portfolio_id": 101,
    "balance_date": "2026-12-14",
    "holdings": [],
    "value": 0,
}


@pytest.mark.parametrize(
    "override",
    [
        {"portfolio_id": 102},
        {"balance_date": "2026-12-13"},
        {"value": False},
        {"value": float("nan")},
        {"value": 10**500},
        {"holdings": None},
        {"currency_code": "USD"},
        {"labels": ["filtered"]},
        {"consolidated": True},
        {"error": "not authorised"},
    ],
)
def test_unsafe_balance_not_published(override):
    assert _closing_value({**BALANCE, **override}, "101", "2026-12-14", "AUD") is None


def test_zero_and_negative_balance_are_valid():
    assert _closing_value(BALANCE, "101", "2026-12-14", "AUD") == 0
    assert (
        _closing_value(
            {"portfolio_valuation": {**BALANCE, "value": -4}}, "101", "2026-12-14", "AUD"
        )
        == -4
    )


@pytest.mark.parametrize(
    "override",
    [
        {"portfolio_id": 102},
        {"end_date": "2026-12-13"},
        {"start_value": 0},
        {"start_date": "bad"},
        {"start_date": "0001-01-01"},
        {"start_date": "2026-12-16"},
        {"include_sales": False},
        {"labels": ["filtered"]},
        {"consolidated": True},
        {"currency": {"code": "USD"}},
        {"currency": None},
    ],
)
def test_invalid_or_satisfied_window_does_not_request_valuation(override):
    assert not _targets({"one-day": {**REPORT, **override}}, TODAY, "101", "AUD")


def test_exact_close_wins_and_no_before_inception_reads():
    data = {"one-day": REPORT, "report": REPORT, "one-week": REPORT}
    assert _targets(data, TODAY, "101", "AUD") == {
        "one-day": "2026-12-14",
        "one-week": "2026-12-14",
    }
    data["portfolio_detail"] = {"inception_date": TODAY.isoformat()}
    assert not _targets(data, TODAY, "101", "AUD")
    data["portfolio_detail"] = {"consolidated": True}
    assert not _targets(data, TODAY, "101", "AUD")
    data.pop("portfolio_detail")
    data["value_series"] = {"chart": {"data": [{"timestamp": "2026-12-14", "value": 0}]}}
    assert not _targets(data, TODAY, "101", "AUD")
