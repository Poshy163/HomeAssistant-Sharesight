"""Config, reauth, immutable-portfolio and options flows."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
from homeassistant import config_entries
from homeassistant.components.application_credentials import (
    ClientCredential,
    async_import_client_credential,
)
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.setup import async_setup_component
import pytest
from SharesightAPI import SharesightResponse
import voluptuous as vol

from custom_components.sharesight.api import Endpoint, SharesightApiError
from custom_components.sharesight.const import (
    ACCOUNT_DEVELOPER,
    ACCOUNT_STANDARD,
    AUTHORIZATION_URL,
    CONF_ACCOUNT_TYPE,
    CONF_PORTFOLIO_ID,
    DOMAIN,
    TOKEN_URL,
)

from .conftest import CLIENT_ID, CLIENT_SECRET, PORTFOLIO_ID
from .plugin import AiohttpClientMocker, ClientSessionGenerator, MockConfigEntry

REDIRECT_URI = "https://example.com/auth/external/callback"

pytestmark = pytest.mark.usefixtures("mock_api")


async def _complete_oauth(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    result: dict[str, Any],
    account_type: str = ACCOUNT_STANDARD,
    *,
    token_status: int = 200,
) -> dict[str, Any]:
    """Drive Home Assistant's external OAuth step to completion."""
    state = config_entry_oauth2_flow._encode_jwt(
        hass,
        {"flow_id": result["flow_id"], "redirect_uri": REDIRECT_URI},
    )
    assert result["url"].startswith(AUTHORIZATION_URL[account_type])
    assert f"client_id={CLIENT_ID}" in result["url"]

    client = await hass_client_no_auth()
    response = await client.get(f"/auth/external/callback?code=abcd&state={state}")
    assert response.status == 200

    aioclient_mock.clear_requests()
    aioclient_mock.post(
        TOKEN_URL[account_type],
        status=token_status,
        json=(
            {
                "refresh_token": "mock-refresh-token",
                "access_token": "mock-access-token",
                "type": "Bearer",
                "expires_in": 1800,
            }
            if token_status == 200
            else {"error": "invalid_client" if token_status < 500 else "server_error"}
        ),
    )
    return await hass.config_entries.flow.async_configure(result["flow_id"])


@pytest.fixture(name="setup_credentials")
async def setup_credentials_fixture(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "application_credentials", {})
    await async_import_client_credential(
        hass, DOMAIN, ClientCredential(CLIENT_ID, CLIENT_SECRET), DOMAIN
    )


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_full_user_flow(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Account type, credential, OAuth, then the portfolio picker."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_account_type"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )
    assert result["type"] is FlowResultType.EXTERNAL_STEP

    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portfolio"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORTFOLIO_ID: PORTFOLIO_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == PORTFOLIO_ID
    assert result["data"][CONF_PORTFOLIO_ID] == PORTFOLIO_ID
    assert result["data"][CONF_ACCOUNT_TYPE] == ACCOUNT_STANDARD
    assert result["data"]["token"]["access_token"] == "mock-access-token"


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_portfolio_picker_uses_canonical_v2_fallback_on_version_rejection(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_api: AsyncMock,
) -> None:
    """V2 is retried only for Sharesight's explicit 406 version response."""

    async def versioned_response(endpoint: list[Any], _token: Any = None) -> SharesightResponse:
        version, path, params, _ = endpoint
        if version == "v3":
            raise SharesightApiError(
                Endpoint(version, path, params),
                status=406,
                reason="Version not supported",
            )
        return SharesightResponse(
            data={"portfolios": [{"id": PORTFOLIO_ID, "name": "Fallback Portfolio"}]},
            status=200,
            headers={},
            url="https://api.sharesight.com/api/v2/portfolios.json",
        )

    mock_api.side_effect = versioned_response
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )
    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "portfolio"
    assert [(call.args[0][0], call.args[0][1]) for call in mock_api.await_args_list] == [
        ("v3", "portfolios"),
        ("v2", "portfolios.json"),
    ]


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_portfolio_picker_does_not_fallback_for_non_version_errors(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_api: AsyncMock,
) -> None:
    """A missing portfolio surface must not be hidden by a V2 probe."""

    async def missing_response(endpoint: list[Any], _token: Any = None) -> SharesightResponse:
        version, path, params, _ = endpoint
        if version != "v3":
            pytest.fail(f"unexpected fallback request: {version}/{path}")
        raise SharesightApiError(
            Endpoint(version, path, params),
            status=404,
            reason="not found",
        )

    mock_api.side_effect = missing_response
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )
    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"
    assert [(call.args[0][0], call.args[0][1]) for call in mock_api.await_args_list] == [
        ("v3", "portfolios")
    ]


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_developer_account_uses_the_sandbox_endpoints(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """The two deployments have separate OAuth registries."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_DEVELOPER}
    )
    assert result["url"].startswith(AUTHORIZATION_URL[ACCOUNT_DEVELOPER])

    result = await _complete_oauth(
        hass,
        hass_client_no_auth,
        aioclient_mock,
        result,
        account_type=ACCOUNT_DEVELOPER,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORTFOLIO_ID: PORTFOLIO_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Developer ids are namespaced: the two deployments allocate them
    # independently and would otherwise collide.
    assert result["result"].unique_id == f"{ACCOUNT_DEVELOPER}:{PORTFOLIO_ID}"


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
@pytest.mark.parametrize(
    ("error", "reason", "translation_domain"),
    [
        (aiohttp.ClientError("connection failed"), "oauth_failed", HOMEASSISTANT_DOMAIN),
        (TimeoutError("token timeout"), "oauth_timeout", HOMEASSISTANT_DOMAIN),
    ],
    ids=["central-client-error", "central-oauth-timeout"],
)
async def test_oauth_abort_uses_the_domain_owning_its_translation(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    error: Exception,
    reason: str,
    translation_domain: str,
) -> None:
    """Core owns shared errors while Sharesight keeps its deployment guidance."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )
    with patch.object(
        config_entry_oauth2_flow.LocalOAuth2Implementation,
        "async_resolve_external_data",
        side_effect=error,
    ):
        result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert result["translation_domain"] == translation_domain


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
@pytest.mark.parametrize(
    ("token_status", "reason", "translation_domain"),
    [
        (401, "oauth_unauthorized", DOMAIN),
        (503, "oauth_failed", HOMEASSISTANT_DOMAIN),
    ],
    ids=["local-credential-rejection", "central-transient-http-failure"],
)
async def test_token_http_failure_uses_the_matching_guidance(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    token_status: int,
    reason: str,
    translation_domain: str,
) -> None:
    """Real helper exception mapping must keep account mismatch advice on 401."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )

    result = await _complete_oauth(
        hass, hass_client_no_auth, aioclient_mock, result, token_status=token_status
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert result["translation_domain"] == translation_domain


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_duplicate_portfolio_is_rejected(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD}
    )
    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORTFOLIO_ID: PORTFOLIO_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_updates_the_existing_entry(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert result["translation_domain"] == HOMEASSISTANT_DOMAIN
    assert mock_config_entry.data["token"]["access_token"] == "mock-access-token"
    # The portfolio selection survives reauthentication.
    assert mock_config_entry.data[CONF_PORTFOLIO_ID] == PORTFOLIO_ID


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_setup_failed_entry_reloads_exactly_once(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A setup-failed entry without a listener is still reloaded once."""
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    with patch.object(hass.config_entries, "async_reload") as reload_entry:
        result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)

    assert result["type"] is FlowResultType.ABORT
    reload_entry.assert_awaited_once_with(mock_config_entry.entry_id)


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials", "credential")
async def test_reauth_loaded_entry_reloads_exactly_once(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A loaded entry's token listener does not cause a competing reload."""
    mock_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    result = await mock_config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    with patch.object(hass.config_entries, "async_reload") as reload_entry:
        result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)

    assert result["type"] is FlowResultType.ABORT
    reload_entry.assert_awaited_once_with(mock_config_entry.entry_id)


@pytest.mark.usefixtures("current_request_with_host", "setup_credentials")
async def test_reauth_with_the_wrong_account_is_refused(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    token: dict[str, Any],
) -> None:
    """A second Sharesight login cannot see this portfolio, so refuse it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        unique_id="999999",
        data={
            "auth_implementation": DOMAIN,
            CONF_PORTFOLIO_ID: "999999",
            CONF_ACCOUNT_TYPE: ACCOUNT_STANDARD,
            "token": token,
        },
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await _complete_oauth(hass, hass_client_no_auth, aioclient_mock, result)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"


async def test_immutable_portfolio_does_not_offer_reconfiguration(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> None:
    mock_config_entry.add_to_hass(hass)
    await async_setup_component(hass, DOMAIN, {})
    assert not mock_config_entry.supports_reconfigure


@pytest.mark.usefixtures("setup_credentials")
async def test_options_flow(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> None:
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["data_schema"]({})["enable_holding_entities"] is False
    assert result["data_schema"]({})["enable_extended_performance"] is False
    assert result["data_schema"]({})["enable_custom_investment_maturity"] is False

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "scan_interval": 600,
            "enable_lts_backfill": False,
            "auto_remove_stale_devices": True,
            "enable_holding_entities": True,
            "enable_extended_performance": True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_config_entry.options["scan_interval"] == 600
    assert mock_config_entry.options["enable_extended_performance"] is True


@pytest.mark.usefixtures("setup_credentials")
@pytest.mark.parametrize("interval", [1, 59, 3601, 100000])
async def test_options_flow_rejects_an_out_of_range_interval(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, interval: int
) -> None:
    mock_config_entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    # voluptuous rejects it before the flow can store anything.
    with pytest.raises(vol.Invalid):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "scan_interval": interval,
                "enable_lts_backfill": True,
                "auto_remove_stale_devices": False,
                "enable_holding_entities": True,
                "enable_extended_performance": False,
            },
        )
