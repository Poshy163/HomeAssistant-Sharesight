"""Public V3 label reads preserve names, metadata and shared request controls."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from custom_components.sharesight.api import SharesightApiError

from .test_coordinator import make_coordinator
from .test_poll import StubOAuthSession


class LabelsClient:
    """Capture the real transport request without contacting Sharesight."""

    def __init__(self, response: Any, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.requests: list[tuple[str, str, dict | None]] = []

    async def get_api_request(self, request, access_token=None):
        version, path, params, _ = request
        self.requests.append((version, path, params))
        if self.error is not None:
            raise self.error
        return self.response


def labels_coordinator(response: Any, *, error: Exception | None = None):
    coordinator = make_coordinator()
    coordinator.sharesight = LabelsClient(response, error)
    coordinator.oauth_session = StubOAuthSession()
    return coordinator


def test_label_collection_preserves_documented_metadata_and_empty_success():
    response = {
        "labels": [],
        "api_transaction": {"id": 123},
        "links": {"self": "https://api.sharesight.com/api/v3/portfolios/424242/labels"},
    }
    coordinator = labels_coordinator(response)

    result = asyncio.run(coordinator.async_get_labels())

    assert result is response
    assert coordinator.sharesight.requests == [("v3", "portfolios/424242/labels", None)]
    assert len(coordinator._request_gate.request_times) == 1
    assert coordinator._fallback_routes == set()


@pytest.mark.parametrize(
    ("name", "segment"),
    [
        ("Income / Growth", "Income%20%2F%20Growth"),
        (" Growth ", "%20Growth%20"),
        ("日本株", "%E6%97%A5%E6%9C%AC%E6%A0%AA"),
        ("100%?&#", "100%25%3F%26%23"),
    ],
)
def test_single_label_names_are_encoded_as_one_segment(name, segment):
    response = {
        "label": {
            "id": 7,
            "name": name,
            "color": "Cyan",
            "holding_ids": [42],
            "portfolio_ids": [424242],
        },
        "api_transaction": {"id": 123},
    }
    coordinator = labels_coordinator(response)

    assert asyncio.run(coordinator.async_get_labels(name)) is response
    assert coordinator.sharesight.requests == [("v3", f"portfolios/424242/labels/{segment}", None)]


@pytest.mark.parametrize("consolidated", [True, False])
def test_consolidated_is_forwarded_even_when_false(consolidated):
    coordinator = labels_coordinator({"labels": [{"id": 7, "name": "Growth"}]})

    result = asyncio.run(coordinator.async_get_labels(consolidated=consolidated))

    assert result["labels"][0]["name"] == "Growth"
    assert coordinator.sharesight.requests[0][2] == {
        "consolidated": "true" if consolidated else "false"
    }


@pytest.mark.parametrize("label", ["", " \t\n", 7, False, [], {}])
def test_invalid_label_is_rejected_before_token_or_api_io(label):
    coordinator = labels_coordinator({"labels": []})

    with pytest.raises(ValueError, match="non-empty name"):
        asyncio.run(coordinator.async_get_labels(label))

    assert coordinator.oauth_session.calls == 0
    assert coordinator.sharesight.requests == []


@pytest.mark.parametrize("consolidated", ["false", 0, 1, [], {}])
def test_invalid_consolidated_is_rejected_before_token_or_api_io(consolidated):
    coordinator = labels_coordinator({"labels": []})

    with pytest.raises(ValueError, match="boolean"):
        asyncio.run(coordinator.async_get_labels(consolidated=consolidated))

    assert coordinator.oauth_session.calls == 0
    assert coordinator.sharesight.requests == []


@pytest.mark.parametrize("label", [".", ".."])
def test_navigation_segments_cannot_read_a_different_resource(label):
    coordinator = labels_coordinator({"labels": []})

    with pytest.raises(ValueError, match="path navigation segment"):
        asyncio.run(coordinator.async_get_labels(label))

    assert coordinator.oauth_session.calls == 0
    assert coordinator.sharesight.requests == []


@pytest.mark.parametrize("response", [None, [], {}, {"labels": None}, {"labels": ["Growth"]}])
def test_malformed_collection_does_not_become_an_empty_success(response):
    coordinator = labels_coordinator(response)

    result = asyncio.run(coordinator.async_get_labels())

    assert "error" in result
    assert "labels" not in result


@pytest.mark.parametrize("response", [{}, {"labels": []}, {"label": None}, {"label": "Growth"}])
def test_malformed_single_label_does_not_become_an_empty_success(response):
    coordinator = labels_coordinator(response)

    result = asyncio.run(coordinator.async_get_labels("Growth"))

    assert "error" in result
    assert "label" not in result


@pytest.mark.parametrize("status", [403, 404, 406])
def test_label_failures_are_reported_without_v2_fallback(status):
    coordinator = labels_coordinator(
        None, error=SharesightApiError(status=status, reason="Not available")
    )

    result = asyncio.run(coordinator.async_get_labels())

    assert result["status"] == status
    assert "error" in result
    assert len(coordinator.sharesight.requests) == 1
    assert coordinator.sharesight.requests[0][0] == "v3"
    assert coordinator._fallback_routes == set()


def test_shared_cooldown_blocks_label_transport():
    coordinator = labels_coordinator({"labels": []})
    coordinator._register_lockout(timedelta(seconds=60), "Test cooldown")

    result = asyncio.run(coordinator.async_get_labels())

    assert "error" in result
    assert coordinator.sharesight.requests == []
    assert len(coordinator._request_gate.request_times) == 0


def test_label_rate_limit_opens_shared_cooldown_and_blocks_next_request():
    coordinator = labels_coordinator(
        None, error=SharesightApiError(status=429, reason="Rate limit reached")
    )

    first = asyncio.run(coordinator.async_get_labels())
    second = asyncio.run(coordinator.async_get_labels())

    assert first["status"] == 429
    assert "error" in second
    assert coordinator.lockout_seconds_remaining > 0
    assert len(coordinator.sharesight.requests) == 1


def test_exhausted_shared_budget_blocks_label_transport():
    coordinator = labels_coordinator({"labels": []})
    coordinator._request_gate.observe_headers(
        {"X-MinuteRate-Limit": "360", "X-MinuteRate-Remaining": "0"}
    )

    result = asyncio.run(coordinator.async_get_labels())

    assert result["status"] == 429
    assert coordinator.sharesight.requests == []
