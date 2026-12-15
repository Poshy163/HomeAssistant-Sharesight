"""Quote timestamp coverage on the existing stale-price entity."""

import pytest

from custom_components.sharesight.enum import ANALYTICS_SENSOR_DESCRIPTIONS

from .test_entity_regressions import _coordinator, _description, _entry, _sensor
from .test_entity_regressions import stub_device_info as stub_device_info


@pytest.mark.parametrize(
    ("stale", "coverage"),
    [(0, 100.0), (0, 50.0), (3, 75.0), (None, 0.0), (None, None)],
)
def test_stale_price_count_reports_cached_timestamp_coverage(stale, coverage, stub_device_info):
    coordinator = _coordinator()
    sensor = _sensor(
        _description(ANALYTICS_SENSOR_DESCRIPTIONS, "stale_price_count"), _entry(), coordinator
    )
    assert sensor.extra_state_attributes is None

    # A poll may reuse the same quote data. The attribute describes the actual
    # source timestamps available on this snapshot, independent of the poll time.
    coordinator.data = {
        "portfolio_analytics": {
            "stale_price_count": stale,
            "price_timestamp_coverage_percent": coverage,
        }
    }
    assert sensor.native_value == stale
    assert sensor.extra_state_attributes == {"price_timestamp_coverage_percent": coverage}
