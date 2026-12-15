"""Normalize Sharesight's on-demand report and reference data."""

from __future__ import annotations

from datetime import date, timedelta
import math
from typing import Any

from .api import Endpoint
from .const import (
    CONF_ENABLE_BROKER_ALLOCATION,
    CONF_ENABLE_INDEX_COMPARISON,
    SLOW_PERIOD_REFRESH_EVERY,
)


def portfolio_groups(response: Any, portfolio_id: str | int) -> dict:
    """Expose only custom group IDs and names assigned to the selected portfolio."""
    if isinstance(response, dict) and "error" in response:
        return response
    rows = response.get("groups") if isinstance(response, dict) else None
    if not isinstance(rows, list):
        return {"error": "Sharesight returned an invalid groups response"}
    groups = []
    for row in rows:
        if not isinstance(row, dict):
            return {"error": "Sharesight returned an invalid group"}
        custom = str(row.get("custom")).lower()
        if custom not in {"true", "false"}:
            return {"error": "Sharesight omitted the group classification"}
        if custom == "false":
            continue
        portfolios = row.get("portfolio_ids")
        if not isinstance(portfolios, list):
            return {"error": "Sharesight omitted custom group portfolio membership"}
        if any(str(member) == str(portfolio_id) for member in portfolios):
            if row.get("id") is None or not isinstance(row.get("name"), str):
                return {"error": "Sharesight returned an invalid custom group"}
            groups.append({"id": row["id"], "name": row["name"]})
    return {"groups": groups}


def performance_index(response: Any) -> dict:
    """Normalize the documented wrapper and bare example to aligned index lines."""
    if isinstance(response, dict) and "error" in response:
        return response
    chart = (
        response.get("performance_index_chart", response) if isinstance(response, dict) else None
    )
    dates = chart.get("dates") if isinstance(chart, dict) else None
    lines = chart.get("lines") if isinstance(chart, dict) else None
    if not isinstance(dates, list) or not isinstance(lines, list):
        return {"error": "Sharesight returned an invalid performance index chart"}
    try:
        for day in dates:
            date.fromisoformat(day)
    except TypeError, ValueError:
        return {"error": "Sharesight returned an invalid performance index date"}
    normalized = []
    for line in lines:
        values = line.get("values") if isinstance(line, dict) else None
        if not isinstance(values, list) or len(values) != len(dates):
            return {"error": "Sharesight returned misaligned performance index data"}
        if any(
            value is not None
            and not (type(value) is int or (type(value) is float and math.isfinite(value)))
            for value in values
        ):
            return {"error": "Sharesight returned an invalid performance index value"}
        label = line.get("label")
        line_type = line.get("line_type") or line.get("type")
        if not isinstance(label, str) or not isinstance(line_type, str):
            return {"error": "Sharesight omitted a performance index line label or type"}
        normalized.append({"label": label, "line_type": line_type, "values": values})
    return {**chart, "dates": dates, "lines": normalized}


def investment_maturities(response: Any, portfolio_id: str | int) -> dict:
    """Read known maturity dates from this portfolio's custom investments."""
    if isinstance(response, dict) and "error" in response:
        return response
    rows = response.get("custom_investments") if isinstance(response, dict) else None
    if not isinstance(rows, list):
        return {"error": "Sharesight returned an invalid custom investments response"}
    maturities = []
    for row in rows:
        if not isinstance(row, dict):
            return {"error": "Sharesight returned an invalid custom investment"}
        portfolio = row.get("portfolio")
        if not isinstance(portfolio, dict) or portfolio.get("id") is None:
            return {"error": "Sharesight omitted the custom investment portfolio"}
        if str(portfolio["id"]) != str(portfolio_id):
            continue
        raw = row.get("maturity_date")
        if raw in (None, ""):
            continue
        try:
            day = date.fromisoformat(raw).isoformat()
        except ValueError, TypeError:
            return {"error": "Sharesight returned an invalid maturity date"}
        if row.get("id") is None:
            return {"error": "Sharesight omitted a maturing investment's ID"}
        maturities.append(
            {
                "id": row["id"],
                "name": row.get("name"),
                "code": row.get("code"),
                "maturity_date": day,
            }
        )
    maturities.sort(key=lambda row: (row["maturity_date"], str(row["id"])))
    return {"maturities": maturities}


def optional_endpoints(entry: Any, portfolio_id: str | int, today: date) -> list[Endpoint]:
    """Only request the extra grouping when the user opted in."""
    if not entry.options.get(CONF_ENABLE_BROKER_ALLOCATION, False):
        return []
    return [
        Endpoint(
            "v3",
            f"portfolios/{portfolio_id}/performance",
            {"grouping": "broker", "include_limited": "true", "end_date": today.isoformat()},
            "broker_report",
            heavy=True,
            refresh_every=SLOW_PERIOD_REFRESH_EVERY,
        )
    ]


def comparison_endpoint(
    entry: Any, portfolio_id: str | int, today: date, benchmark: Any
) -> Endpoint | None:
    """Sharesight supplies a benchmark line only on the ungrouped chart."""
    if not entry.options.get(CONF_ENABLE_INDEX_COMPARISON, False):
        return None
    instrument = benchmark.get("instrument") if isinstance(benchmark, dict) else None
    if not isinstance(instrument, dict):
        return None
    code, market = instrument.get("code"), instrument.get("market_code")
    if not all(isinstance(item, str) and item.strip() for item in (code, market)):
        return None
    return Endpoint(
        "v3",
        f"portfolios/{portfolio_id}/performance_index_chart",
        {
            "start_date": (today - timedelta(days=29)).isoformat(),
            "end_date": today.isoformat(),
            "benchmark_code": f"{code}.{market}",
            "grouping": "ungrouped",
        },
        "comparison_chart",
        heavy=True,
        refresh_every=SLOW_PERIOD_REFRESH_EVERY,
    )


def _number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _broker_rows(source: Any, portfolio_id: str | int, today: date) -> list[dict] | None:
    """Never relabel the default market grouping as brokers if a server ignores grouping."""
    if not isinstance(source, dict):
        return None
    report = source.get("report", source)
    if (
        not isinstance(report, dict)
        or report.get("grouping") != "broker"
        or str(report.get("portfolio_id", portfolio_id)) != str(portfolio_id)
        or report.get("end_date", today.isoformat()) != today.isoformat()
        or not isinstance(report.get("sub_totals"), list)
    ):
        return None
    total = _number(report.get("value"))
    rows = []
    seen = set()
    for row in report["sub_totals"]:
        if not isinstance(row, dict):
            return None
        name = row.get("group_name")
        identifier = row.get("group_id")
        if not isinstance(name, str) or not name.strip() or type(identifier) not in (int, str):
            return None
        key = str(identifier)
        if not key.strip() or key in seen:
            return None
        seen.add(key)
        value = _number(row.get("value"))
        weight = round(100 * value / total, 4) if total and value is not None else None
        rows.append({"id": key, "name": name, "value": value, "weight_percent": _number(weight)})
    return rows


def _index_values(source: Any, portfolio_id: str | int, today: date) -> dict | None:
    """Use one matching date for both lines. Never subtract two different closes."""
    chart = performance_index(source)
    if (
        "error" in chart
        or str(chart.get("portfolio_id", portfolio_id)) != str(portfolio_id)
        or chart.get("end_date", today.isoformat()) != today.isoformat()
    ):
        return None
    series = {}
    for line in chart["lines"]:
        key = line["line_type"].upper()
        if key in ("PORTFOLIO", "BENCHMARK"):
            if key in series:
                return None
            series[key] = line["values"]
    if len(series) != 2:
        return None
    dates = chart["dates"]
    if dates != sorted(set(dates)):
        return None
    for i in reversed(range(len(dates))):
        day = date.fromisoformat(dates[i])
        if not today - timedelta(days=29) <= day <= today:
            continue
        portfolio = _number(series["PORTFOLIO"][i])
        benchmark = _number(series["BENCHMARK"][i])
        if portfolio is not None and benchmark is not None:
            return {
                "portfolio_index": portfolio,
                "benchmark_index": benchmark,
                "index_difference": _number(round(portfolio - benchmark, 4)),
                "date": day.isoformat(),
            }
    return None


def add_optional_reports(combined: dict[str, Any], portfolio_id: str | int, today: date) -> None:
    """Expose only date- and portfolio-matched results to optional entities."""
    combined.pop("broker_allocation", None)
    combined.pop("index_comparison", None)
    if (rows := _broker_rows(combined.get("broker_report"), portfolio_id, today)) is not None:
        combined["broker_allocation"] = rows
    if (values := _index_values(combined.get("comparison_chart"), portfolio_id, today)) is not None:
        combined["index_comparison"] = values


def coupon_rates(response: Any) -> list[dict] | None:
    """Validate an entire fixed-interest schedule, retaining legitimate zero rates."""
    rows = response.get("coupon_rates") if isinstance(response, dict) else None
    if not isinstance(rows, list) or "error" in response:
        return None
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        try:
            effective = date.fromisoformat(row.get("date"))
        except TypeError, ValueError:
            return None
        rate = _number(row.get("interest_rate"))
        if rate is None:
            return None
        result.append({"date": effective.isoformat(), "interest_rate": rate})
    return sorted(result, key=lambda item: item["date"])
