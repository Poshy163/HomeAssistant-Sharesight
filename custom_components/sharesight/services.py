"""Response services for the Sharesight integration.

SupportsResponse.ONLY services that mine the data the coordinator already
holds or make on-demand calls and return it as a
structured response for scripts/templates:

- get_portfolio_summary   — headline value / period gains / movers / income.
- get_holdings            — sortable, limitable holdings list.
- get_income              — trailing / YTD / forward dividend income.
- export_raw_snapshot     — every cached Sharesight source response body.
- generate_performance_report — arbitrary date-range performance report.
- get_instrument_fundamentals — per-instrument sharechecker + official cost
  figures for one held symbol (one-shot mobile/V3 calls).
- get_login_link          — a one-minute single-sign-on URL for the portfolio.
- get_holding_value_history — dated value observations for one held symbol.
- get_instrument_price_history — one bounded response of instrument price history.
- get_portfolio_value     — a lightweight fresh portfolio balance.
- get_labels              — label membership and color metadata from the public V3 API.

Each service selects the portfolio via an optional config_entry_id or
device_id, falling back to the sole configured portfolio and raising a clear
ServiceValidationError when the target is ambiguous.

SECURITY: get_login_link returns a URL that grants a logged-in Sharesight
session; it is treated like a password and is NEVER logged here (or by the
coordinator method it calls) at any level.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
import functools
import logging
from typing import Any, cast

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_DEVICE_ID
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from SharesightAPI import (
    InstrumentPrice,
    InstrumentPricesResponse,
    SharecheckerResponse,
)
import voluptuous as vol

from . import analytics, reports
from .api import Endpoint
from .const import DOMAIN
from .data import SharesightConfigEntry
from .sensor import (
    _finite_float,
    _get_holding_gain,
    _get_holding_gain_percent,
    _get_holding_symbol,
    _get_holding_value,
    _get_top_gain_holding,
    _get_worst_gain_holding,
    _weight_percent,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)


class InstrumentPriceHistoryResponse(InstrumentPricesResponse, total=False):
    """Accept the official apiDoc envelope missing from the 1.6.0 model."""

    instrument_prices: list[InstrumentPrice]


SERVICE_GET_PORTFOLIO_SUMMARY = "get_portfolio_summary"
SERVICE_GET_HOLDINGS = "get_holdings"
SERVICE_GET_INCOME = "get_income"
SERVICE_EXPORT_RAW_SNAPSHOT = "export_raw_snapshot"
SERVICE_GENERATE_PERFORMANCE_REPORT = "generate_performance_report"
SERVICE_GET_INSTRUMENT_FUNDAMENTALS = "get_instrument_fundamentals"
SERVICE_GET_LOGIN_LINK = "get_login_link"
SERVICE_GET_HOLDING_VALUE_HISTORY = "get_holding_value_history"
SERVICE_GET_INSTRUMENT_PRICE_HISTORY = "get_instrument_price_history"
SERVICE_GET_PORTFOLIO_VALUE = "get_portfolio_value"
SERVICE_GET_LABELS = "get_labels"
SERVICE_GET_GROUPS = "get_groups"
SERVICE_GET_PERFORMANCE_INDEX = "get_performance_index"
SERVICE_GET_HISTORICAL_VALUATION = "get_historical_valuation"
SERVICE_GET_HISTORICAL_DIVERSITY = "get_historical_diversity"
SERVICE_GET_INVESTMENT_MATURITIES = "get_investment_maturities"
SERVICE_GET_COUPON_RATES = "get_coupon_rates"

_SERVICES = (
    SERVICE_GET_PORTFOLIO_SUMMARY,
    SERVICE_GET_HOLDINGS,
    SERVICE_GET_INCOME,
    SERVICE_EXPORT_RAW_SNAPSHOT,
    SERVICE_GENERATE_PERFORMANCE_REPORT,
    SERVICE_GET_INSTRUMENT_FUNDAMENTALS,
    SERVICE_GET_LOGIN_LINK,
    SERVICE_GET_HOLDING_VALUE_HISTORY,
    SERVICE_GET_INSTRUMENT_PRICE_HISTORY,
    SERVICE_GET_PORTFOLIO_VALUE,
    SERVICE_GET_LABELS,
    SERVICE_GET_GROUPS,
    SERVICE_GET_PERFORMANCE_INDEX,
    SERVICE_GET_HISTORICAL_VALUATION,
    SERVICE_GET_HISTORICAL_DIVERSITY,
    SERVICE_GET_INVESTMENT_MATURITIES,
    SERVICE_GET_COUPON_RATES,
)

CONF_CONFIG_ENTRY_ID = "config_entry_id"
CONF_SORT_BY = "sort_by"
CONF_LIMIT = "limit"
CONF_START_DATE = "start_date"
CONF_END_DATE = "end_date"
CONF_GROUPING = "grouping"
CONF_CUSTOM_GROUP_ID = "custom_group_id"
CONF_CONSOLIDATED = "consolidated"
CONF_INCLUDE_SALES = "include_sales"
CONF_SYMBOL = "symbol"
CONF_LABEL = "label"

# Holdings sort keys map onto the response dict keys, so a single name both
# selects the sort field and matches the returned column.
_HOLDING_RETURN_FIELDS = (
    "payout_gain",
    "payout_gain_percent",
    "currency_gain",
    "currency_gain_percent",
    "total_gain",
    "total_gain_percent",
)
SORT_KEYS = (
    "value",
    "capital_gain",
    "capital_gain_percent",
    *_HOLDING_RETURN_FIELDS,
    "weight_percent",
    "unconfirmed_transactions",
    "symbol",
)

_TARGET_FIELDS = {
    vol.Optional(CONF_CONFIG_ENTRY_ID): cv.string,
    vol.Optional(CONF_DEVICE_ID): cv.string,
}

GET_PORTFOLIO_SUMMARY_SCHEMA = vol.Schema({**_TARGET_FIELDS})
GET_HOLDINGS_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Optional(CONF_SORT_BY, default="value"): vol.In(SORT_KEYS),
        vol.Optional(CONF_LIMIT): vol.All(vol.Coerce(int), vol.Range(min=1)),
    }
)
GET_INCOME_SCHEMA = vol.Schema({**_TARGET_FIELDS})
GET_COUPON_RATES_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Required("investment_code"): vol.All(str, vol.Strip, vol.Length(min=1, max=100)),
    }
)
EXPORT_RAW_SNAPSHOT_SCHEMA = vol.Schema({**_TARGET_FIELDS})

# Keys holding direct Sharesight responses. Entity-ready calculated values
# (income_report, value_trend, holding_income, and so on) are intentionally
# excluded: this action is for comparing the source contracts themselves.
RAW_SNAPSHOT_SOURCE_KEYS = (
    "portfolio_detail",
    "portfolios",
    "report",
    "one-day",
    "one-week",
    "one-month",
    "ytd",
    "financial-year",
    "three-month",
    "six-month",
    "one-year",
    "three-year",
    "five-year",
    "all_time",
    "value_series",
    "payouts",
    "upcoming_payouts",
    "upcoming_payments",
    "custom_investments",
    "broker_report",
    "comparison_chart",
    "trades",
    "cash_accounts_v2",
    "cash_account_transactions",
    "user_setting",
    "user_instruments",
    "benchmark",
    "my_user",
    "watchlist",
    "capital_gains",
    "unrealised_cgt",
)


def _positive_group_id(value: Any) -> int:
    """Accept integer IDs without truncating fractional numbers or booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise vol.Invalid("Custom group ID must be a positive integer")
    try:
        group_id = int(value)
    except (ValueError, OverflowError) as err:
        raise vol.Invalid("Custom group ID must be a positive integer") from err
    if group_id < 1 or (isinstance(value, float) and value != group_id):
        raise vol.Invalid("Custom group ID must be a positive integer")
    return group_id


_DATE_RANGE_FIELDS = {
    vol.Required(CONF_START_DATE): cv.string,
    vol.Required(CONF_END_DATE): cv.string,
}
_GROUP_FIELDS = {
    vol.Optional(CONF_CUSTOM_GROUP_ID): _positive_group_id,
    vol.Optional(CONF_CONSOLIDATED): cv.boolean,
}
_V2_GROUPINGS = (
    "country",
    "custom_group",
    "industry_classification",
    "investment_type",
    "market",
    "portfolio",
    "sector_classification",
    "ungrouped",
)
_BENCHMARK = vol.All(str, vol.Match(r"^[^\s]+\.[^.\s]+\Z"))
_LABELS = vol.All([vol.All(str, vol.Match(r"(?s).*\S"))], vol.Length(min=1))
GENERATE_PERFORMANCE_REPORT_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        **_DATE_RANGE_FIELDS,
        **_GROUP_FIELDS,
        vol.Optional(CONF_GROUPING): cv.string,
        vol.Optional(CONF_INCLUDE_SALES): cv.boolean,
        vol.Optional("labels"): _LABELS,
        vol.Optional("benchmark_code"): _BENCHMARK,
    }
)
GET_PERFORMANCE_INDEX_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        **_DATE_RANGE_FIELDS,
        **_GROUP_FIELDS,
        vol.Optional(CONF_GROUPING): vol.In((*_V2_GROUPINGS, "currency")),
        vol.Optional("benchmark_code"): _BENCHMARK,
    }
)
_HISTORICAL_FIELDS = {
    **_TARGET_FIELDS,
    **_GROUP_FIELDS,
    vol.Optional(CONF_GROUPING): vol.In(_V2_GROUPINGS),
}
GET_HISTORICAL_VALUATION_SCHEMA = vol.Schema(
    {
        **_HISTORICAL_FIELDS,
        vol.Required("balance_date"): cv.string,
        vol.Optional(CONF_INCLUDE_SALES): cv.boolean,
    }
)
GET_HISTORICAL_DIVERSITY_SCHEMA = vol.Schema(
    {**_HISTORICAL_FIELDS, vol.Required("date"): cv.string}
)
GET_INSTRUMENT_FUNDAMENTALS_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Required(CONF_SYMBOL): cv.string,
    }
)
GET_LOGIN_LINK_SCHEMA = vol.Schema({**_TARGET_FIELDS})
GET_PORTFOLIO_VALUE_SCHEMA = vol.Schema({**_TARGET_FIELDS})
GET_LABELS_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Optional(CONF_LABEL): vol.All(str, vol.Match(r"(?s).*\S"), vol.NotIn((".", ".."))),
        vol.Optional(CONF_CONSOLIDATED): cv.boolean,
    }
)
GET_HISTORY_SCHEMA = vol.Schema(
    {
        **_TARGET_FIELDS,
        vol.Required(CONF_SYMBOL): cv.string,
        vol.Required(CONF_START_DATE): cv.string,
        vol.Required(CONF_END_DATE): cv.string,
    }
)


def _loaded_entries(hass: HomeAssistant) -> list[SharesightConfigEntry]:
    """Loaded Sharesight config entries that carry runtime data."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and getattr(entry, "runtime_data", None) is not None
    ]


def _resolve_entry(hass: HomeAssistant, call: ServiceCall) -> SharesightConfigEntry:
    """Pick the coordinator addressed by config_entry_id / device_id.

    Resolves against loaded Sharesight config entries via ``hass.config_entries``
    (reading each entry's ``runtime_data``), falls back to the sole configured
    portfolio, and raises a clear ServiceValidationError when the target cannot
    be determined unambiguously.
    """
    entries = _loaded_entries(hass)

    entry_id = call.data.get(CONF_CONFIG_ENTRY_ID)
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
            or getattr(entry, "runtime_data", None) is None
        ):
            raise ServiceValidationError(
                f"No Sharesight portfolio for config_entry_id {entry_id}",
                translation_domain=DOMAIN,
                translation_key="no_portfolio_for_entry",
                translation_placeholders={"entry_id": str(entry_id)},
            )
        return entry

    device_id = call.data.get(CONF_DEVICE_ID)
    if device_id:
        device, entry = dr.async_get_device_and_config_entry_for_domain(
            hass, device_id, domain=DOMAIN
        )
        if device is None:
            raise ServiceValidationError(
                f"No device with id {device_id}",
                translation_domain=DOMAIN,
                translation_key="no_such_device",
                translation_placeholders={"device_id": str(device_id)},
            )
        if (
            entry is not None
            and entry.state is ConfigEntryState.LOADED
            and getattr(entry, "runtime_data", None) is not None
        ):
            return entry
        raise ServiceValidationError(
            f"Device {device_id} is not a Sharesight portfolio",
            translation_domain=DOMAIN,
            translation_key="device_not_portfolio",
            translation_placeholders={"device_id": str(device_id)},
        )

    if not entries:
        raise ServiceValidationError(
            "No Sharesight portfolios are configured",
            translation_domain=DOMAIN,
            translation_key="no_portfolios_configured",
        )
    if len(entries) > 1:
        raise ServiceValidationError(
            "Multiple Sharesight portfolios are configured; specify config_entry_id or device_id",
            translation_domain=DOMAIN,
            translation_key="multiple_portfolios",
        )
    return entries[0]


def _resolve_coordinator(hass: HomeAssistant, call: ServiceCall) -> Any:
    """Return the coordinator for the requested portfolio."""
    return _resolve_entry(hass, call).runtime_data.coordinator


async def _run_portfolio_action(
    hass: HomeAssistant,
    handler: Callable[[HomeAssistant, ServiceCall], Awaitable[ServiceResponse]],
    call: ServiceCall,
) -> ServiceResponse:
    """Portfolio-wide responses require read access to the entire selected entry."""
    if user_id := call.context.user_id:
        user = await hass.auth.async_get_user(user_id)
        if user is None:
            raise UnknownUser(context=call.context)
        if not user.is_admin:
            entry = _resolve_entry(hass, call)
            entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if (
                call.data.get(CONF_CONSOLIDATED)
                or not entities
                or not all(
                    user.permissions.check_entity(entity.entity_id, POLICY_READ)
                    for entity in entities
                )
            ):
                raise Unauthorized(context=call.context, config_entry_id=entry.entry_id)
    return await _execute_response(hass, handler, call)


async def _execute_response(
    hass: HomeAssistant, handler: Callable, call: ServiceCall
) -> ServiceResponse:
    """Translate failed reads at the HA boundary. Keep valid partial responses."""
    result = await handler(hass, call)
    if (
        not isinstance(result, dict)
        or "error" in result
        or (
            isinstance(result.get("sharechecker"), dict)
            and "error" in result["sharechecker"]
            and result.get("average_purchase_price") is None
            and result.get("cost_base") is None
        )
    ):
        status = result.get("status") if isinstance(result, dict) else None
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="report_forbidden" if status == 403 else "report_failed",
        )
    return result


def _freshness(coordinator: Any, sources: tuple[str, ...]) -> dict[str, Any]:
    """Expose age per selected feed and refuse expired snapshots."""
    if getattr(coordinator, "last_update_success", True) is False:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="expired_snapshot")
    stamp = getattr(coordinator, "data_timestamp", None)
    ages = getattr(coordinator, "source_ages", {})
    stale = getattr(coordinator, "stale_sources", set())
    return {
        "as_of": stamp.isoformat() if isinstance(stamp, datetime) else None,
        "startup_pending": bool(getattr(coordinator, "startup_pending", False)),
        "degraded": bool(getattr(coordinator, "is_degraded", False)),
        "stale_sources": [key for key in sources if key in stale],
        "source_age_seconds": {key: ages[key] for key in sources if key in ages},
    }


def _reject_while_on_cooldown(coordinator: Any) -> None:
    """Refuse an on-demand call while the API is in a global cooldown.

    The poll loop already skips its own requests during a lockout, but the
    service and button paths went straight through - so a user hammering a
    service during a rate-limit or brute-force lockout kept the lockout
    alive.  Failing fast with a clear message is better than a silent
    error block in the response.
    """
    remaining = getattr(coordinator, "lockout_seconds_remaining", 0)
    if remaining > 0:
        raise ServiceValidationError(
            f"The Sharesight API is on cooldown for another {remaining}s",
            translation_domain=DOMAIN,
            translation_key="api_lockout",
            translation_placeholders={"seconds": str(remaining)},
        )


def _validate_date(value: str, field: str) -> str:
    """Ensure a service date field is a valid YYYY-MM-DD string."""
    try:
        return datetime.strptime(value, "%Y-%m-%d").date().isoformat()
    except (ValueError, TypeError) as err:
        raise ServiceValidationError(
            f"{field} must be a date in YYYY-MM-DD format, got {value!r}",
            translation_domain=DOMAIN,
            translation_key="invalid_date",
            translation_placeholders={"field": field, "value": str(value)},
        ) from err


def _period_gain(data: dict[str, Any], key: str) -> dict[str, Any]:
    """Extract {gain, percent} from a period performance window."""
    window = data.get(key)
    if not isinstance(window, dict):
        return {"gain": None, "percent": None}
    return {
        "gain": window.get("total_gain"),
        "percent": window.get("total_gain_percent"),
    }


def _resolve_instrument(coordinator: Any, symbol: str) -> tuple[Any, Any, str | None]:
    """Resolve a symbol to its (instrument_id, holding_id, symbol) in-portfolio.

    Matches case-insensitively against the coordinator's current holdings.  The
    instrument id drives the sharechecker call and the holding id the official
    cost calls; either can be None when the match lacks it (a holding always
    has an id, so cost figures are available for any held symbol).  Returns
    ``(None, None, None)`` when the symbol is not held.
    """
    data: dict[str, Any] = coordinator.data or {}
    holdings_data = data.get("holdings", {}) if isinstance(data.get("holdings"), dict) else {}
    target = (symbol or "").strip().upper()
    if not target:
        return None, None, None
    matches = []
    for holding in holdings_data.get("holdings", []) or []:
        if not isinstance(holding, dict):
            continue
        hsym = (_get_holding_symbol(holding) or "").upper()
        instrument = holding.get("instrument") or {}
        instrument_id = instrument.get("id") or holding.get("instrument_id")
        holding_id = holding.get("holding_id") or holding.get("id")
        qualified = analytics.market_qualified_symbol(holding)
        aliases = {hsym, analytics.holding_identity(holding), qualified}
        if qualified and hsym:
            aliases.add(f"{hsym}.{analytics.holding_market(holding)}")
        if instrument_id is not None:
            aliases.add(f"instrument:{instrument_id}")
        if hsym and target in {value.upper() for value in aliases if value}:
            matches.append((instrument_id, holding_id, _get_holding_symbol(holding)))
    if len(matches) > 1:
        raise ServiceValidationError(
            "Symbol is ambiguous; use CODE.MARKET to select the exchange",
            translation_domain=DOMAIN,
            translation_key="ambiguous_symbol",
        )
    return matches[0] if matches else (None, None, None)


def _currency_code(obj: Any) -> Any:
    """3-letter code from a Sharesight currency object (or a bare string)."""
    if isinstance(obj, dict):
        return obj.get("code")
    return obj


def _extract_sharechecker(resp: SharecheckerResponse | dict[str, Any]) -> dict[str, Any]:
    """Curate the V3 sharechecker payload down to the useful scalar figures.

    Passes an ``{"error": ...}`` envelope straight through, and deliberately
    drops the (potentially large) ``chart.data`` price series and logo URLs —
    a response service should return figures, not a chart.
    """
    if not isinstance(resp, dict):
        return {"error": "unavailable"}
    if "error" in resp:
        return resp
    sharechecker = resp.get("sharechecker")
    if not isinstance(sharechecker, dict):
        return {"error": "unavailable"}
    instrument = sharechecker.get("instrument") or {}
    performance = sharechecker.get("performance") or {}
    price = sharechecker.get("price") or {}
    return {
        "instrument": {
            "id": instrument.get("id"),
            "code": instrument.get("code"),
            "market_code": instrument.get("market_code"),
            "name": instrument.get("name"),
            "country_name": instrument.get("country_name"),
            "sector_name": instrument.get("sector_name"),
        },
        "amount_invested": sharechecker.get("amount_invested"),
        "start_date": sharechecker.get("start_date"),
        "interest_method": sharechecker.get("interest_method"),
        "performance": {
            "start_date": performance.get("start_date"),
            "capital_gain": performance.get("capital_gain"),
            "capital_gain_percent": performance.get("capital_gain_percent"),
            "payout_gain": performance.get("payout_gain"),
            "payout_gain_percent": performance.get("payout_gain_percent"),
            "currency_gain": performance.get("currency_gain"),
            "currency_gain_percent": performance.get("currency_gain_percent"),
            "total_return_gain": performance.get("total_return_gain"),
            "total_return_gain_percent": performance.get("total_return_gain_percent"),
        },
        "price": {
            "value": price.get("value"),
            "timestamp": price.get("timestamp"),
            "currency": _currency_code(price.get("currency")),
        },
    }


def _extract_average_purchase_price(resp: Any) -> Any:
    """Curate the V3 average-purchase-price payload; pass errors through."""
    if not isinstance(resp, dict):
        return None
    if "error" in resp:
        return resp
    inner = resp.get("average_purchase_price")
    if not isinstance(inner, dict):
        return None
    return {
        "value": inner.get("value"),
        "currency": _currency_code(inner.get("currency")),
    }


def _extract_cost_base(resp: Any) -> Any:
    """Curate the V3 cost-base payload; pass errors through."""
    if not isinstance(resp, dict):
        return None
    if "error" in resp:
        return resp
    inner = resp.get("cost_base")
    if not isinstance(inner, dict):
        return None
    return {
        "total_value": inner.get("total_value"),
        "value_per_share": inner.get("value_per_share"),
        "currency": _currency_code(inner.get("currency")),
    }


def _received_income(
    report: dict[str, Any], start: date, end: date, currency: str | None
) -> float | None:
    """Sum fully valued payouts in the requested window, including sold holdings."""
    if not report.get("payouts_available"):
        return None
    total = 0.0
    for payout in report["payouts"]:
        paid_on = analytics.payout_pay_date(payout)
        try:
            pay_date = date.fromisoformat((paid_on or "")[:10])
        except ValueError:
            return None
        if start <= pay_date <= end:
            amount = analytics.monetary_amount_details(payout, payout.get("amount"), currency)[
                "amount"
            ]
            if amount is None:
                return None
            total += amount
    return round(total, 2)


def _period_contributors(window: Any, portfolio_currency: str | None) -> dict | None:
    """Rank the period's holdings by signed total gain in reporting currency."""
    if not isinstance(window, dict) or "error" in window:
        return None
    report = window.get("report", window)
    rows = report.get("holdings") if isinstance(report, dict) else None
    if not isinstance(rows, list):
        return None

    ranked = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("instrument"), dict | None):
            continue
        gain = analytics._f(row.get("total_gain"))
        holding_key = analytics.holding_identity(row)
        if gain is None or not isinstance(holding_key, str) or not holding_key:
            continue
        ranked.append(
            {
                "holding_key": holding_key,
                "symbol": analytics.holding_symbol(row),
                "market": analytics.holding_market(row),
                "total_gain": gain,
                "total_gain_percent": analytics._f(row.get("total_gain_percent")),
            }
        )

    # The stable identity breaks ties regardless of the order in Sharesight's report.
    ranked.sort(key=lambda item: (-item["total_gain"], item["holding_key"]))
    start = analytics._parse_date(report.get("start_date"))
    end = analytics._parse_date(report.get("end_date"))
    return {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "currency": _currency_code(report.get("currency")) or portfolio_currency,
        "holding_count": len(rows),
        "ranked_count": len(ranked),
        "top": ranked[0] if ranked else None,
        "bottom": ranked[-1] if ranked else None,
    }


async def _get_portfolio_summary(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    data: dict[str, Any] = coordinator.data or {}
    report = data.get("report", {}) if isinstance(data.get("report"), dict) else {}
    holdings_data = data.get("holdings", {}) if isinstance(data.get("holdings"), dict) else {}
    holdings = holdings_data.get("holdings", []) or []
    today = coordinator.current_date

    return {
        "value": report.get("value"),
        "day": _period_gain(data, "one-day"),
        "week": _period_gain(data, "one-week"),
        "month": _period_gain(data, "one-month"),
        "ytd": _period_gain(data, "ytd"),
        "fy": _period_gain(data, "financial-year"),
        "holding_count": len(holdings),
        "total_cash": analytics.cash_summary(report)["total_cash_value"],
        "freshness": _freshness(
            coordinator,
            ("report", "one-day", "one-week", "one-month", "financial-year", "ytd", "payouts"),
        ),
        "top_mover": _get_top_gain_holding(holdings_data),
        "worst_mover": _get_worst_gain_holding(holdings_data),
        "contributors": {
            "day": _period_contributors(data.get("one-day"), coordinator.portfolio_currency),
            "week": _period_contributors(data.get("one-week"), coordinator.portfolio_currency),
        },
        "dividends_ttm": _received_income(
            data.get("income_report", {}),
            today - timedelta(days=365),
            today,
            coordinator.portfolio_currency,
        ),
        # Use the coordinator's entry-aware resolution. The account-wide
        # portfolio list is not ordered around this config entry, so [0] can
        # belong to another portfolio with a different base currency.
        "currency": coordinator.portfolio_currency,
    }


async def _get_holdings(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    data: dict[str, Any] = coordinator.data or {}
    holdings_data = data.get("holdings", {}) if isinstance(data.get("holdings"), dict) else {}
    holdings = holdings_data.get("holdings", []) or []
    base_currency = coordinator.portfolio_currency
    report = data.get("report")
    portfolio_value = report.get("value") if isinstance(report, dict) else None

    result: list[dict[str, Any]] = []
    for holding in holdings:
        if not isinstance(holding, dict):
            continue
        instrument = holding.get("instrument")
        if instrument is not None and not isinstance(instrument, dict):
            holding = {**holding, "instrument": {}}
        value = _get_holding_value(holding, default=None)
        unconfirmed = _finite_float(holding.get("number_of_unconfirmed_transactions"))
        result.append(
            {
                "symbol": _get_holding_symbol(holding),
                "holding_key": analytics.holding_identity(holding),
                "market": analytics.holding_market(holding),
                "value": value,
                "quantity": holding.get("quantity"),
                "capital_gain": _get_holding_gain(holding),
                "capital_gain_percent": _get_holding_gain_percent(holding),
                **{field: _finite_float(holding.get(field)) for field in _HOLDING_RETURN_FIELDS},
                "weight_percent": _weight_percent(value, portfolio_value),
                "unconfirmed_transactions": (
                    int(unconfirmed)
                    if unconfirmed is not None and unconfirmed >= 0 and unconfirmed.is_integer()
                    else None
                ),
                "currency": base_currency,
                "instrument_currency": analytics.holding_currency(holding),
            }
        )

    sort_by = call.data.get(CONF_SORT_BY, "value")
    if sort_by == "symbol":
        result.sort(key=lambda h: h.get("symbol") or "")
    else:
        result.sort(
            key=lambda h: h[sort_by] if h.get(sort_by) is not None else float("-inf"),
            reverse=True,
        )

    limit = call.data.get(CONF_LIMIT)
    if limit is not None:
        result = result[:limit]

    return {
        "holdings": result,
        "count": len(result),
        "freshness": _freshness(coordinator, ("report",)),
    }


async def _get_income(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    data: dict[str, Any] = coordinator.data or {}
    income_report = data.get("income_report", {})
    if not isinstance(income_report, dict):
        income_report = {}
    today = coordinator.current_date

    upcoming: list[dict[str, Any]] = []
    for payout in income_report.get("upcoming_payouts", []) or []:
        if not isinstance(payout, dict):
            continue
        amount_details = analytics.monetary_amount_details(
            payout,
            payout.get("amount")
            if payout.get("amount") is not None
            else payout.get("gross_amount"),
            coordinator.portfolio_currency,
        )
        upcoming.append(
            {
                "symbol": payout.get("symbol"),
                **amount_details,
                "ex_date": analytics.payout_ex_date(payout),
                "pay_date": analytics.payout_pay_date(payout),
            }
        )

    return {
        "freshness": _freshness(coordinator, ("payouts", "upcoming_payments", "upcoming_payouts")),
        "ttm": _received_income(
            income_report, today - timedelta(days=365), today, coordinator.portfolio_currency
        ),
        "ytd": _received_income(
            income_report, today.replace(month=1, day=1), today, coordinator.portfolio_currency
        ),
        "next_30d": income_report.get("income_30d"),
        "upcoming": upcoming,
        "upcoming_payouts_complete": bool(income_report.get("upcoming_payouts_complete")),
        "upcoming_payments_available": bool(income_report.get("upcoming_payments_available")),
        "upcoming_ex_dates_available": bool(income_report.get("upcoming_ex_dates_available")),
        "currency": coordinator.portfolio_currency,
    }


async def _export_raw_snapshot(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Return every cached Sharesight response used by the integration.

    This is deliberately a cache export, not an API proxy: it never makes a
    request and never accesses OAuth credentials. It contains personal
    financial data, so only share it through a private support channel.
    ``value_series`` may be wrapped as ``{"data": [...]}`` when Sharesight
    returned a top-level array; that is the coordinator's stable representation
    of the raw body.
    """
    coordinator = _resolve_coordinator(hass, call)
    data: dict[str, Any] = coordinator.data or {}
    # A hot reload can temporarily retain an older coordinator without the
    # dedicated pre-derived cache. The fallback still returns every direct
    # source currently present, rather than failing the troubleshooting action.
    raw_responses = getattr(coordinator, "_raw_responses", None)
    if not isinstance(raw_responses, dict):
        raw_responses = {}
    snapshot = {
        key: raw_responses.get(key, data.get(key))
        for key in RAW_SNAPSHOT_SOURCE_KEYS
        if key in raw_responses or key in data
    }
    unavailable = [key for key in RAW_SNAPSHOT_SOURCE_KEYS if key not in snapshot]

    return {**snapshot, "unavailable": unavailable}


def _report_dates(call: ServiceCall) -> tuple[str, str]:
    start = _validate_date(call.data[CONF_START_DATE], CONF_START_DATE)
    end = _validate_date(call.data[CONF_END_DATE], CONF_END_DATE)
    if start > end:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="reversed_report_dates"
        )
    return start, end


def _report_grouping(call: ServiceCall) -> tuple[str | None, int | None]:
    grouping = call.data.get(CONF_GROUPING)
    custom_group_id = call.data.get(CONF_CUSTOM_GROUP_ID)
    try:
        if custom_group_id is not None:
            custom_group_id = _positive_group_id(custom_group_id)
        if (grouping == "custom_group") != (custom_group_id is not None):
            raise vol.Invalid("Custom grouping requires both grouping and a custom group ID")
    except vol.Invalid as err:
        raise ServiceValidationError(
            "Custom grouping requires grouping=custom_group and a positive integer custom_group_id",
            translation_domain=DOMAIN,
            translation_key="invalid_custom_group",
        ) from err
    return grouping, custom_group_id


async def _generate_performance_report(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    start_date, end_date = _report_dates(call)
    grouping, custom_group_id = _report_grouping(call)

    response = await coordinator.async_generate_performance_report(
        start_date,
        end_date,
        grouping=grouping,
        custom_group_id=custom_group_id,
        consolidated=call.data.get(CONF_CONSOLIDATED),
        include_sales=call.data.get(CONF_INCLUDE_SALES),
        **{key: call.data[key] for key in ("labels", "benchmark_code") if key in call.data},
    )
    # The registered action maps a failed read to a translated HomeAssistantError.
    if isinstance(response, dict):
        return response
    return {"result": response}


async def _get_instrument_fundamentals(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    symbol = call.data[CONF_SYMBOL]
    instrument_id, holding_id, resolved_symbol = _resolve_instrument(coordinator, symbol)
    if instrument_id is None:
        raise ServiceValidationError(
            f"No holding found for symbol {symbol!r} in this portfolio",
            translation_domain=DOMAIN,
            translation_key="symbol_not_held",
            translation_placeholders={"symbol": str(symbol)},
        )

    # Sharechecker fundamentals + the two official cost figures.  Each
    # coordinator call tolerates a gated/absent (mobile-scoped) endpoint and
    # returns an {"error": ...} envelope rather than raising, so surface
    # whichever succeeded.
    sharechecker = await coordinator.async_get_sharechecker(instrument_id)
    average_purchase_price: Any = None
    cost_base: Any = None
    if holding_id is not None:
        costs = await coordinator.async_get_official_costs(holding_id)
        if isinstance(costs, dict):
            average_purchase_price = _extract_average_purchase_price(
                costs.get("average_purchase_price")
            )
            cost_base = _extract_cost_base(costs.get("cost_base"))

    return {
        "symbol": resolved_symbol or symbol,
        "instrument_id": instrument_id,
        "holding_id": holding_id,
        "sharechecker": _extract_sharechecker(sharechecker),
        "average_purchase_price": average_purchase_price,
        "cost_base": cost_base,
    }


async def _get_login_link(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    # SECURITY: async_get_sso_link never logs the URL/response, and neither
    # must this handler — do not add any _LOGGER call that touches `response`
    # or `login_url`.  The URL grants a logged-in Sharesight session and is
    # valid for only one minute.
    response = await coordinator.async_get_sso_link()
    if isinstance(response, dict):
        login_url = response.get("login_url")
        if login_url:
            return {"login_url": login_url}
        if response.get("error"):
            return {"login_url": None, "error": response["error"]}
    return {"login_url": None, "error": "Single sign-on link unavailable"}


def _history_target(hass: HomeAssistant, call: ServiceCall) -> tuple[Any, Any, Any, str, str, str]:
    """Resolve a held symbol and validate a bounded historical window before I/O."""
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    start = _validate_date(call.data[CONF_START_DATE], CONF_START_DATE)
    end = _validate_date(call.data[CONF_END_DATE], CONF_END_DATE)
    first = datetime.strptime(start, "%Y-%m-%d").date()
    last = datetime.strptime(end, "%Y-%m-%d").date()
    if first > last or (last - first).days >= 366 or last > coordinator.portfolio_today():
        raise ServiceValidationError(
            "History requires start_date <= end_date, at most 366 days, and no future dates",
            translation_domain=DOMAIN,
            translation_key="invalid_history_range",
        )
    symbol = call.data[CONF_SYMBOL]
    instrument_id, holding_id, resolved = _resolve_instrument(coordinator, symbol)
    if resolved is None:
        raise ServiceValidationError(
            f"No holding found for symbol {symbol!r}",
            translation_domain=DOMAIN,
            translation_key="symbol_not_held",
            translation_placeholders={"symbol": symbol},
        )
    return coordinator, instrument_id, holding_id, resolved, first.isoformat(), last.isoformat()


async def _get_holding_value_history(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator, _, holding_id, symbol, start, end = _history_target(hass, call)
    if holding_id is None:
        return {"symbol": symbol, "error": "Holding identifier unavailable"}
    response = await coordinator.async_get_holding_value_history(holding_id, start)
    if isinstance(response, dict) and "error" in response:
        return response
    raw = analytics.value_series_data(response)
    all_points = analytics._value_series_points(response)
    if (
        not isinstance(raw, (list, dict))
        or (isinstance(raw, dict) and not raw)
        or (raw and not all_points)
    ):
        return {"symbol": symbol, "error": "Value history unavailable"}
    # This endpoint only accepts a start date. Apply the requested end locally.
    points = [{"date": day, "value": value} for day, value in all_points if start <= day <= end]
    currency = _currency_code(response.get("currency")) if isinstance(response, dict) else None
    return {
        "symbol": symbol,
        "start_date": start,
        "end_date": end,
        "currency": currency if isinstance(currency, str) else None,
        "points": points,
        "count": len(points),
    }


async def _get_instrument_price_history(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator, instrument_id, _, symbol, start, end = _history_target(hass, call)
    if instrument_id is None:
        return {"symbol": symbol, "error": "Instrument identifier unavailable"}
    response = await coordinator.async_get_instrument_price_history(instrument_id, start, end)
    if isinstance(response, dict) and "error" in response:
        return response
    if not isinstance(response, dict):
        return {"symbol": symbol, "error": "Price history unavailable"}
    payload = cast(InstrumentPriceHistoryResponse, response)
    # 1.6.0 models "prices"; the official V2 apiDoc documents "instrument_prices".
    # Both retain exactly the source rows, including OHLC/volume/value fields.
    source_prices = payload.get("prices", payload.get("instrument_prices"))
    if not isinstance(source_prices, list):
        return {"symbol": symbol, "error": "Price history unavailable"}
    prices = []
    for row in source_prices:
        if not isinstance(row, dict):
            continue
        day = analytics._parse_date(row.get("date") or row.get("last_traded_on"))
        if day is not None and start <= day.isoformat() <= end:
            # Preserve OHLC, volume and other source fields, including zeroes.
            prices.append({**row, "date": day.isoformat()})
    prices.sort(key=lambda row: row["date"])
    holdings = (coordinator.data or {}).get("holdings", {}).get("holdings", [])
    currency = next(
        (
            analytics.holding_currency(h)
            for h in holdings
            if isinstance(h, dict)
            and str((h.get("instrument") or {}).get("id") or h.get("instrument_id"))
            == str(instrument_id)
        ),
        None,
    )
    links = payload.get("links")
    # Expose a next link when supplied, but false does not prove a complete,
    # unsampled series: the documented API may sample its price observations.
    return {
        "symbol": symbol,
        "start_date": start,
        "end_date": end,
        "currency": currency,
        "prices": prices,
        "count": len(prices),
        "has_more": bool(links.get("next")) if isinstance(links, dict) else False,
    }


async def _get_portfolio_value(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    return await coordinator.async_get_portfolio_value()


async def _get_labels(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    return await coordinator.async_get_labels(
        call.data.get(CONF_LABEL), consolidated=call.data.get(CONF_CONSOLIDATED)
    )


async def _get_groups(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    return await coordinator.async_get_groups()


async def _get_investment_maturities(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    return await coordinator.async_get_investment_maturities()


async def _get_coupon_rates(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Resolve the custom code against the selected portfolio before requesting rates."""
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    pid = str(coordinator.portfolio_id)
    inventory = await coordinator._one_shot(
        Endpoint("v3", "custom_investments", {"portfolio_id": pid})
    )
    rows = inventory.get("custom_investments") if isinstance(inventory, dict) else None
    if not isinstance(rows, list) or "error" in inventory:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="report_failed")
    code = call.data["investment_code"].casefold()
    matches = [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("portfolio"), dict)
        and str(row["portfolio"].get("id")) == pid
        and isinstance(row.get("code"), str)
        and row["code"].casefold() == code
    ]
    if len(matches) != 1:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="investment_not_found"
        )
    try:
        identifier = _positive_group_id(matches[0].get("id"))
    except vol.Invalid as exc:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="report_failed"
        ) from exc
    source = await coordinator._one_shot(
        Endpoint("v3", f"custom_investments/{identifier}/coupon_rates")
    )
    rates = reports.coupon_rates(source)
    if rates is None:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="report_failed")
    return {"investment_code": matches[0]["code"], "coupon_rates": rates}


def _report_controls(call: ServiceCall) -> dict[str, Any]:
    grouping, custom_group_id = _report_grouping(call)
    params = {}
    if grouping is not None:
        params[CONF_GROUPING] = grouping
    if custom_group_id is not None:
        params[CONF_CUSTOM_GROUP_ID] = str(custom_group_id)
    for key in (CONF_CONSOLIDATED, CONF_INCLUDE_SALES):
        if key in call.data:
            params[key] = "true" if call.data[key] else "false"
    return params


async def _get_performance_index(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    start, end = _report_dates(call)
    params = {**_report_controls(call), "start_date": start, "end_date": end}
    if "benchmark_code" in call.data:
        params["benchmark_code"] = call.data["benchmark_code"]
        params.setdefault("grouping", "ungrouped")
    return await coordinator.async_get_performance_index(params)


async def _get_historical_breakdown(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    coordinator = _resolve_coordinator(hass, call)
    _reject_while_on_cooldown(coordinator)
    valuation = call.service == SERVICE_GET_HISTORICAL_VALUATION
    field = "balance_date" if valuation else "date"
    day = _validate_date(call.data[field], field)
    if day > coordinator.portfolio_today().isoformat():
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="future_report_date"
        )
    return await coordinator.async_get_historical_breakdown(
        "valuation" if valuation else "diversity", {**_report_controls(call), field: day}
    )


def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Sharesight response services (idempotent, domain-global)."""
    definitions = (
        (SERVICE_GET_PORTFOLIO_SUMMARY, _get_portfolio_summary, GET_PORTFOLIO_SUMMARY_SCHEMA),
        (SERVICE_GET_HOLDINGS, _get_holdings, GET_HOLDINGS_SCHEMA),
        (SERVICE_GET_INCOME, _get_income, GET_INCOME_SCHEMA),
        (
            SERVICE_EXPORT_RAW_SNAPSHOT,
            _export_raw_snapshot,
            EXPORT_RAW_SNAPSHOT_SCHEMA,
        ),
        (
            SERVICE_GENERATE_PERFORMANCE_REPORT,
            _generate_performance_report,
            GENERATE_PERFORMANCE_REPORT_SCHEMA,
        ),
        (
            SERVICE_GET_INSTRUMENT_FUNDAMENTALS,
            _get_instrument_fundamentals,
            GET_INSTRUMENT_FUNDAMENTALS_SCHEMA,
        ),
        (SERVICE_GET_LOGIN_LINK, _get_login_link, GET_LOGIN_LINK_SCHEMA),
        (SERVICE_GET_HOLDING_VALUE_HISTORY, _get_holding_value_history, GET_HISTORY_SCHEMA),
        (SERVICE_GET_INSTRUMENT_PRICE_HISTORY, _get_instrument_price_history, GET_HISTORY_SCHEMA),
        (SERVICE_GET_PORTFOLIO_VALUE, _get_portfolio_value, GET_PORTFOLIO_VALUE_SCHEMA),
        (SERVICE_GET_LABELS, _get_labels, GET_LABELS_SCHEMA),
        (SERVICE_GET_GROUPS, _get_groups, GET_PORTFOLIO_SUMMARY_SCHEMA),
        (SERVICE_GET_COUPON_RATES, _get_coupon_rates, GET_COUPON_RATES_SCHEMA),
        (SERVICE_GET_PERFORMANCE_INDEX, _get_performance_index, GET_PERFORMANCE_INDEX_SCHEMA),
        (
            SERVICE_GET_HISTORICAL_VALUATION,
            _get_historical_breakdown,
            GET_HISTORICAL_VALUATION_SCHEMA,
        ),
        (
            SERVICE_GET_HISTORICAL_DIVERSITY,
            _get_historical_breakdown,
            GET_HISTORICAL_DIVERSITY_SCHEMA,
        ),
        (
            SERVICE_GET_INVESTMENT_MATURITIES,
            _get_investment_maturities,
            GET_PORTFOLIO_SUMMARY_SCHEMA,
        ),
    )
    for name, handler, schema in definitions:
        if hass.services.has_service(DOMAIN, name):
            continue
        if name in (SERVICE_GET_LOGIN_LINK, SERVICE_EXPORT_RAW_SNAPSHOT):
            async_register_admin_service(
                hass,
                DOMAIN,
                name,
                functools.partial(_execute_response, hass, handler),
                schema=schema,
                supports_response=SupportsResponse.ONLY,
            )
            continue
        hass.services.async_register(
            DOMAIN,
            name,
            functools.partial(_run_portfolio_action, hass, handler),
            schema=schema,
            supports_response=SupportsResponse.ONLY,
        )


def async_unload_services(hass: HomeAssistant) -> None:
    """Remove the Sharesight response services on the last-entry unload."""
    for name in _SERVICES:
        if hass.services.has_service(DOMAIN, name):
            hass.services.async_remove(DOMAIN, name)
