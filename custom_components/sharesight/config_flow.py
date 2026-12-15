"""Config flow for the Sharesight integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any, override

import aiohttp
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlowResult,
    FlowType,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from SharesightAPI.SharesightAPI import SharesightAPI
import voluptuous as vol

from .api import Endpoint, SharesightApiError, async_request
from .application_credentials import account_type_context
from .const import (
    ACCOUNT_DEVELOPER,
    ACCOUNT_STANDARD,
    API_URL_BASE,
    CONF_ACCOUNT_TYPE,
    CONF_AUTO_REMOVE_STALE_DEVICES,
    CONF_ENABLE_BROKER_ALLOCATION,
    CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
    CONF_ENABLE_EXTENDED_PERFORMANCE,
    CONF_ENABLE_HOLDING_ENTITIES,
    CONF_ENABLE_INDEX_COMPARISON,
    CONF_ENABLE_LTS_BACKFILL,
    CONF_PORTFOLIO_ID,
    CONF_SCAN_INTERVAL,
    DEFAULT_ACCOUNT_TYPE,
    DEFAULT_AUTO_REMOVE_STALE_DEVICES,
    DEFAULT_ENABLE_BROKER_ALLOCATION,
    DEFAULT_ENABLE_CUSTOM_INVESTMENT_MATURITY,
    DEFAULT_ENABLE_EXTENDED_PERFORMANCE,
    DEFAULT_ENABLE_HOLDING_ENTITIES,
    DEFAULT_ENABLE_INDEX_COMPARISON,
    DEFAULT_ENABLE_LTS_BACKFILL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL_SECONDS,
    MIN_SCAN_INTERVAL_SECONDS,
    TOKEN_URL,
)

_LOGGER = logging.getLogger(__name__)


class SharesightConfigFlow(config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Handle the Sharesight config flow."""

    VERSION = 3
    MINOR_VERSION = 3
    DOMAIN = DOMAIN

    def __init__(self) -> None:
        super().__init__()
        self._oauth_data: dict[str, Any] = {}
        self._portfolios: dict[str, str] = {}  # {id_str: "name (id)"}
        self._account_type: str = DEFAULT_ACCOUNT_TYPE

    @property
    def logger(self) -> logging.Logger:
        return _LOGGER

    @callback
    @override
    def async_abort(
        self,
        *,
        reason: str,
        description_placeholders: Mapping[str, str] | None = None,
        translation_domain: str | None = None,
        next_flow: tuple[FlowType, str] | None = None,
    ) -> ConfigFlowResult:
        """Keep account-type mismatch guidance while core translates shared reasons."""
        if reason == "oauth_unauthorized" and translation_domain is None:
            translation_domain = DOMAIN
        return super().async_abort(
            reason=reason,
            description_placeholders=description_placeholders,
            translation_domain=translation_domain,
            next_flow=next_flow,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow for this handler.

        The entry is deliberately not passed in: Home Assistant assigns it to
        the flow itself, and ``OptionsFlow.config_entry`` has been a read-only
        property since 2024.11 (its setter was removed outright in 2025.12, so
        assigning it raises AttributeError and the flow 500s).
        """
        return SharesightOptionsFlow()

    async def _fetch_portfolios(self, access_token: str | None = None) -> dict[str, str] | None:
        """Fetch the portfolio list using the token just minted.

        The token is only valid on the deployment that issued it, so the list
        is implicitly scoped to ``self._account_type`` — there is nothing to
        pass in, and no way for the two to disagree.
        """
        if access_token is None:
            access_token = self._oauth_data.get("token", {}).get("access_token")
        if not access_token:
            _LOGGER.error("No access token available to fetch portfolios")
            return None

        client = SharesightAPI(
            client_id="",
            client_secret="",
            authorization_code="",
            redirect_uri="",
            token_url=TOKEN_URL[self._account_type],
            api_url_base=API_URL_BASE[self._account_type],
            use_token_file=False,
            session=async_get_clientsession(self.hass),
            raise_for_status=True,
            max_retries=0,
        )

        try:
            try:
                result = await async_request(
                    client,
                    Endpoint("v3", "portfolios"),
                    access_token,
                    30,
                )
            except SharesightApiError as err:
                # Sharesight asks consumers to try V3 first and V2 second.
                # Only an explicit version rejection proves the token is
                # otherwise valid and makes the public V2 list a safe retry.
                reason = (err.reason or "").lower()
                if err.status != 406 or "version" not in reason or "not supported" not in reason:
                    raise
                result = await async_request(
                    client,
                    Endpoint("v2", "portfolios.json"),
                    access_token,
                    30,
                )
            response = result.data
            if not isinstance(response, dict):
                return None

            portfolios_list = response.get("portfolios")
            if not isinstance(portfolios_list, list):
                return None
            # Shape only.  The full payload carries the account holder's
            # legal name, user id, tax entity type and trader status for
            # every portfolio on the account - and debug logging is on
            # exactly when a user is about to paste the log into an issue.
            _LOGGER.debug(
                "Sharesight returned %s portfolio(s)",
                len(portfolios_list),
            )
            result: dict[str, str] = {}
            for p in portfolios_list:
                if not isinstance(p, dict) or p.get("id") in (None, ""):
                    return None
                pid = str(p["id"])
                pname = p.get("name", f"Portfolio {pid}")
                result[pid] = f"{pname} ({pid})"
            return result
        except (SharesightApiError, aiohttp.ClientError, OSError, ValueError) as err:
            _LOGGER.warning("Failed to fetch portfolio list: %s", err)
            return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # Skip domain-level unique_id (which would block multiple portfolios)
        # and ask for the account type first — see async_step_pick_account_type.
        return await self.async_step_pick_account_type()

    async def async_step_pick_account_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which kind of Sharesight account is being connected.

        This must run before async_step_pick_implementation, because that is
        where the authorize URL is generated and it cannot be changed
        afterwards.  Standard and developer accounts live on separate
        deployments with separate OAuth app registries, so the credential
        picked on the next step must match the account type chosen here.
        """
        if user_input is not None:
            self._account_type = user_input[CONF_ACCOUNT_TYPE]
            return await self.async_step_pick_implementation()

        return self.async_show_form(
            step_id="pick_account_type",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT_TYPE, default=DEFAULT_ACCOUNT_TYPE): vol.In(
                        {
                            ACCOUNT_STANDARD: "Standard",
                            ACCOUNT_DEVELOPER: "Developer (sandbox)",
                        }
                    )
                }
            ),
        )

    async def async_step_pick_implementation(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the credential, with the account type published to the platform.

        Wrapped rather than entered once in async_step_pick_account_type: the
        ContextVar does not survive the form round-trip, since HA re-enters this
        step in a fresh task when the user submits the credential picker.
        """
        with account_type_context(self._account_type):
            return await super().async_step_pick_implementation(user_input)

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Handle a successful OAuth flow."""
        self._oauth_data = data

        # Reauth: keep the existing portfolio selection, but first prove the
        # new token actually belongs to an account that can see it.  Nothing
        # in the OAuth flow stops a user with two Sharesight logins from
        # authorising the wrong one, and silently accepting that token left
        # the entry "reauth_successful" while every poll 403d afterwards.
        if self.source == SOURCE_REAUTH:
            reauth_entry = self._get_reauth_entry()
            portfolio_id = str(reauth_entry.data.get(CONF_PORTFOLIO_ID, ""))
            visible = await self._fetch_portfolios()
            if visible is None:
                return self.async_abort(reason="cannot_connect")
            if portfolio_id not in visible:
                return self.async_abort(reason="wrong_account")
            # The reload helper is deprecated when an update listener exists.
            # Our listener handles options only, so update credentials here
            # and explicitly retry setup below for either entry state.
            result = self.async_update_and_abort(
                reauth_entry,
                data_updates=self._oauth_data,
            )
            # A setup-failed entry has no update listener, while a loaded
            # entry's listener deliberately ignores token-only changes. Reload
            # explicitly after updating so both states retry setup exactly once.
            await self.hass.config_entries.async_reload(reauth_entry.entry_id)
            return result

        portfolios = await self._fetch_portfolios()
        if portfolios is None:
            return self.async_abort(reason="cannot_connect")
        if not portfolios:
            return self.async_abort(reason="no_portfolios")
        self._portfolios = portfolios
        return await self.async_step_portfolio()

    async def async_step_portfolio(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            portfolio_id = str(user_input[CONF_PORTFOLIO_ID])

            # Standard keeps a bare portfolio_id so entries created before the
            # account-type picker keep their unique_id; developer is
            # namespaced, since the two deployments allocate ids independently
            # and could otherwise collide into a spurious "already configured".
            await self.async_set_unique_id(
                portfolio_id
                if self._account_type == ACCOUNT_STANDARD
                else f"{self._account_type}:{portfolio_id}"
            )
            self._abort_if_unique_id_configured()

            portfolio_name = self._portfolios.get(portfolio_id, portfolio_id)
            edge_label = " (Edge)" if self._account_type == ACCOUNT_DEVELOPER else ""
            return self.async_create_entry(
                title=f"Sharesight: {portfolio_name}{edge_label}",
                data={
                    **self._oauth_data,
                    CONF_PORTFOLIO_ID: portfolio_id,
                    CONF_ACCOUNT_TYPE: self._account_type,
                },
            )

        if self._portfolios:
            portfolio_selector: Any = vol.In(self._portfolios)
        else:
            # Most likely cause is a credential/account-type mismatch: the
            # token minted above is only valid on the deployment that issued it.
            _LOGGER.warning(
                "Could not fetch portfolio list for a Sharesight %s account — "
                "check the credential picked matches that account type. "
                "Falling back to manual entry",
                self._account_type,
            )
            portfolio_selector = str

        return self.async_show_form(
            step_id="portfolio",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PORTFOLIO_ID): portfolio_selector,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Kick off reauthentication against the entry's existing deployment."""
        reauth_entry = self._get_reauth_entry()
        # Re-auth has to target the account type the entry was created against
        # because credentials are deployment-specific.
        self._account_type = reauth_entry.data.get(CONF_ACCOUNT_TYPE, DEFAULT_ACCOUNT_TYPE)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=vol.Schema({}),
            )
        # Bounce into the OAuth implementation picker; on success
        # async_oauth_create_entry will update the existing entry.
        return await self.async_step_pick_implementation()


class SharesightOptionsFlow(OptionsFlow):
    """Options flow: poll interval, statistics backfill, stale-device cleanup.

    Takes no constructor arguments — ``self.config_entry`` is provided by the
    base class (see ``async_get_options_flow``).
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current_seconds = int(
            self.config_entry.options.get(
                CONF_SCAN_INTERVAL,
                int(DEFAULT_SCAN_INTERVAL.total_seconds()),
            )
        )
        current_backfill = self.config_entry.options.get(
            CONF_ENABLE_LTS_BACKFILL, DEFAULT_ENABLE_LTS_BACKFILL
        )
        current_auto_remove = self.config_entry.options.get(
            CONF_AUTO_REMOVE_STALE_DEVICES, DEFAULT_AUTO_REMOVE_STALE_DEVICES
        )
        current_extended = self.config_entry.options.get(
            CONF_ENABLE_EXTENDED_PERFORMANCE,
            DEFAULT_ENABLE_EXTENDED_PERFORMANCE,
        )
        current_holdings = self.config_entry.options.get(
            CONF_ENABLE_HOLDING_ENTITIES, DEFAULT_ENABLE_HOLDING_ENTITIES
        )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL,
                    default=current_seconds,
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(
                        min=MIN_SCAN_INTERVAL_SECONDS,
                        max=MAX_SCAN_INTERVAL_SECONDS,
                    ),
                ),
                vol.Required(
                    CONF_ENABLE_LTS_BACKFILL,
                    default=current_backfill,
                ): bool,
                vol.Required(
                    CONF_AUTO_REMOVE_STALE_DEVICES,
                    default=current_auto_remove,
                ): bool,
                vol.Required(
                    CONF_ENABLE_HOLDING_ENTITIES,
                    default=current_holdings,
                ): bool,
                vol.Required(
                    CONF_ENABLE_EXTENDED_PERFORMANCE,
                    default=current_extended,
                ): bool,
                vol.Required(
                    CONF_ENABLE_BROKER_ALLOCATION,
                    default=self.config_entry.options.get(
                        CONF_ENABLE_BROKER_ALLOCATION, DEFAULT_ENABLE_BROKER_ALLOCATION
                    ),
                ): bool,
                vol.Required(
                    CONF_ENABLE_INDEX_COMPARISON,
                    default=self.config_entry.options.get(
                        CONF_ENABLE_INDEX_COMPARISON, DEFAULT_ENABLE_INDEX_COMPARISON
                    ),
                ): bool,
                vol.Required(
                    CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
                    default=self.config_entry.options.get(
                        CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
                        DEFAULT_ENABLE_CUSTOM_INVESTMENT_MATURITY,
                    ),
                ): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
