"""Broker grouping remains selectable and keeps the verified V3 report semantics."""

import asyncio
from pathlib import Path

from homeassistant.helpers.selector import SelectSelector
import yaml

from custom_components.sharesight import services

from .test_labels import labels_coordinator


def test_performance_grouping_picker_suggests_broker_and_allows_custom_values():
    descriptions = yaml.safe_load(Path(services.__file__).with_name("services.yaml").read_bytes())
    grouping = descriptions["generate_performance_report"]["fields"]["grouping"]
    options = grouping["selector"]["select"]
    assert "broker" in options["options"]
    picker = SelectSelector(options)
    for value in ("broker", "another_grouping"):
        data = services.GENERATE_PERFORMANCE_REPORT_SCHEMA(
            {"start_date": "2026-12-01", "end_date": "2026-12-02", "grouping": picker(value)}
        )
        assert data["grouping"] == value


def test_broker_report_uses_v3_even_with_a_cached_v2_fallback():
    report = {"grouping": "broker", "sub_totals": [{"group_name": "Example broker", "value": 30}]}
    coordinator = labels_coordinator({"report": report})
    coordinator._fallback_routes.add("v3/portfolios/424242/performance->v2")

    result = asyncio.run(
        coordinator.async_generate_performance_report("2026-12-01", "2026-12-02", grouping="broker")
    )

    assert result == report
    assert coordinator.sharesight.requests == [
        (
            "v3",
            "portfolios/424242/performance",
            {"start_date": "2026-12-01", "end_date": "2026-12-02", "grouping": "broker"},
        )
    ]
