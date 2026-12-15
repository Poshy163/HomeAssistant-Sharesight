"""Portable regressions for Sharesight's OAuth abort customization."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import RequestInfo
from homeassistant.config_entries import FlowType
from homeassistant.exceptions import OAuth2TokenRequestReauthError, OAuth2TokenRequestTransientError
from homeassistant.helpers import config_entry_oauth2_flow
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
from yarl import URL

from custom_components.sharesight.config_flow import SharesightConfigFlow
from custom_components.sharesight.const import DOMAIN


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, None),
        ({"portfolios": {}}, None),
        ({"portfolios": [None]}, None),
        ({"portfolios": [{"id": None}]}, None),
        ({"portfolios": []}, {}),
        ({"portfolios": [{"id": 7, "name": "Portfolio"}]}, {"7": "Portfolio (7)"}),
    ],
)
def test_portfolio_list_distinguishes_invalid_shapes_from_an_empty_account(
    monkeypatch, payload, expected
):
    from custom_components.sharesight import config_flow

    flow = SharesightConfigFlow()
    flow.hass = object()
    monkeypatch.setattr(config_flow, "async_get_clientsession", Mock())
    monkeypatch.setattr(config_flow, "SharesightAPI", Mock())
    monkeypatch.setattr(
        config_flow, "async_request", AsyncMock(return_value=SimpleNamespace(data=payload))
    )
    assert asyncio.run(flow._fetch_portfolios("test")) == expected


@pytest.mark.parametrize(
    ("reason", "translation_domain", "expected_domain"),
    [
        ("oauth_unauthorized", None, DOMAIN),
        ("oauth_unauthorized", "homeassistant", "homeassistant"),
        ("oauth_failed", None, None),
        ("oauth_timeout", None, None),
        ("wrong_account", None, None),
    ],
)
def test_oauth_abort_preserves_the_translation_owner_and_flow_context(
    monkeypatch, reason, translation_domain, expected_domain
) -> None:
    """Only Sharesight's account mismatch guidance overrides the core default."""
    result = {"reason": reason}
    core_abort = Mock(return_value=result)
    monkeypatch.setattr(
        config_entry_oauth2_flow.AbstractOAuth2FlowHandler, "async_abort", core_abort
    )
    flow = SharesightConfigFlow()
    placeholders = {"error": "test error"}
    next_flow = (FlowType.CONFIG_FLOW, "next-flow-id")

    assert (
        flow.async_abort(
            reason=reason,
            description_placeholders=placeholders,
            translation_domain=translation_domain,
            next_flow=next_flow,
        )
        is result
    )

    core_abort.assert_called_once_with(
        reason=reason,
        description_placeholders=placeholders,
        translation_domain=expected_domain,
        next_flow=next_flow,
    )


@pytest.mark.parametrize(
    ("error_type", "status", "reason", "translation_domain"),
    [
        (OAuth2TokenRequestReauthError, 401, "oauth_unauthorized", DOMAIN),
        (OAuth2TokenRequestTransientError, 503, "oauth_failed", "homeassistant"),
    ],
    ids=["credential-rejected", "temporary-service-failure"],
)
def test_core_oauth_exception_selects_the_matching_guidance(
    error_type, status, reason, translation_domain
) -> None:
    """Use real core failures to distinguish bad credentials from server outages."""
    url = URL("https://api.sharesight.com/oauth2/token")
    error = error_type(
        domain=DOMAIN,
        request_info=RequestInfo(url, "POST", CIMultiDictProxy(CIMultiDict()), url),
        status=status,
    )
    flow = SharesightConfigFlow()
    flow.handler = DOMAIN
    flow.flow_id = "oauth-test-flow"
    flow.flow_impl = SimpleNamespace(async_resolve_external_data=AsyncMock(side_effect=error))

    result = asyncio.run(flow.async_step_creation())

    assert result["reason"] == reason
    assert result["translation_domain"] == translation_domain
