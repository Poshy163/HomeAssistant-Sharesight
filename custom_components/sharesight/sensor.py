from collections import Counter
from datetime import date, datetime, timedelta
import logging
import math
from time import monotonic

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import CURRENCY_DOLLAR
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import analytics
from .const import (
    APP_VERSION,
    CONF_ENABLE_BROKER_ALLOCATION,
    CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY,
    CONF_ENABLE_EXTENDED_PERFORMANCE,
    CONF_ENABLE_HOLDING_ENTITIES,
    CONF_ENABLE_INDEX_COMPARISON,
    DEFAULT_ENABLE_EXTENDED_PERFORMANCE,
    DEFAULT_ENABLE_HOLDING_ENTITIES,
    DOMAIN,
)
from .coordinator import SharesightCoordinator
from .data import SharesightConfigEntry
from .entity import SharesightBaseEntity
from .enum import (
    ACCOUNT_SENSOR_DESCRIPTIONS,
    ALL_HOLDING_DESCRIPTIONS,
    ANALYTICS_SENSOR_DESCRIPTIONS,
    BENCHMARK_SENSOR_DESCRIPTIONS,
    BROKER_SENSOR_DESCRIPTIONS,
    CASH_SENSOR_DESCRIPTIONS,
    EXTENDED_SENSOR_DESCRIPTIONS,
    INDEX_SENSOR_DESCRIPTIONS,
    LABEL_SENSOR_DESCRIPTIONS,
    MARKET_SENSOR_DESCRIPTIONS,
    MATURITY_SENSOR_DESCRIPTIONS,
    SECTOR_SENSOR_DESCRIPTIONS,
    SENSOR_DESCRIPTIONS,
    TAX_SENSOR_DESCRIPTIONS,
    TOTALS_SENSOR_DESCRIPTIONS,
    VALUE_TREND_SENSOR_DESCRIPTIONS,
    WATCHLIST_INSTRUMENT_SENSOR_DESCRIPTIONS,
    WATCHLIST_SENSOR_DESCRIPTIONS,
)

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Entities are updated from the DataUpdateCoordinator (no per-entity I/O), so
# no parallel-update limit is needed. Declaring this satisfies the HA quality
# scale's parallel-updates rule.
PARALLEL_UPDATES = 0

# Cap the per-watchlist-instrument sensor fan-out (W1) so a large watchlist
# can't spawn an unbounded number of entities.
WATCHLIST_INSTRUMENT_CAP = 50


def _slug_symbol(value):
    """Reproduce the historical instrument/label unique-id token.

    Kept solely so an existing registry row can be adopted. New canonical
    unique ids retain the raw code/name and cannot collide through this lossy
    recipe.
    """
    slug = "".join(c if c.isalnum() else "_" for c in str(value).lower().replace(" ", "_"))
    while "__" in slug:
        slug = slug.replace("__", "_")
    return slug.strip("_")


def _watchlist_index(coordinator):
    """Index this watchlist snapshot once; retain only unambiguous legacy names."""
    data = coordinator.data.get("watchlist")
    rows = data.get("watchlist") if isinstance(data, dict) else None
    cached = getattr(coordinator, "_watchlist_index_cache", None)
    if cached is not None and rows is cached[0]:
        return cached[1], cached[2]
    listings = {}
    aliases = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        instrument = row.get("instrument") or {}
        if not isinstance(instrument, dict):
            continue
        code = instrument.get("code") or row.get("code")
        if not isinstance(code, str) or not code:
            continue
        instrument_id = instrument.get("id") or row.get("instrument_id")
        qualified = analytics.market_qualified_symbol(row)
        key = f"instrument:{instrument_id}" if instrument_id is not None else qualified or code
        # A repeated fallback key cannot identify two separate prices.
        if instrument_id is None and key in listings:
            aliases[key] = None
        listings.setdefault(key, row)
        for alias in {code, _slug_symbol(code), qualified} - {None}:
            if aliases.setdefault(alias, key) != key:
                aliases[alias] = None
    for alias, owner in aliases.items():
        if owner is None:
            listings.pop(alias, None)
    coordinator._watchlist_index_cache = (rows, listings, aliases)
    return listings, aliases


def _watchlist_currency(row):
    price = row.get("price") or {}
    if not isinstance(price, dict):
        return None
    currency = price.get("currency")
    currency = currency.get("code") if isinstance(currency, dict) else currency
    return currency if isinstance(currency, str) and currency else None


def _holding_index(coordinator):
    """Share a lookup across all sensors reading the same current holdings list."""
    data = coordinator.data.get("holdings")
    rows = data.get("holdings") if isinstance(data, dict) else None
    cached = getattr(coordinator, "_holding_index_cache", None)
    if cached is not None and rows is cached[0]:
        return cached[1]
    rows_for_lookup = rows if isinstance(rows, list) else []
    index = {key: row for row in rows_for_lookup if (key := analytics.holding_identity(row))}
    for alias, key in analytics.holding_aliases(rows_for_lookup).items():
        if key is not None:
            index[alias] = index[key]
        else:
            index.pop(alias, None)
    coordinator._holding_index_cache = (rows, index)
    return index


# Per-holding descriptions whose value is denominated in the INSTRUMENT's own
# currency rather than the portfolio's.  Everything else on a holding (value,
# the gain family, cost base) is already converted by Sharesight, so labelling
# a London price of 7.045 as "7.045 AUD" was wrong for these fields.
_INSTRUMENT_CURRENCY_RECIPES = frozenset(
    {
        ("holdings_list", "instrument_price"),
        ("holding_trade", "vwap_buy_price"),
        ("holding_fundamental", "eps"),
        ("holding_fundamental", "nta"),
    }
)

_CGT_PERIOD_TOTAL_KEYS = frozenset(
    {
        "claimable_loss",
        "long_term_losses",
        "short_term_losses",
    }
)


def _finite_float(value):
    """Coerce one API scalar to a finite float, or return None."""
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except TypeError, ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def _unconfirmed_count(holding):
    """A plan-limited or incomplete holding is not evidence of zero transactions."""
    value = _finite_float(holding.get("number_of_unconfirmed_transactions"))
    return int(value) if value is not None and value >= 0 and value.is_integer() else None


def _trades_for_metrics(coordinator):
    """Share the filtered snapshot across portfolio metrics and their attributes."""
    envelope = coordinator.data.get("trades")
    rows = envelope.get("trades") if isinstance(envelope, dict) else None
    if not isinstance(rows, list) or "error" in envelope:
        return None
    cached = getattr(coordinator, "_booked_trades_cache", None)
    if cached is not None and cached[0] is rows:
        return cached[1]
    booked = analytics.executed_trades(rows)
    coordinator._booked_trades_cache = (rows, booked)
    return booked


def _holding_sensor_currency(description, instrument_currency: str, portfolio_currency: str) -> str:
    """The currency unit a per-holding sensor should carry."""
    if (description.key, description.sub_key) in _INSTRUMENT_CURRENCY_RECIPES:
        return instrument_currency
    return portfolio_currency


def _holding_logo(holding) -> str | None:
    """The instrument's logo URL, used as the holding sensor's entity picture.

    Sharesight ships a light/dark SVG pair on every instrument.  The light
    variant is chosen because Home Assistant renders entity pictures on the
    card background, which is light in the default theme; both URLs are also
    published as attributes so a dashboard can pick the other one.
    """
    if not isinstance(holding, dict):
        return None
    logo = (holding.get("instrument") or {}).get("logo")
    if isinstance(logo, dict):
        url = logo.get("light_url") or logo.get("dark_url")
        if isinstance(url, str) and url.startswith("https://"):
            return url
    return None


def _get_holding_value(h, default=0.0):
    """Get the market value of a holding, trying multiple field names."""
    for field in ("value", "market_value", "total_value", "current_value", "last_value"):
        if (value := _finite_float(h.get(field))) is not None:
            return value
    return default


def _weight_percent(part, total):
    """``part`` as a percentage of ``total``, or None when either is unusable.

    Used for the per-market and per-holding portfolio-weight sensors.  The
    denominator is the report's ``value`` (holdings plus cash accounts), which
    is the figure Sharesight itself shows as the portfolio value.
    """
    part = _finite_float(part)
    total = _finite_float(total)
    if part is None or total is None or total <= 0:
        return None
    return round(part / total * 100, 2)


def _get_holding_gain(h, default=None):
    """Get the gain of a holding, trying multiple field names."""
    for field in ("capital_gain", "gain", "total_gain", "unrealised_gain"):
        if (value := _finite_float(h.get(field))) is not None:
            return value
    return default


def _get_holding_gain_percent(h):
    """Get the gain percent of a holding, trying multiple field names."""
    for field in ("capital_gain_percent", "gain_percent", "total_gain_percent"):
        if (value := _finite_float(h.get(field))) is not None:
            return value
    return None


def _get_holding_symbol(h):
    """Get the symbol/code of a holding."""
    return (
        h.get("symbol")
        or h.get("code")
        or h.get("instrument_code")
        or (h.get("instrument", {}) or {}).get("code", "")
        or (h.get("instrument", {}) or {}).get("symbol", "")
        or ""
    )


def _get_largest_holding(holdings_data):
    """Get the largest holding by value."""
    if not holdings_data:
        _LOGGER.debug("holdings_data is empty")
        return None

    holdings = holdings_data.get("holdings", [])
    if not holdings:
        _LOGGER.debug("No holdings in holdings_data. Keys: %s", list(holdings_data.keys()))
        return None

    try:
        largest = max(holdings, key=_get_holding_value)
        largest_value = _get_holding_value(largest, default=None)
        if largest_value is None:
            return None
        percent = _weight_percent(largest_value, holdings_data.get("value"))
        symbol = _get_holding_symbol(largest)
        return {"symbol": symbol, "value": largest_value, "percent": percent}
    except (ValueError, TypeError, KeyError) as e:
        _LOGGER.debug("Could not calculate largest holding: %s", e)
        return None


def _get_top_gain_holding(holdings_data):
    """Get the holding with the highest gain (by amount)."""
    if not holdings_data:
        return None

    holdings = holdings_data.get("holdings", [])
    if not holdings:
        return None

    try:
        top = max((h for h in holdings if _get_holding_gain(h) is not None), key=_get_holding_gain)
        symbol = _get_holding_symbol(top)
        gain_pct = _get_holding_gain_percent(top)
        return {"symbol": symbol, "amount": _get_holding_gain(top), "percent": gain_pct}
    except (ValueError, TypeError, KeyError) as e:
        _LOGGER.debug("Error in _get_top_gain_holding: %s", e)
        return None


def _get_worst_gain_holding(holdings_data):
    """Get the holding with the lowest gain (by amount)."""
    if not holdings_data:
        return None

    holdings = holdings_data.get("holdings", [])
    if not holdings:
        return None

    try:
        worst = min(
            (h for h in holdings if _get_holding_gain(h) is not None), key=_get_holding_gain
        )
        symbol = _get_holding_symbol(worst)
        gain_pct = _get_holding_gain_percent(worst)
        return {"symbol": symbol, "amount": _get_holding_gain(worst), "percent": gain_pct}
    except (ValueError, TypeError, KeyError) as e:
        _LOGGER.debug("Error in _get_worst_gain_holding: %s", e)
        return None


def _get_smallest_holding(holdings_data):
    """Get the smallest holding by value."""
    if not holdings_data:
        return None
    holdings = holdings_data.get("holdings", [])
    if not holdings:
        return None
    try:
        smallest = min(
            (h for h in holdings if _get_holding_value(h, None) is not None), key=_get_holding_value
        )
        smallest_value = _get_holding_value(smallest)
        return {
            "symbol": _get_holding_symbol(smallest),
            "value": smallest_value,
        }
    except ValueError, TypeError, KeyError:
        return None


def _migrate_holding_registry(hass, entry, prefix, symbol, identity):
    """Move a single-ticker device and its entities without breaking their history."""
    _migrate_item_registry(hass, entry, prefix, "holding", symbol, identity)


def _migrate_item_registry(hass, entry, prefix, family, name, identity):
    """Rekey an unambiguous device in place and retain entity IDs and user choices."""
    old = f"{prefix}_{family}_{name}"
    new = f"{prefix}_{family}_{identity}"
    if old == new:
        return
    devices = dr.async_get(hass)
    legacy = devices.async_get_device_by_identifier((DOMAIN, old), entry.entry_id)
    if legacy is None or legacy.is_composite_device or legacy.config_entry_id != entry.entry_id:
        return
    if devices.async_get_device_by_identifier((DOMAIN, new), entry.entry_id) is not None:
        return
    entities = er.async_get(hass)
    # The old cash sensor recipe omitted the device family from its unique ID.
    old_uid = old if family == "holding" else f"{prefix}_{name}"
    new_uid = new if family == "holding" else f"{prefix}_{identity}"
    migrations = []
    for row in er.async_entries_for_device(entities, legacy.id, include_disabled_entities=True):
        if row.platform != DOMAIN or row.config_entry_id != entry.entry_id:
            continue
        if row.unique_id.startswith(f"{old_uid}_") and (
            family == "holding" or row.unique_id.endswith(f"_cash_accounts_{APP_VERSION}")
        ):
            new_id = new_uid + row.unique_id[len(old_uid) :]
            if entities.async_get_entity_id("sensor", DOMAIN, new_id) is not None:
                return
            migrations.append((row.entity_id, new_id))
    for entity_id, new_id in migrations:
        entities.async_update_entity(entity_id, new_unique_id=new_id)
    devices.async_update_device(
        legacy.id, new_identifiers=(legacy.identifiers - {(DOMAIN, old)}) | {(DOMAIN, new)}
    )


def _get_income_summary(income_data, report_data=None):
    """Get income report summary."""
    if isinstance(income_data, dict) and income_data.get("payouts_available") is False:
        return {"total_income": None, "dividend_count": None}
    if isinstance(income_data, dict) and "total_income" in income_data:
        # An explicit unknown from normalization must not fall through to a
        # mixed-currency sum or an open-holdings-only report return.
        payouts = income_data.get("payouts")
        return {
            "total_income": income_data["total_income"],
            "dividend_count": len(payouts) if isinstance(payouts, list) else None,
        }
    return {"total_income": None, "dividend_count": None}


def _upcoming_payments(income_data, today):
    """Index upcoming payments by pay date, falling back to ex-date for undated payments."""
    unique = {}
    for payout in (income_data.get("payouts") or []) + (income_data.get("upcoming_payouts") or []):
        if not isinstance(payout, dict):
            continue
        day = analytics.payout_pay_date(payout) or analytics.payout_ex_date(payout)
        if not day or day[:10] < today.isoformat():
            continue
        key = payout.get("id")
        if key is None:
            key = (
                payout.get("holding_id") or payout.get("symbol"),
                analytics.payout_ex_date(payout),
                day[:10],
                str(payout.get("amount")),
            )
        unique[key] = (day[:10], payout)
    return sorted(unique.values(), key=lambda dated: dated[0])


def _get_diversity_top_markets(diversity_data, n=5):
    """Get top N markets by percentage as a list of dicts (length always == n)."""
    empty: list[dict] = [{} for _ in range(n)]
    if not diversity_data:
        _LOGGER.debug("diversity_data is empty")
        return empty

    try:
        breakdown = sorted(
            diversity_data.get("breakdown", []),
            key=lambda x: _finite_float(x.get("percentage")) or 0.0,
            reverse=True,
        )

        if not breakdown:
            _LOGGER.debug("No breakdown in diversity_data. Keys: %s", list(diversity_data.keys()))
            return empty

        result = [{} for _ in range(n)]
        for i in range(min(n, len(breakdown))):
            result[i] = {
                "name": breakdown[i].get("group_name"),
                "percent": breakdown[i].get("percentage"),
                "value": breakdown[i].get("value"),
            }
        return result
    except (ValueError, TypeError, KeyError) as e:
        _LOGGER.debug(
            "Could not rank diversity markets: %s",
            e,
        )
        return empty


def _calculate_annualised_percent(
    total_gain_percent,
    start_date_str,
    end_date_str,
    percentages_annualised=False,
):
    """Calculate annualised return percent from total return percent and date range."""
    if total_gain_percent is None:
        return None

    total_gain_percent = _finite_float(total_gain_percent)
    if total_gain_percent is None:
        return None

    if percentages_annualised:
        return round(total_gain_percent, 2)

    if not start_date_str or not end_date_str:
        return round(total_gain_percent, 2)

    try:
        start = datetime.strptime(str(start_date_str)[:10], "%Y-%m-%d").date()
        end = datetime.strptime(str(end_date_str)[:10], "%Y-%m-%d").date()
        days = (end - start).days
        if days <= 0:
            return round(total_gain_percent, 2)

        growth_ratio = 1 + (total_gain_percent / 100)
        if growth_ratio <= 0:
            return None

        annualised = (growth_ratio ** (365 / days) - 1) * 100
        return round(annualised, 2)
    except ValueError, TypeError, OverflowError:
        return round(total_gain_percent, 2)


def _get_cash_accounts_summary(report_data):
    """Compute aggregate cash account stats from report payload."""
    return analytics.cash_summary(report_data)


def _watchlist_metric(items, key):
    """Compute a watchlist overview metric from the watchlist.json items."""
    parsed = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        instrument = item.get("instrument") or {}
        price = item.get("price") or {}
        code = instrument.get("code") or item.get("code")
        diff = _finite_float(price.get("diff_percent"))
        parsed.append({"code": code, "diff": diff})

    if key == "watchlist_count":
        return len(parsed)

    with_diff = [p for p in parsed if p["diff"] is not None]
    if key == "watchlist_up_count":
        return sum(1 for p in with_diff if p["diff"] > 0)
    if key == "watchlist_down_count":
        return sum(1 for p in with_diff if p["diff"] < 0)
    if key == "watchlist_average_percent":
        if not with_diff:
            return None
        return round(sum(p["diff"] for p in with_diff) / len(with_diff), 2)
    if not with_diff:
        return None
    if key == "watchlist_top_gainer_symbol":
        return max(with_diff, key=lambda p: p["diff"])["code"]
    if key == "watchlist_top_gainer_percent":
        return round(max(with_diff, key=lambda p: p["diff"])["diff"], 2)
    if key == "watchlist_top_loser_symbol":
        return min(with_diff, key=lambda p: p["diff"])["code"]
    if key == "watchlist_top_loser_percent":
        return round(min(with_diff, key=lambda p: p["diff"])["diff"], 2)
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SharesightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    runtime_data = entry.runtime_data

    coordinator: SharesightCoordinator = runtime_data.coordinator
    portfolio_id = runtime_data.portfolio_id
    edge = runtime_data.edge
    resource_id = f"developer_{portfolio_id}" if edge else str(portfolio_id)
    # The portfolio's own currency, resolved once by the coordinator.  This
    # used to read portfolios[0].currency_code, i.e. whichever portfolio the
    # account happened to list first - the wrong currency for every entry but
    # the first on a multi-portfolio account.
    local_currency = coordinator.portfolio_currency

    # Stale-device cleanup shares these discovery guards with the platform.
    market_sensors: list[str] = runtime_data.market_sensors
    cash_sensors: list[str] = runtime_data.cash_sensors

    sensors = []
    seen_unique_ids: set[str] = set()

    descriptions = list(SENSOR_DESCRIPTIONS)
    if entry.options.get(CONF_ENABLE_CUSTOM_INVESTMENT_MATURITY, False):
        descriptions.extend(MATURITY_SENSOR_DESCRIPTIONS)
    if entry.options.get(CONF_ENABLE_INDEX_COMPARISON, False):
        descriptions.extend(INDEX_SENSOR_DESCRIPTIONS)
    if entry.options.get(
        CONF_ENABLE_EXTENDED_PERFORMANCE,
        DEFAULT_ENABLE_EXTENDED_PERFORMANCE,
    ):
        descriptions.extend(EXTENDED_SENSOR_DESCRIPTIONS)
    for sensor in descriptions:
        sensors.append(
            SharesightSensor(sensor, entry, coordinator, local_currency, portfolio_id, edge)
        )

    # Capital gains tax sensors: the underlying V2 reports are AU-only, so
    # only create them for Australian portfolios.
    portfolio_detail = coordinator.data.get("portfolio_detail", {})
    if str(portfolio_detail.get("country_code", "")).upper() == "AU":
        for sensor in TAX_SENSOR_DESCRIPTIONS:
            sensors.append(
                SharesightSensor(sensor, entry, coordinator, local_currency, portfolio_id, edge)
            )

    # Benchmark sensors: only once the benchmark report has returned data
    # (requires a benchmark to be configured on the portfolio).  If it shows
    # up later, update_sensors() below adds them dynamically.
    benchmark_added: list[str] = []

    def _has_benchmark_data(coordinator_data) -> bool:
        bench = coordinator_data.get("benchmark")
        return isinstance(bench, dict) and bool(bench.get("instrument"))

    if _has_benchmark_data(coordinator.data):
        for sensor in BENCHMARK_SENSOR_DESCRIPTIONS:
            sensors.append(
                SharesightSensor(sensor, entry, coordinator, local_currency, portfolio_id, edge)
            )
            benchmark_added.append(str(sensor.name))

    # All-time sensors are created only once the public inception-to-today
    # performance window has returned. Gating on key-presence avoids phantom
    # entities when that slow-tier request fails during first setup.
    totals_added: list[str] = []

    def _has_totals_data(coordinator_data) -> bool:
        """Whether all-time (including sold) figures are available.

        The internal-scoped /totals endpoint is deliberately not consumed.
        """
        payload = coordinator_data.get("all_time")
        return isinstance(payload, dict) and bool(payload)

    if _has_totals_data(coordinator.data):
        for sensor in TOTALS_SENSOR_DESCRIPTIONS:
            sensors.append(
                SharesightSensor(sensor, entry, coordinator, local_currency, portfolio_id, edge)
            )
            totals_added.append(str(sensor.name))

    # Deduplicate sub_totals by group_name (API may return duplicates)
    seen_markets: set[str] = set()
    __index_market = 0
    report = coordinator.data.get("report", {})
    for market in report.get("sub_totals", []):
        local_name = market.get("group_name", "Unknown Market")
        if local_name in seen_markets:
            _LOGGER.debug("Skipping duplicate market sub_total: %s", local_name)
            __index_market += 1
            continue
        seen_markets.add(local_name)
        for market_sensor in MARKET_SENSOR_DESCRIPTIONS:
            display_name = f"{local_name} {market_sensor.sub_key.replace('_', ' ')}"
            uid = f"{resource_id}_{local_name}_{market_sensor.sub_key}_{market_sensor.key}_{APP_VERSION}"
            if uid in seen_unique_ids:
                _LOGGER.debug("Skipping duplicate market sensor unique_id: %s", uid)
                continue
            seen_unique_ids.add(uid)
            new_sensor = SharesightSensor(
                market_sensor,
                entry,
                coordinator,
                local_currency,
                portfolio_id,
                edge,
                __index_market,
                local_name,
                display_name,
            )
            sensors.append(new_sensor)
            market_sensors.append(display_name)
        __index_market += 1

    def discover_cash(rows):
        """Identify accounts by ID and adopt unambiguous name-based registry entries."""
        if not isinstance(rows, list):
            return []
        accounts = analytics.deduplicate_cash_accounts(rows)
        counts = Counter(row.get("name") for row in accounts if isinstance(row, dict))
        additions = []
        for row in accounts:
            identity = analytics.cash_identity(row)
            if (
                not identity
                or f"{resource_id}_cash_{identity}" in runtime_data.device_sensor_claims
            ):
                continue
            name = row.get("name")
            if name and counts[name] == 1 and identity != name:
                _migrate_item_registry(hass, entry, resource_id, "cash", name, identity)
            label = name or identity
            if name and counts[name] > 1:
                label = f"{name} ({identity})"
            for description in CASH_SENSOR_DESCRIPTIONS:
                suffix = "cash balance" if description.sub_key == "value" else description.name
                display = f"{label} {suffix}"
                additions.append(
                    SharesightSensor(
                        description,
                        entry,
                        coordinator,
                        local_currency,
                        portfolio_id,
                        edge,
                        local_name=identity,
                        display_name=display,
                        item_label=label,
                    )
                )
                cash_sensors.append(display)
        return additions

    sensors.extend(discover_cash(report.get("cash_accounts")))

    discovered_brokers: set[str] = set()

    def discover_brokers():
        """Create only brokers returned by the user's optional grouping report."""
        rows = coordinator.data.get("broker_allocation")
        if not entry.options.get(CONF_ENABLE_BROKER_ALLOCATION, False) or not isinstance(
            rows, list
        ):
            return []
        additions = []
        for row in rows:
            if not isinstance(row, dict) or row.get("id") in (None, "") or not row.get("name"):
                continue
            identity = str(row["id"])
            if identity in discovered_brokers:
                continue
            for description in BROKER_SENSOR_DESCRIPTIONS:
                additions.append(
                    SharesightSensor(
                        description,
                        entry,
                        coordinator,
                        local_currency,
                        portfolio_id,
                        edge,
                        local_name=identity,
                        display_name=f"{row['name']} {description.name}",
                        item_label=row["name"],
                    )
                )
            discovered_brokers.add(identity)
        return additions

    sensors.extend(discover_brokers())

    # Create per-holding individual sensors.  This family is by far the
    # biggest contributor to the entity count (about 31 entities per
    # holding), so users who only want portfolio-level figures can switch
    # the whole thing off in the options.  Existing entities are left in
    # the registry rather than deleted, so turning it back on restores them
    # with their history intact.
    create_holding_entities = entry.options.get(
        CONF_ENABLE_HOLDING_ENTITIES, DEFAULT_ENABLE_HOLDING_ENTITIES
    )

    def discover_holdings(rows):
        """Create one entity family per stable holding across initial and later polls."""
        if not create_holding_entities:
            return []
        additions = []
        aliases = analytics.holding_aliases(rows)
        for holding in rows:
            identity = analytics.holding_identity(holding)
            symbol = _get_holding_symbol(holding)
            if not symbol or not identity or identity in runtime_data.discovered_holdings:
                continue
            if aliases.get(symbol) == identity:
                _migrate_holding_registry(hass, entry, resource_id, symbol, identity)
            label = analytics.market_qualified_symbol(holding) or symbol
            if aliases.get(label) is None:
                label = f"{label} ({identity})"
            currency = analytics.holding_currency(holding) or local_currency
            for description in ALL_HOLDING_DESCRIPTIONS:
                additions.append(
                    SharesightSensor(
                        description,
                        entry,
                        coordinator,
                        _holding_sensor_currency(description, currency, local_currency),
                        portfolio_id,
                        edge,
                        local_name=identity,
                        display_name=f"{label} {description.sub_key.replace('_', ' ')}",
                        holding_label=label,
                        entity_picture=_holding_logo(holding)
                        if description.sub_key == "value"
                        else None,
                    )
                )
            runtime_data.discovered_holdings.add(identity)
        return additions

    holdings_data = coordinator.data.get("holdings", {})
    if isinstance(holdings_data, dict):
        sensors.extend(discover_holdings(holdings_data.get("holdings") or []))

    # Portfolio sector/industry allocation + account + watchlist + analytics
    # devices.  These are fixed sensor sets (no per-item fan-out).  Analytics
    # is derived every poll at zero API cost, so it is always created.
    # VALUE_TREND reads the slow-tier value series.
    for sensor in (
        SECTOR_SENSOR_DESCRIPTIONS
        + ACCOUNT_SENSOR_DESCRIPTIONS
        + WATCHLIST_SENSOR_DESCRIPTIONS
        + ANALYTICS_SENSOR_DESCRIPTIONS
        + VALUE_TREND_SENSOR_DESCRIPTIONS
    ):
        sensors.append(
            SharesightSensor(sensor, entry, coordinator, local_currency, portfolio_id, edge)
        )
    # Dynamic per-watchlist-instrument price + day-change sensors (W1) — one set
    # per watched instrument (capped), sharing the single watchlist device.
    discovered_watchlist = set()

    def discover_watchlist():
        additions = []
        listings, aliases = _watchlist_index(coordinator)
        for key, row in list(listings.items())[:WATCHLIST_INSTRUMENT_CAP]:
            if key in discovered_watchlist:
                continue
            symbol = analytics.holding_symbol(row)
            label = analytics.market_qualified_symbol(row) or symbol
            if aliases.get(label) is None:
                label = f"{symbol} ({key})"
            compatible = [
                name for name in (symbol, _slug_symbol(symbol)) if aliases.get(name) == key
            ]
            for description in WATCHLIST_INSTRUMENT_SENSOR_DESCRIPTIONS:
                additions.append(
                    SharesightSensor(
                        description,
                        entry,
                        coordinator,
                        _watchlist_currency(row),
                        portfolio_id,
                        edge,
                        local_name=key,
                        display_name=f"Watchlist {label} {description.name}",
                        watchlist_label=label,
                        watchlist_legacy_keys=compatible,
                    )
                )
            discovered_watchlist.add(key)
        return additions

    sensors.extend(discover_watchlist())

    # Dynamic per-label value + percent sensors (W7) in the "labels" device
    # group.  Gated on the coordinator emitting label_allocation (present only
    # when at least one holding carries a label).
    label_sensors: list[str] = []
    label_allocation = coordinator.data.get("label_allocation")
    if isinstance(label_allocation, list):
        for label_entry in label_allocation:
            if not isinstance(label_entry, dict):
                continue
            label_name = label_entry.get("label")
            if not label_name:
                continue
            for label_sensor in LABEL_SENSOR_DESCRIPTIONS:
                display_name = f"{label_name} {label_sensor.name}"
                uid = f"{resource_id}_label_{label_name}_{label_sensor.key}_{APP_VERSION}"
                if uid in seen_unique_ids:
                    continue
                seen_unique_ids.add(uid)
                sensors.append(
                    SharesightSensor(
                        label_sensor,
                        entry,
                        coordinator,
                        local_currency,
                        portfolio_id,
                        edge,
                        0,
                        label_name,
                        display_name,
                    )
                )
                label_sensors.append(display_name)

    async_add_entities(sensors)

    # Named markets and cash accounts can appear after platform setup.
    created_names: set[str] = runtime_data.created_unique_ids
    created_names.update(market_sensors)
    created_names.update(cash_sensors)
    created_names.update(label_sensors)

    @callback
    def update_sensors() -> None:
        """Discover new markets/cash accounts/holdings after a coordinator refresh."""
        _LOGGER.debug("Checking for new market/cash/holding sensors")
        # This listener is detached via entry.async_on_unload below, so it never
        # fires after the entry unloads; read the coordinator captured at setup.
        update_coordinator: SharesightCoordinator = coordinator
        if not update_coordinator.data:
            return
        update_report = update_coordinator.data.get("report", {})

        # Deduplicate by group_name when checking for new markets
        seen_update_markets: set[str] = set()
        __update_index_market = 0
        for update_market in update_report.get("sub_totals", []):
            __local_name = update_market.get("group_name", "Unknown Market")
            if __local_name in seen_update_markets:
                __update_index_market += 1
                continue
            seen_update_markets.add(__local_name)
            for update_market_sensor in MARKET_SENSOR_DESCRIPTIONS:
                update_display_name = (
                    f"{__local_name} {update_market_sensor.sub_key.replace('_', ' ')}"
                )
                if update_display_name not in created_names:
                    local_market_currency = local_currency
                    update_new_sensor = SharesightSensor(
                        update_market_sensor,
                        entry,
                        update_coordinator,
                        local_market_currency,
                        portfolio_id,
                        edge,
                        __update_index_market,
                        __local_name,
                        update_display_name,
                    )
                    async_add_entities([update_new_sensor])
                    market_sensors.append(update_display_name)
                    created_names.add(update_display_name)
            __update_index_market += 1

        if additions := discover_cash(update_report.get("cash_accounts")):
            created_names.update(entity._name for entity in additions)
            async_add_entities(additions)
        if additions := discover_brokers():
            async_add_entities(additions)

        # Benchmark sensors appear once the user configures a benchmark
        if _has_benchmark_data(update_coordinator.data) and not benchmark_added:
            new_benchmark_sensors = []
            for benchmark_sensor in BENCHMARK_SENSOR_DESCRIPTIONS:
                new_benchmark_sensors.append(
                    SharesightSensor(
                        benchmark_sensor,
                        entry,
                        update_coordinator,
                        local_currency,
                        portfolio_id,
                        edge,
                    )
                )
                benchmark_added.append(str(benchmark_sensor.name))
            async_add_entities(new_benchmark_sensors)

        # All-time sensors appear once the public performance window is present.
        if _has_totals_data(update_coordinator.data) and not totals_added:
            new_totals_sensors = []
            for totals_sensor in TOTALS_SENSOR_DESCRIPTIONS:
                new_totals_sensors.append(
                    SharesightSensor(
                        totals_sensor, entry, update_coordinator, local_currency, portfolio_id, edge
                    )
                )
                totals_added.append(str(totals_sensor.name))
            async_add_entities(new_totals_sensors)

        holdings = update_coordinator.data.get("holdings")
        if isinstance(holdings, dict) and (
            additions := discover_holdings(holdings.get("holdings") or [])
        ):
            async_add_entities(additions)

        if new_listings := discover_watchlist():
            async_add_entities(new_listings)

        # New labels (per-label value + percent sensors, W7).  Gated on the
        # coordinator emitting label_allocation, so a portfolio that only later
        # gains a label grows the "labels" device on the first poll it appears.
        __update_label_allocation = update_coordinator.data.get("label_allocation")
        if isinstance(__update_label_allocation, list):
            for __label_entry in __update_label_allocation:
                if not isinstance(__label_entry, dict):
                    continue
                __label_name = __label_entry.get("label")
                if not __label_name:
                    continue
                for label_sensor in LABEL_SENSOR_DESCRIPTIONS:
                    __label_display = f"{__label_name} {label_sensor.name}"
                    # Dedupe on the computed unique_id (as setup does): distinct
                    # labels can slugify to the same token, so a display-name
                    # guard would let a colliding unique_id through.
                    __label_uid = (
                        f"{resource_id}_label_{__label_name}_{label_sensor.key}_{APP_VERSION}"
                    )
                    if __label_uid not in seen_unique_ids:
                        seen_unique_ids.add(__label_uid)
                        async_add_entities(
                            [
                                SharesightSensor(
                                    label_sensor,
                                    entry,
                                    update_coordinator,
                                    local_currency,
                                    portfolio_id,
                                    edge,
                                    0,
                                    __label_name,
                                    __label_display,
                                )
                            ]
                        )
                        label_sensors.append(__label_display)

    # Piggy-back on the coordinator's own update cycle rather than running a
    # second time interval.  New markets/holdings appear as soon as the next
    # successful poll brings them in.  entry.async_on_unload detaches the
    # listener when the entry unloads (runtime-data / async-on-unload, Bronze).
    entry.async_on_unload(coordinator.async_add_listener(update_sensors))


# Families whose values come from a single optional endpoint.  When that
# endpoint is parked on its backoff (and its last good payload has aged
# out of the carry-forward cache) the key is simply absent, and reporting
# Unknown forever is less honest than going unavailable.
# Allocation payloads all share the same {breakdown: [...]} shape, so one
# ranked-lookup branch serves every axis.  The value is the prefix its
# sensor keys use (sector_1_name, currency_2_percent, ...).
_ALLOCATION_PREFIXES = {
    "sector_allocation": "sector",
    "industry_allocation": "industry",
    "currency_allocation": "currency",
    "type_allocation": "instrument_type",
}

_BACKING_KEYS = {
    "user_setting": "user_setting",
    "index_comparison": "index_comparison",
    "investment_maturities": "investment_maturities",
    "broker_allocation": "broker_allocation",
    "contributions": "cash_account_transactions",
    "cash_account_transactions": "cash_account_transactions",
    "trades": "trades",
    "daily": "one-day",
    "weekly": "one-week",
    "financial_year": "financial-year",
    "monthly": "one-month",
    "ytd": "ytd",
    "totals": "all_time",
    "three-month": "three-month",
    "six-month": "six-month",
    "one-year": "one-year",
    "three-year": "three-year",
    "five-year": "five-year",
    "watchlist": "watchlist",
    "value_trend": "value_series",
    "value_analytics": "value_series",
    "my_user": "my_user",
    "benchmark": "benchmark",
    "watchlist_instrument": "watchlist",
}

# Derived CGT analytics are split across two independent optional reports.  A
# present ``cgt_analytics`` dict is not proof that either report succeeded: the
# coordinator deliberately builds that dict on every poll so downstream code
# can read it defensively.  Track the real source for each published metric so
# an absent report makes the entity Unavailable, while a present report whose
# individual field is null remains Available/Unknown.
_CGT_ANALYTICS_SOURCE_KEYS = {
    "claimable_loss": "capital_gains",
    "short_term_losses": "capital_gains",
    "long_term_losses": "capital_gains",
    "cgt_concession_rate": "capital_gains",
    "largest_loss_symbol": "unrealised_cgt",
    "largest_loss_amount": "unrealised_cgt",
    "harvestable_loss": "unrealised_cgt",
    "harvestable_parcel_count": "unrealised_cgt",
}

_HOLDING_OPTIONAL_SOURCE_KEYS = {
    "holding_fundamental": "user_instruments",
    "holding_income": "payouts",
    "holding_trade": "trades",
}

# Per-holding "fundamental" fields that live on the required holding row's own
# instrument block rather than on the optional user_instruments feed.  Their
# sensors stay available while that feed is parked.
_EMBEDDED_FUNDAMENTAL_SUB_KEYS = frozenset(
    {"currency_code", "sector", "industry", "instrument_type"}
)


class SharesightSensor(SharesightBaseEntity, SensorEntity):
    """One Sharesight figure, read straight from the coordinator payload."""

    # Attributes that are large, change on every poll, or both.  Home
    # Assistant's recorder writes every attribute into the database on
    # every state change, so a 3 KB ranked-holdings blob written every
    # five minutes is roughly 850 KB a day of history nobody queries.
    # These stay live in the state machine (templates and dashboards see
    # them exactly as before) but are no longer persisted.
    _unrecorded_attributes = frozenset(
        {
            "holdings",
            "top_gainers",
            "top_losers",
            "all_upcoming",
            "breakdown",
            "articles",
            "series",
            "by_month",
            "parcels",
            "closed_positions",
        }
    )

    def __init__(
        self,
        sensor,
        entry,
        coordinator,
        currency,
        portfolio_id,
        edge,
        index=0,
        local_name="",
        display_name="",
        entity_picture=None,
        holding_label=None,
        watchlist_label=None,
        watchlist_legacy_keys=None,
        item_label=None,
    ):
        super().__init__(coordinator, portfolio_id, edge)
        # Sharesight ships a logo for every instrument; using it as the
        # entity picture turns a wall of identical sensor icons into
        # something recognisable at a glance.
        self._attr_entity_picture = entity_picture
        self._state_class = sensor.state_class
        self._coordinator = coordinator
        self._entity_category = sensor.entity_category
        # Use display_name if provided, otherwise use sensor.name
        self._name = display_name if display_name else str(sensor.name)
        self._extension_key = sensor.extension_key
        self._index = index
        self._suggested_display_precision = sensor.suggested_display_precision
        self._key = sensor.key
        self._icon = sensor.icon
        self._entry = entry
        self._device_class = sensor.device_class
        self._sub_key = sensor.sub_key
        self._device_group = getattr(sensor, "device_group", "portfolio")
        self._local_name = local_name
        self._currency_code = currency

        # Modern HA naming: the display name is the device name plus this
        # description's translated entity name.  entity_id is still hand-assigned
        # below (slug of self._name), so switching to translations renames no
        # existing entity.  Per-item families that share one device with their
        # siblings (watchlist instruments and labels) carry
        # the varying item in the name through a per-entity placeholder; the
        # per-item-device families (market/cash/holding) need none because their
        # own device already names the item.
        self._attr_translation_key = sensor.translation_key
        if self._sub_key == "watchlist_instrument":
            self._attr_translation_placeholders = {"code": watchlist_label or local_name}
        elif self._sub_key == "label_allocation":
            self._attr_translation_placeholders = {"label": local_name}
        elif self._sub_key == "broker_allocation":
            self._attr_translation_placeholders = {"broker": item_label or local_name}
        elif self._device_group == "extended":
            self._attr_translation_placeholders = {
                "period": {
                    "three-month": "3 Month",
                    "six-month": "6 Month",
                    "one-year": "1 Year",
                    "three-year": "3 Year",
                    "five-year": "5 Year",
                }.get(self._sub_key, str(self._sub_key))
            }

        self._attr_entity_registry_enabled_default = sensor.entity_registry_enabled_default

        if sensor.native_unit_of_measurement == CURRENCY_DOLLAR:
            self._native_unit_of_measurement = currency
            self._uses_portfolio_currency = not (
                (
                    sensor.device_group == "holding"
                    and (sensor.key, sensor.sub_key) in _INSTRUMENT_CURRENCY_RECIPES
                )
                or sensor.sub_key == "watchlist_instrument"
            )
        else:
            self._native_unit_of_measurement = sensor.native_unit_of_measurement
            self._uses_portfolio_currency = False

        # HA's slugifier transliterates non-ASCII text and strips unsupported
        # code points. Keep a non-empty fallback for emoji-only labels/names.
        name_slug = slugify(self._name) or slugify(str(self._key)) or "sharesight"
        resource_slug = slugify(self._resource_id) or "portfolio"
        base_entity_id = f"{name_slug}_{resource_slug}"
        self.entity_id = f"sensor.{base_entity_id}"

        # edge_name / base_model mirror the base class's edge infix and are
        # consumed unchanged by the device_group_config table and the dynamic
        # market/cash/holding branches below.  The configuration URL now comes
        # from the base class (self._make_device_info), so the local edge_url /
        # base_config_url are no longer needed here.
        edge_name = self._edge_name
        base_model = f"Sharesight{edge_name}API"

        # Device group labels and identifiers for separate HA devices
        device_group_config = {
            "portfolio": {
                "name": f"Sharesight{edge_name}Portfolio {self._portfolio_id}",
                "identifier": f"{self._resource_id}_portfolio",
                "model": f"{base_model} - Portfolio",
            },
            "daily": {
                "name": f"Sharesight{edge_name}Daily Performance",
                "identifier": f"{self._resource_id}_daily",
                "model": f"{base_model} - Daily Performance",
            },
            "weekly": {
                "name": f"Sharesight{edge_name}Weekly Performance",
                "identifier": f"{self._resource_id}_weekly",
                "model": f"{base_model} - Weekly Performance",
            },
            "financial_year": {
                "name": f"Sharesight{edge_name}Financial Year",
                "identifier": f"{self._resource_id}_financial_year",
                "model": f"{base_model} - Financial Year",
            },
            "holdings": {
                "name": f"Sharesight{edge_name}Holdings",
                "identifier": f"{self._resource_id}_holdings",
                "model": f"{base_model} - Holdings",
            },
            "income": {
                "name": f"Sharesight{edge_name}Income",
                "identifier": f"{self._resource_id}_income",
                "model": f"{base_model} - Income",
            },
            "diversity": {
                "name": f"Sharesight{edge_name}Diversity",
                "identifier": f"{self._resource_id}_diversity",
                "model": f"{base_model} - Diversity",
            },
            "trades": {
                "name": f"Sharesight{edge_name}Trades",
                "identifier": f"{self._resource_id}_trades",
                "model": f"{base_model} - Trades",
            },
            "contributions": {
                "name": f"Sharesight{edge_name}Contributions",
                "identifier": f"{self._resource_id}_contributions",
                "model": f"{base_model} - Contributions",
            },
            "monthly": {
                "name": f"Sharesight{edge_name}Monthly Performance",
                "identifier": f"{self._resource_id}_monthly",
                "model": f"{base_model} - Monthly Performance",
            },
            "ytd": {
                "name": f"Sharesight{edge_name}YTD Performance",
                "identifier": f"{self._resource_id}_ytd",
                "model": f"{base_model} - YTD Performance",
            },
            "tax": {
                "name": f"Sharesight{edge_name}Tax (CGT)",
                "identifier": f"{self._resource_id}_tax",
                "model": f"{base_model} - Capital Gains Tax",
            },
            "benchmark": {
                "name": f"Sharesight{edge_name}Benchmark",
                "identifier": f"{self._resource_id}_benchmark",
                "model": f"{base_model} - Benchmark",
            },
            "sector": {
                "name": f"Sharesight{edge_name}Sector Allocation",
                "identifier": f"{self._resource_id}_sector",
                "model": f"{base_model} - Sector Allocation",
            },
            "account": {
                "name": f"Sharesight{edge_name}Account",
                "identifier": f"{self._resource_id}_account",
                "model": f"{base_model} - Account",
            },
            "watchlist": {
                "name": f"Sharesight{edge_name}Watchlist",
                "identifier": f"{self._resource_id}_watchlist",
                "model": f"{base_model} - Watchlist",
            },
            "extended": {
                "name": f"Sharesight{edge_name}Extended Performance",
                "identifier": f"{self._resource_id}_extended_performance",
                "model": f"{base_model} - Extended Performance",
            },
            "analytics": {
                "name": f"Sharesight{edge_name}Analytics",
                "identifier": f"{self._resource_id}_analytics",
                "model": f"{base_model} - Analytics",
            },
            "totals": {
                "name": f"Sharesight{edge_name}Portfolio Totals",
                "identifier": f"{self._resource_id}_totals",
                "model": f"{base_model} - Portfolio Totals",
            },
            "labels": {
                "name": f"Sharesight{edge_name}Labels",
                "identifier": f"{self._resource_id}_labels",
                "model": f"{base_model} - Labels",
            },
        }

        if self._device_group == "market" and local_name:
            device_id = f"{self._resource_id}_market_{local_name}"
            device_name = f"Sharesight{edge_name}{local_name}"
            device_model = f"{base_model} - Market: {local_name}"
        elif self._device_group == "cash" and local_name:
            device_id = f"{self._resource_id}_cash_{local_name}"
            device_name = f"Sharesight{edge_name}Cash: {item_label or local_name}"
            device_model = f"{base_model} - Cash: {item_label or local_name}"
        elif self._device_group == "holding" and local_name:
            device_id = f"{self._resource_id}_holding_{local_name}"
            device_name = f"Sharesight{edge_name}Holding: {holding_label or local_name}"
            device_model = f"{base_model} - Holding: {holding_label or local_name}"
        else:
            cfg = device_group_config.get(self._device_group, device_group_config["portfolio"])
            device_id = cfg["identifier"]
            device_name = cfg["name"]
            device_model = cfg["model"]

        self._attr_device_info = self._make_device_info(
            identifier=device_id, name=device_name, model=device_model
        )

        # Identity must never depend on whether a live response contains a field.
        # Prefer one deterministic recipe, while adopting either historical
        # variant already owned by this entry so recorder history is preserved.
        prefix = self._resource_id
        self._state = None
        if self._extension_key == "Extension":
            candidates = [f"{prefix}_{self._sub_key}_{self._key}_{APP_VERSION}"]
        elif self._key == "holdings_list" or self._key in (
            "holding_fundamental",
            "holding_income",
            "holding_trade",
        ):
            candidates = [
                f"{prefix}_holding_{local_name}_{self._sub_key}_{self._key}_{APP_VERSION}"
            ]
        elif self._sub_key == "watchlist_instrument":
            canonical = f"{prefix}_watchlist_{local_name}_{self._key}_{APP_VERSION}"
            candidates = [canonical]
            if watchlist_legacy_keys is None:
                candidates.append(
                    f"{prefix}_watchlist_{_slug_symbol(local_name)}_{self._key}_{APP_VERSION}"
                )
            else:
                registry = er.async_get(coordinator.hass)
                if registry.async_get_entity_id("sensor", DOMAIN, canonical) is None:
                    for legacy in watchlist_legacy_keys:
                        old = f"{prefix}_watchlist_{legacy}_{self._key}_{APP_VERSION}"
                        entity_id = registry.async_get_entity_id("sensor", DOMAIN, old)
                        if (
                            entity_id
                            and registry.async_get(entity_id).config_entry_id == entry.entry_id
                        ):
                            registry.async_update_entity(entity_id, new_unique_id=canonical)
                            break
        elif self._sub_key == "broker_allocation":
            candidates = [f"{prefix}_broker_{local_name}_{self._key}_{APP_VERSION}"]
        elif self._sub_key == "label_allocation":
            candidates = [
                f"{prefix}_label_{local_name}_{self._key}_{APP_VERSION}",
                f"{prefix}_label_{_slug_symbol(local_name)}_{self._key}_{APP_VERSION}",
            ]
        elif local_name and ("sub_totals" in self._key or "cash_accounts" in self._key):
            candidates = [f"{prefix}_{local_name}_{self._sub_key}_{self._key}_{APP_VERSION}"]
        elif self._sub_key in (
            "sector_allocation",
            "industry_allocation",
            "my_user",
            "watchlist",
            "value_trend",
            "user_setting",
            "portfolio_detail",
        ):
            candidates = [f"{prefix}_{self._sub_key}_{self._key}_{APP_VERSION}"]
        elif self._sub_key == "report":
            candidates = [
                f"{prefix}_{self._key}_{APP_VERSION}",
                f"{prefix}_report_{self._key}_{APP_VERSION}",
            ]
        else:
            namespace = self._sub_key or self._device_group or "sensor"
            candidates = [
                f"{prefix}_{namespace}_{self._key}_{APP_VERSION}",
                # Historical success-path recipe. Adopt it only if a registry
                # row already exists and no other entity in this setup claimed
                # it first; never mint it for a new entity.
                f"{prefix}_{self._key}_{APP_VERSION}",
            ]
        self._unique_id = self._registered_unique_id(candidates)
        if self._device_group in {"market", "cash", "holding"}:
            claims = getattr(getattr(entry, "runtime_data", None), "device_sensor_claims", None)
            if claims is not None:
                claims.setdefault(device_id, {})[self._unique_id] = self._name

    def _registered_unique_id(self, candidates: list[str]) -> str:
        """Use an existing historical candidate owned by this entry, if any."""
        runtime_data = getattr(self._entry, "runtime_data", None)
        claimed: set[str] = getattr(runtime_data, "claimed_sensor_unique_ids", set())
        hass = getattr(self._coordinator, "hass", None)
        entry_id = getattr(self._entry, "entry_id", None)
        if hass is not None and entry_id is not None:
            registry = er.async_get(hass)
            for candidate in candidates:
                if candidate in claimed:
                    continue
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, candidate)
                if entity_id is None:
                    continue
                registry_entry = registry.async_get(entity_id)
                if registry_entry is not None and registry_entry.config_entry_id == entry_id:
                    claimed.add(candidate)
                    return candidate

        canonical = candidates[0]
        if canonical in claimed:
            raise ValueError(f"Duplicate Sharesight sensor unique_id: {canonical}")
        claimed.add(canonical)
        return canonical

    def _report_sub_entry(self) -> dict | None:
        """This market or cash sensor's row, matched by stable identity.

        A row's position in the array is not stable: exiting a market or
        closing a cash account shortens it, and a sensor created beforehand
        would then read whichever row slid into its old slot — a market device
        silently reporting a different market's value.  Match on the name the
        sensor was created with, falling back to the creation-time index only
        for payloads whose rows carry no name at all.  None means the item is
        gone, which ``available`` turns into an unavailable entity.
        """
        report = self._coordinator.data.get("report") or {}
        rows = report.get(self._key) or []
        if self._key == "cash_accounts":
            return next(
                (row for row in rows if analytics.cash_identity(row) == self._local_name), None
            )
        name_field = "group_name" if self._key == "sub_totals" else "name"
        named = [row for row in rows if isinstance(row, dict) and row.get(name_field)]
        if named:
            return next((row for row in named if row[name_field] == self._local_name), None)
        if isinstance(self._index, int) and 0 <= self._index < len(rows):
            row = rows[self._index]
            return row if isinstance(row, dict) else None
        return None

    def _dynamic_item_present(self) -> bool | None:
        """Whether this entity's dynamically-discovered item still exists.

        Every per-item family — holding, market, cash account, watchlist
        instrument, label — is discovered from a list in the
        coordinator payload, and any of them can disappear: a holding sold, a
        market exited, an account closed, an instrument dropped from the
        watchlist, a label removed from the last holding carrying it.

        True when the item is still listed, False when the list is present but
        no longer contains it, and None when this entity belongs to no per-item
        family or the source list is missing entirely — a failed or parked
        endpoint must never be read as "every item vanished".
        """
        if not self._local_name:
            return None
        data = self._coordinator.data
        if self._sub_key == "broker_allocation":
            return self._broker_row() is not None
        if self._device_group == "holding":
            holdings_data = data.get("holdings")
            if not isinstance(holdings_data, dict) or not isinstance(
                holdings_data.get("holdings"), list
            ):
                return None
            return self._local_name in _holding_index(self._coordinator)
        if self._device_group in ("market", "cash"):
            report = data.get("report")
            if not isinstance(report, dict) or not isinstance(report.get(self._key), list):
                return None
            rows = report[self._key]
            if self._device_group == "cash":
                return self._report_sub_entry() is not None
            name_field = "group_name" if self._key == "sub_totals" else "name"
            names = {
                row.get(name_field) for row in rows if isinstance(row, dict) and row.get(name_field)
            }
            if rows and not names:
                # Some legacy responses omitted names. We cannot safely map a
                # specific entity to those rows, so keep availability unknown.
                return None
            return self._local_name in names
        if self._sub_key == "watchlist_instrument":
            watchlist = data.get("watchlist")
            if not isinstance(watchlist, dict) or not isinstance(watchlist.get("watchlist"), list):
                return None
            listings, _ = _watchlist_index(self._coordinator)
            return self._local_name in listings
        if self._sub_key == "label_allocation":
            # The coordinator emits this list on every poll its analytics run,
            # so an empty list is meaningful here: the label is gone.
            allocation = data.get("label_allocation")
            if not isinstance(allocation, list):
                return None
            return any(
                isinstance(entry, dict) and entry.get("label") == self._local_name
                for entry in allocation
            )
        return None

    def _broker_row(self):
        """Find a broker by exact ID even when the report order changes."""
        rows = self._coordinator.data.get("broker_allocation")
        if not isinstance(rows, list):
            return None
        return next(
            (
                row
                for row in rows
                if isinstance(row, dict) and str(row.get("id")) == self._local_name
            ),
            None,
        )

    def _optional_source_present(self) -> bool | None:
        """Whether this entity's optional source returned a usable block.

        ``None`` means the entity is not backed by one of the independently
        optional endpoint families handled here.  ``True`` only means the
        source response itself exists; an individual null field is still a
        valid Available/Unknown state rather than an endpoint failure.
        """
        source_key: str | None = None
        if self._sub_key == "trades":
            return _trades_for_metrics(self._coordinator) is not None
        if getattr(self._coordinator, "startup_pending", False):
            if self._sub_key == "portfolio_analytics":
                if self._key in {
                    "pe_coverage_percent",
                    "weighted_pe",
                    "price_timestamp_coverage_percent",
                    "stale_price_count",
                }:
                    return "user_instruments" in self._coordinator.data
                if self._key in {"yield_coverage_percent", "weighted_yield"}:
                    return "payouts" in self._coordinator.data
            if self._sub_key == "income_report" and "income_report" not in self._coordinator.data:
                return False
        if self._sub_key == "investment_maturities":
            return isinstance(self._coordinator.data.get(self._sub_key), list)
        if self._sub_key == "index_comparison":
            return isinstance(self._coordinator.data.get(self._sub_key), dict)
        if self._sub_key == "income_report":
            income = self._coordinator.data.get("income_report") or {}
            if self._key == "dividends_received_cash":
                source_key = "cash_account_transactions"
            elif self._key in {
                "next_dividend_amount",
                "next_dividend_symbol",
                "next_dividend_date",
                "announced_income",
                "days_to_next",
                "upcoming_dividends_count",
            }:
                return income.get(
                    "upcoming_payouts_complete", income.get("upcoming_payouts_available")
                )
            elif self._key in {
                "forward_annual_income",
                "forward_yield_percent",
                "income_30d",
                "income_90d",
            }:
                return income.get("payouts_available") and income.get(
                    "upcoming_payouts_complete", income.get("upcoming_payouts_available")
                )
            else:
                return income.get("payouts_available")
        elif self._sub_key in ("capital_gains", "unrealised_cgt"):
            source_key = self._sub_key
        elif self._sub_key == "cgt_analytics":
            source_key = _CGT_ANALYTICS_SOURCE_KEYS.get(self._key)
        elif self._key in _HOLDING_OPTIONAL_SOURCE_KEYS:
            # Currency is embedded in the required holding row and remains
            # useful even when the optional user-instruments feed is absent.
            if (
                self._key == "holding_fundamental"
                and self._sub_key in _EMBEDDED_FUNDAMENTAL_SUB_KEYS
            ):
                return None
            source_key = _HOLDING_OPTIONAL_SOURCE_KEYS[self._key]

        if source_key is None:
            return None
        payload = self._coordinator.data.get(source_key)
        return isinstance(payload, dict) and "error" not in payload

    @property
    def native_value(self):
        """The sensor's value, coerced to what its device class requires.

        Home Assistant demands a real ``date`` for SensorDeviceClass.DATE
        and a timezone-aware ``datetime`` for TIMESTAMP, while every
        Sharesight payload carries them as ISO strings.  Converting in one
        place keeps the thirty-odd value branches free of parsing, and the
        published state string is unchanged either way.
        """
        value = self._raw_native_value()
        if self._state_class is not None and value is not None:
            # Recorder statistics require a finite numeric state.  Normalise
            # numeric strings/Decimals from API payloads and fail closed on
            # booleans, NaN, infinities, or malformed values before HA writes
            # a bad state and suppresses that statistic.
            if isinstance(value, bool):
                return None
            try:
                numeric_value = float(value)
            except TypeError, ValueError:
                return None
            if not math.isfinite(numeric_value):
                return None
            if not isinstance(value, (int, float)):
                value = numeric_value
        if value is None or self._device_class is None:
            return value
        if self._device_class == SensorDeviceClass.DATE:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            parsed = dt_util.parse_date(str(value)[:10])
            return parsed
        if self._device_class == SensorDeviceClass.TIMESTAMP:
            if isinstance(value, datetime):
                return dt_util.as_utc(value) if value.tzinfo else None
            parsed = dt_util.parse_datetime(str(value))
            return dt_util.as_utc(parsed) if parsed and parsed.tzinfo else None
        return value

    def _raw_native_value(self):
        """The value straight off the coordinator payload."""
        try:
            data = self._coordinator.data
            if getattr(self._coordinator, "startup_pending", False) and not self.available:
                return None
            if self._sub_key == "index_comparison":
                return (data.get("index_comparison") or {}).get(self._key)
            if self._sub_key == "broker_allocation":
                row = self._broker_row()
                return row.get(self._key.removeprefix("broker_")) if row else None
            if self._sub_key == "investment_maturities":
                rows = data.get("investment_maturities")
                if not isinstance(rows, list):
                    return None
                today = self._coordinator.current_date
                days = [date.fromisoformat(row["maturity_date"]) for row in rows]
                if self._key == "next_investment_maturity":
                    return min((day for day in days if day >= today), default=None)
                horizon = 30 if self._key == "upcoming_maturities_30d" else 90
                return sum(0 <= (day - today).days <= horizon for day in days)
            if self._key == "start_value":
                report = data.get(self._sub_key) or {}
                if (explicit := _finite_float(report.get("start_value"))) is not None:
                    return explicit
                # The dated close is validated for this window by the coordinator.
                # A sampled chart may still carry a provisional close.
                values = data.get("opening_values") or {}
                if (verified := _finite_float(values.get(self._sub_key))) is not None:
                    return verified
                return analytics.opening_valuation(
                    report,
                    data.get("value_series"),
                    self._coordinator.current_date,
                    self._coordinator.portfolio_currency,
                )
            if self._extension_key == "Extension":
                # Used for one-day, one-week, one-month, ytd and current financial year
                data = self._coordinator.data.get(self._sub_key, {})
                if not data or not isinstance(data, dict):
                    return None
                if self._key == "annualised_return_percent":
                    return _calculate_annualised_percent(
                        data.get("total_gain_percent"),
                        data.get("start_date"),
                        data.get("end_date"),
                        bool(data.get("percentages_annualised", False)),
                    )
                if self._key == "end_value":
                    value = data.get("value")
                    if value is not None:
                        try:
                            return round(float(value), 2)
                        except ValueError, TypeError:
                            pass
                    return None
                return data.get(self._key)
            elif (
                self._sub_key == "report"
                and self._key != "sub_totals"
                and self._key != "cash_accounts"
            ):
                # Used for direct report fields (cost_base, unrealised_gain, etc.)
                report_data = self._coordinator.data.get("report", {})

                # Try exact key first
                if self._key in report_data:
                    val = report_data[self._key]
                    # Don't return list/dict values as sensor state
                    if not isinstance(val, (list, dict)):
                        return val

                # Compute derived fields from available report data
                try:
                    if self._key == "cost_base":
                        value = report_data.get("value")
                        capital_gain = report_data.get("capital_gain")
                        if value is not None and capital_gain is not None:
                            return round(float(value) - float(capital_gain), 2)
                        # Fallback: try summing from holdings
                        holdings_data = self._coordinator.data.get("holdings", {})
                        holdings_list = (
                            holdings_data.get("holdings", [])
                            if isinstance(holdings_data, dict)
                            else []
                        )
                        if holdings_list:
                            total_cost = 0
                            for h in holdings_list:
                                for f in ("cost_base", "cost_basis", "cost"):
                                    cv = h.get(f)
                                    if cv is not None:
                                        try:
                                            total_cost += float(cv)
                                        except ValueError, TypeError:
                                            pass
                                        break
                            if total_cost:
                                return round(total_cost, 2)
                        return None

                    elif self._key == "unrealised_gain":
                        capital_gain = report_data.get("capital_gain")
                        if capital_gain is not None:
                            return round(float(capital_gain), 2)
                        return None

                    elif self._key == "unrealised_gain_percent":
                        capital_gain_percent = report_data.get("capital_gain_percent")
                        if capital_gain_percent is not None:
                            return round(float(capital_gain_percent), 2)
                        return None

                    elif self._key == "annualised_return_percent":
                        return _calculate_annualised_percent(
                            report_data.get("total_gain_percent"),
                            report_data.get("start_date"),
                            report_data.get("end_date"),
                            bool(report_data.get("percentages_annualised", False)),
                        )
                    elif self._key in ("cash_accounts_count", "total_cash_value"):
                        cash_summary = _get_cash_accounts_summary(report_data)
                        return cash_summary.get(self._key)
                    elif self._key == "market_count":
                        return len(report_data.get("sub_totals", []))
                    elif self._key in (
                        "largest_market_name",
                        "largest_market_value",
                        "largest_market_percent",
                    ):
                        sub_totals = report_data.get("sub_totals", [])
                        if not sub_totals:
                            return None
                        largest_market = max(
                            sub_totals,
                            key=lambda s: float(s.get("value", 0) or 0),
                        )
                        if self._key == "largest_market_name":
                            return largest_market.get("group_name")
                        if self._key == "largest_market_value":
                            return largest_market.get("value")
                        total_value = float(report_data.get("value", 0) or 0)
                        largest_value = float(largest_market.get("value", 0) or 0)
                        return (
                            round((largest_value / total_value * 100), 2) if total_value else None
                        )
                    elif self._key == "equity_value":
                        total_value = report_data.get("value")
                        cash_summary = _get_cash_accounts_summary(report_data)
                        total_cash = cash_summary.get("total_cash_value", 0)
                        if total_value is not None:
                            return round(float(total_value) - float(total_cash), 2)
                        return None
                    elif self._key == "cash_allocation_percent":
                        total_value = report_data.get("value")
                        cash_summary = _get_cash_accounts_summary(report_data)
                        total_cash = cash_summary.get("total_cash_value", 0)
                        if total_value and float(total_value) != 0:
                            return round(float(total_cash) / float(total_value) * 100, 2)
                        return None
                    elif self._key == "equity_allocation_percent":
                        total_value = report_data.get("value")
                        cash_summary = _get_cash_accounts_summary(report_data)
                        total_cash = cash_summary.get("total_cash_value", 0)
                        if total_value and float(total_value) != 0:
                            equity = float(total_value) - float(total_cash)
                            return round(equity / float(total_value) * 100, 2)
                        return None
                except (ValueError, TypeError) as e:
                    _LOGGER.debug("Error computing '%s': %s", self._key, e)
                    return None

                _LOGGER.debug("Field '%s' not available in report data", self._key)
                return None
            elif self._key == "holdings_list":
                # Per-holding fields from the shared current-report index.
                holding = _holding_index(self._coordinator).get(self._local_name)
                if holding is None:
                    return None
                if self._sub_key == "number_of_unconfirmed_transactions":
                    return _unconfirmed_count(holding)
                if self._sub_key == "cost_base":
                    val = _get_holding_value(holding, default=None)
                    cg = _finite_float(holding.get("capital_gain"))
                    if val is not None and cg is not None:
                        return round(val - cg, 2)
                    return None
                if self._sub_key == "annualised_return_percent":
                    report_data = self._coordinator.data.get("report", {})
                    return _calculate_annualised_percent(
                        holding.get("total_gain_percent"),
                        report_data.get("start_date"),
                        report_data.get("end_date"),
                        bool(report_data.get("percentages_annualised", False)),
                    )
                if self._sub_key == "weight_percent":
                    return _weight_percent(
                        _get_holding_value(holding, default=None),
                        self._coordinator.data.get("report", {}).get("value"),
                    )
                if self._sub_key == "instrument_name":
                    instrument = holding.get("instrument") or {}
                    return instrument.get("name") or holding.get("name") or None
                if self._sub_key == "market_code":
                    instrument = holding.get("instrument") or {}
                    return (
                        instrument.get("market_code")
                        or holding.get("market")
                        or holding.get("group_name")
                        or None
                    )
                return holding.get(self._sub_key)
            elif self._sub_key == "portfolios":
                for portfolio in data.get("portfolios") or []:
                    if isinstance(portfolio, dict) and str(portfolio.get("id")) == str(
                        self._portfolio_id
                    ):
                        return portfolio.get(self._key)
                return None
            elif self._sub_key == "user_setting":
                user_setting = self._coordinator.data.get("user_setting", {})
                if not isinstance(user_setting, dict):
                    return None
                portfolio_user_setting = user_setting.get("portfolio_user_setting", {})
                if not isinstance(portfolio_user_setting, dict):
                    return None
                value = portfolio_user_setting.get(self._key)
                if isinstance(value, bool):
                    return "Enabled" if value else "Disabled"
                return value
            elif "sub_totals" in self._key or "cash_accounts" in self._key:
                # Used for cash accounts or market data
                sub_entry = self._report_sub_entry()
                if sub_entry is None:
                    return None
                if self._sub_key == "holding_count":
                    # Count holdings nested inside this sub_total or from report holdings
                    holdings = sub_entry.get("holdings", [])
                    if holdings:
                        return len(holdings)
                    report_holdings = self._coordinator.data.get("report", {}).get("holdings", [])
                    if report_holdings and self._local_name:
                        count = 0
                        for h in report_holdings:
                            group_name = h.get("group_name")
                            if not group_name:
                                instrument = h.get("instrument", {}) or {}
                                group_name = instrument.get("market_code") or h.get("market")
                            if group_name == self._local_name:
                                count += 1
                        return count
                    return 0
                if self._sub_key == "cost_base":
                    # cost_base is not in the API response; derive it
                    val = sub_entry.get("value")
                    cg = sub_entry.get("capital_gain")
                    if val is not None and cg is not None:
                        try:
                            return round(float(val) - float(cg), 2)
                        except ValueError, TypeError:
                            return None
                    return None
                if self._sub_key == "weight_percent":
                    return _weight_percent(
                        sub_entry.get("value"),
                        self._coordinator.data.get("report", {}).get("value"),
                    )
                if self._sub_key == "annualised_return_percent":
                    return _calculate_annualised_percent(
                        sub_entry.get("total_gain_percent"),
                        self._coordinator.data.get("report", {}).get("start_date"),
                        self._coordinator.data.get("report", {}).get("end_date"),
                        bool(
                            self._coordinator.data.get("report", {}).get(
                                "percentages_annualised", False
                            )
                        ),
                    )
                return sub_entry.get(self._sub_key)

            elif self._sub_key == "holdings":
                holdings_data = self._coordinator.data.get("holdings", {})
                rows = holdings_data.get("holdings")
                if self._key in {
                    "total_holdings_value",
                    "average_holding_value",
                    "median_holding_value",
                    "top_3_holdings_percent",
                    "top_5_holdings_percent",
                } and (
                    not isinstance(rows, list)
                    or any(_get_holding_value(row, None) is None for row in rows)
                ):
                    return None
                if self._key in {
                    "positive_holdings_count",
                    "negative_holdings_count",
                    "positive_holdings_percent",
                    "negative_holdings_percent",
                    "total_holdings_gain",
                } and (
                    not isinstance(rows, list)
                    or any(_get_holding_gain(row) is None for row in rows)
                ):
                    return None
                if self._key == "holding_count":
                    rows = holdings_data.get("holdings")
                    return len(rows) if isinstance(rows, list) else None
                elif self._key == "limited_holdings_count":
                    rows = holdings_data.get("holdings")
                    if not isinstance(rows, list):
                        return None
                    flags = [str(row.get("limited")).lower() for row in rows]
                    if any(flag not in {"true", "false"} for flag in flags):
                        return None
                    return flags.count("true")
                elif self._key == "unconfirmed_transactions":
                    rows = self._coordinator.data.get("report", {}).get("holdings")
                    if not isinstance(rows, list):
                        return None
                    counts = [_unconfirmed_count(row) for row in rows]
                    return sum(counts) if None not in counts else None
                elif self._key == "largest_holding_symbol":
                    largest = _get_largest_holding(holdings_data)
                    return largest.get("symbol") if largest else None
                elif self._key == "largest_holding_value":
                    largest = _get_largest_holding(holdings_data)
                    return largest.get("value") if largest else None
                elif self._key == "largest_holding_percent":
                    largest = _get_largest_holding(holdings_data)
                    return largest.get("percent") if largest else None
                elif self._key == "top_gain_symbol":
                    top_gain = _get_top_gain_holding(holdings_data)
                    return top_gain.get("symbol") if top_gain else None
                elif self._key == "top_gain_amount":
                    top_gain = _get_top_gain_holding(holdings_data)
                    return top_gain.get("amount") if top_gain else None
                elif self._key == "top_gain_percent":
                    top_gain = _get_top_gain_holding(holdings_data)
                    return top_gain.get("percent") if top_gain else None
                elif self._key == "worst_gain_symbol":
                    worst_gain = _get_worst_gain_holding(holdings_data)
                    return worst_gain.get("symbol") if worst_gain else None
                elif self._key == "worst_gain_amount":
                    worst_gain = _get_worst_gain_holding(holdings_data)
                    return worst_gain.get("amount") if worst_gain else None
                elif self._key == "worst_gain_percent":
                    worst_gain = _get_worst_gain_holding(holdings_data)
                    return worst_gain.get("percent") if worst_gain else None
                elif self._key == "positive_holdings_count":
                    holdings_list = holdings_data.get("holdings", [])
                    return sum(1 for h in holdings_list if _get_holding_gain(h) > 0)
                elif self._key == "negative_holdings_count":
                    holdings_list = holdings_data.get("holdings", [])
                    return sum(1 for h in holdings_list if _get_holding_gain(h) < 0)
                elif self._key in ("positive_holdings_percent", "negative_holdings_percent"):
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return None
                    total_count = len(holdings_list)
                    if total_count == 0:
                        return None
                    if self._key == "positive_holdings_percent":
                        matching = sum(1 for h in holdings_list if _get_holding_gain(h) > 0)
                    else:
                        matching = sum(1 for h in holdings_list if _get_holding_gain(h) < 0)
                    return round(matching / total_count * 100, 2)
                elif self._key == "average_holding_value":
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return None
                    total_val = sum(_get_holding_value(h) for h in holdings_list)
                    return round(total_val / len(holdings_list), 2)
                elif self._key == "total_holdings_value":
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return 0
                    return round(sum(_get_holding_value(h) for h in holdings_list), 2)
                elif self._key == "total_holdings_gain":
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return 0
                    return round(sum(_get_holding_gain(h) for h in holdings_list), 2)
                elif self._key == "smallest_holding_symbol":
                    smallest = _get_smallest_holding(holdings_data)
                    return smallest.get("symbol") if smallest else None
                elif self._key == "smallest_holding_value":
                    smallest = _get_smallest_holding(holdings_data)
                    return smallest.get("value") if smallest else None
                elif self._key == "median_holding_value":
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return None
                    values = sorted(_get_holding_value(h) for h in holdings_list)
                    n = len(values)
                    if n == 0:
                        return None
                    if n % 2 == 1:
                        median = values[n // 2]
                    else:
                        median = (values[n // 2 - 1] + values[n // 2]) / 2
                    return round(median, 2)
                elif self._key in ("top_3_holdings_percent", "top_5_holdings_percent"):
                    n = 3 if self._key == "top_3_holdings_percent" else 5
                    holdings_list = holdings_data.get("holdings", [])
                    if not holdings_list:
                        return None
                    portfolio_value = float(holdings_data.get("value", 0) or 0)
                    if portfolio_value <= 0:
                        return None
                    top_n = sorted(holdings_list, key=_get_holding_value, reverse=True)[:n]
                    top_value = sum(_get_holding_value(h) for h in top_n)
                    return round(top_value / portfolio_value * 100, 2)
            # Income Report sensors
            elif self._sub_key == "income_report":
                income_data = self._coordinator.data.get("income_report", {})
                report_data = self._coordinator.data.get("report", {})
                income_summary = _get_income_summary(income_data, report_data)
                if self._key == "total_income":
                    return income_summary.get("total_income")
                elif self._key == "dividend_count":
                    return income_summary.get("dividend_count")
                elif self._key == "last_dividend_date":
                    payouts = income_data.get("payouts", [])
                    if payouts:
                        # Sort by date descending, return the most recent
                        try:
                            sorted_payouts = sorted(
                                [
                                    p
                                    for p in payouts
                                    if p.get("paid_on") or p.get("date") or p.get("ex_date")
                                ],
                                key=lambda p: (
                                    p.get("paid_on") or p.get("date") or p.get("ex_date", "")
                                ),
                                reverse=True,
                            )
                            if sorted_payouts:
                                return (
                                    sorted_payouts[0].get("paid_on")
                                    or sorted_payouts[0].get("date")
                                    or sorted_payouts[0].get("ex_date")
                                )
                        except TypeError, ValueError:
                            pass
                    return None
                elif self._key == "average_dividend_amount":
                    income_summary = _get_income_summary(income_data, report_data)
                    total = income_summary.get("total_income")
                    count = income_summary.get("dividend_count", 0)
                    if total is not None and count and count > 0:
                        try:
                            return round(float(total) / count, 2)
                        except ValueError, TypeError, ZeroDivisionError:
                            pass
                    return None
                elif self._key in ("largest_dividend_symbol", "largest_dividend_amount"):
                    payouts = income_data.get("payouts", [])
                    ranked = []
                    for payout in payouts:
                        amount = analytics.monetary_amount_details(
                            payout, payout.get("amount"), self._coordinator.portfolio_currency
                        )["amount"]
                        if amount is None:
                            return None
                        ranked.append((amount, payout))
                    if not ranked:
                        return None
                    amount, largest = max(ranked, key=lambda item: item[0])
                    if self._key == "largest_dividend_amount":
                        return round(amount, 2)
                    return (
                        largest.get("symbol")
                        or largest.get("instrument_code")
                        or ((largest.get("holding") or {}).get("instrument") or {}).get("code")
                        or largest.get("company_name")
                    )
                # Payout tax detail aggregate sensors
                elif self._key in (
                    "total_gross_income",
                    "total_resident_withholding_tax",
                    "total_non_resident_withholding_tax",
                    "total_tax_credits",
                    "total_franked_amount",
                    "total_unfranked_amount",
                    "total_foreign_source_income",
                    "total_capital_gains_distributions",
                    "drp_reinvestment_count",
                ):
                    payouts = income_data.get("payouts", [])
                    if not payouts:
                        return 0 if self._key == "drp_reinvestment_count" else None
                    # Field names verified against live payouts.  Two of
                    # these used to point at keys the API has never
                    # returned: "tax_credit" (the real field is
                    # franking_credits) and "capital_gains" (which the API
                    # splits across the discounted and non-discounted
                    # distributions), so both sensors sat at Unknown
                    # forever on every real portfolio.
                    field_map = {
                        "total_gross_income": ("gross_amount",),
                        "total_resident_withholding_tax": ("resident_withholding_tax",),
                        "total_non_resident_withholding_tax": ("non_resident_withholding_tax",),
                        "total_tax_credits": ("franking_credits", "tax_credit"),
                        "total_franked_amount": ("franked_amount",),
                        "total_unfranked_amount": ("unfranked_amount",),
                        "total_foreign_source_income": ("foreign_source_income",),
                        "total_capital_gains_distributions": (
                            "discounted_capital_gains",
                            "non_discounted_capital_gains",
                        ),
                    }
                    # Withholding tax and franking credits are documented
                    # as already being in the portfolio currency; the
                    # gross/net amounts are not, so those get converted.
                    converted = {
                        "total_gross_income",
                        "total_franked_amount",
                        "total_unfranked_amount",
                        "total_foreign_source_income",
                        "total_capital_gains_distributions",
                    }
                    # Only one spelling of the tax-credit field is ever
                    # present, so stop at the first hit rather than
                    # double-counting an account that returns both.
                    first_only = {"total_tax_credits"}
                    if self._key == "drp_reinvestment_count":
                        count = 0
                        for p in payouts:
                            drp = p.get("drp_trade_attributes")
                            if isinstance(drp, dict) and drp.get("dividend_reinvested"):
                                count += 1
                        return count
                    payout_fields = field_map.get(self._key, ())
                    convert = self._key in converted
                    stop_at_first = self._key in first_only
                    total = 0.0
                    has_any = False
                    for p in payouts:
                        if not isinstance(p, dict):
                            continue
                        for payout_field in payout_fields:
                            raw = p.get(payout_field)
                            if raw is None:
                                continue
                            val = (
                                analytics.monetary_amount_details(
                                    p, raw, self._coordinator.portfolio_currency
                                )["amount"]
                                if convert
                                else analytics._f(raw)
                            )
                            if val is None:
                                return None
                            total += val
                            has_any = True
                            if stop_at_first:
                                break
                    return round(total, 2) if has_any else None
                elif self._key == "dividend_yield_percent":
                    total = income_summary.get("total_income")
                    portfolio_value = report_data.get("value")
                    if total is None or portfolio_value in (None, 0, 0.0):
                        return None
                    try:
                        return round(float(total) / float(portfolio_value) * 100, 2)
                    except ValueError, TypeError, ZeroDivisionError:
                        return None
                elif self._key in (
                    "dividends_30d",
                    "dividends_ytd",
                    "dividends_ttm",
                    "dividends_prev_year",
                    "dividend_yield_ttm_percent",
                ):
                    if income_data.get("payouts_available") is False:
                        return None
                    today = self._coordinator.current_date
                    cutoff, end = {
                        "dividends_30d": (today - timedelta(days=30), today),
                        "dividends_ytd": (today.replace(month=1, day=1), today),
                        "dividends_prev_year": (
                            today.replace(year=today.year - 1, month=1, day=1),
                            today.replace(year=today.year - 1, month=12, day=31),
                        ),
                    }.get(self._key, (today - timedelta(days=365), today))
                    total = 0.0
                    for payout in income_data.get("payouts") or []:
                        day = analytics.payout_pay_date(payout)
                        if not day:
                            return None
                        if not cutoff.isoformat() <= day[:10] <= end.isoformat():
                            continue
                        amount = analytics.monetary_amount_details(
                            payout, payout.get("amount"), self._coordinator.portfolio_currency
                        )["amount"]
                        if amount is None:
                            return None
                        total += amount
                    if self._key == "dividend_yield_ttm_percent":
                        return _weight_percent(total, report_data.get("value"))
                    return round(total, 2)
                elif self._key == "upcoming_dividends_count":
                    return len(_upcoming_payments(income_data, self._coordinator.current_date))
                elif self._key == "dividends_received_cash":
                    cash_tx_data = self._coordinator.data.get("cash_account_transactions", {})
                    transactions = []
                    if isinstance(cash_tx_data, dict):
                        transactions = cash_tx_data.get("cash_account_transactions", [])
                    if not transactions:
                        return 0
                    total = 0.0
                    for tx in transactions:
                        if not isinstance(tx, dict):
                            continue
                        tx_type = tx.get("type_name")
                        if not tx_type:
                            tx_type_obj = tx.get("cash_account_transaction_type")
                            if isinstance(tx_type_obj, dict):
                                tx_type = tx_type_obj.get("name")
                        tx_type = str(tx_type or "").upper()
                        # Broker-synced cash accounts do not carry a DIVIDEND
                        # or INTEREST transaction type at all — real portfolios
                        # only ever return DEPOSIT / WITHDRAWAL / null — so this
                        # summed nothing and reported $0.00 forever.  A row is
                        # now counted when it is either typed as income or
                        # explicitly linked to a payout.
                        if (
                            "DIVIDEND" not in tx_type
                            and "INTEREST" not in tx_type
                            and tx.get("payout_id") is None
                        ):
                            continue
                        amount = analytics.monetary_amount_details(
                            tx, tx.get("amount"), self._coordinator.portfolio_currency
                        )["amount"]
                        if amount is None:
                            return None
                        total += amount
                    return round(total, 2)
                elif self._key in (
                    "next_dividend_date",
                    "next_dividend_amount",
                    "next_dividend_symbol",
                ):
                    upcoming = _upcoming_payments(income_data, self._coordinator.current_date)
                    if not upcoming:
                        return None
                    next_date, next_payout = upcoming[0]
                    if self._key == "next_dividend_date":
                        return next_date
                    if self._key == "next_dividend_amount":
                        amount = analytics.monetary_amount_details(
                            next_payout,
                            next_payout.get("amount"),
                            self._coordinator.portfolio_currency,
                        )["amount"]
                        return round(amount, 2) if amount is not None else None
                    return (
                        next_payout.get("symbol")
                        or next_payout.get("instrument_code")
                        or (next_payout.get("holding", {}) or {})
                        .get("instrument", {})
                        .get("code", "")
                        or next_payout.get("company_name", "")
                        or None
                    )
                elif self._key in (
                    "forward_annual_income",
                    "forward_yield_percent",
                    "income_30d",
                    "income_90d",
                    "days_to_next",
                    "announced_income",
                ):
                    # Forward income forecast keys merged into income_report by
                    # the coordinator's derived-analytics block (Feature 6).
                    return income_data.get(self._key)
            # Diversity sensors
            elif self._sub_key == "diversity":
                diversity_data = self._coordinator.data.get("diversity", {})
                top_markets = _get_diversity_top_markets(diversity_data, n=5)
                # Pattern: market_<N>_<field>
                if self._key.startswith("market_") and "_" in self._key[7:]:
                    parts = self._key.split("_", 2)
                    try:
                        idx = int(parts[1]) - 1
                    except ValueError, IndexError:
                        idx = -1
                    field = parts[2] if len(parts) >= 3 else ""
                    if 0 <= idx < len(top_markets):
                        m = top_markets[idx]
                        return m.get(field) if m else None
                    return None
                if self._key == "diversity_group_count":
                    breakdown = diversity_data.get("breakdown", [])
                    return len(breakdown)
                if self._key in ("top_3_markets_percent", "top_5_markets_percent"):
                    n = 3 if self._key == "top_3_markets_percent" else 5
                    breakdown = sorted(
                        diversity_data.get("breakdown", []),
                        key=lambda x: float(x.get("percentage", 0) or 0),
                        reverse=True,
                    )[:n]
                    if not breakdown:
                        return None
                    try:
                        return round(sum(float(m.get("percentage", 0) or 0) for m in breakdown), 2)
                    except ValueError, TypeError:
                        return None
            # Trades sensors
            elif self._sub_key == "trades":
                trades_list = _trades_for_metrics(self._coordinator)
                if trades_list is None:
                    return None

                def _trade_value(t):
                    """A trade's monetary magnitude in the portfolio currency.

                    Sharesight signs a SELL's ``value`` negatively (a sale
                    is money coming back out of the position).  Every
                    aggregate below wants a magnitude - a total sell value
                    is not a negative number, and the largest trade must be
                    able to be a sale - so the sign is dropped here and
                    applied explicitly by the one aggregate that needs it,
                    net trade flow.
                    """
                    # Only the documented trade value is in portfolio currency.
                    # Price times quantity can be denominated in a different currency.
                    value = _finite_float(t.get("value"))
                    return abs(value) if value is not None else None

                def _trade_type(t):
                    return (
                        t.get("trade_type") or t.get("type") or t.get("transaction_type") or ""
                    ).upper()

                def _trade_symbol(t):
                    return (
                        t.get("symbol")
                        or t.get("code")
                        or t.get("instrument_code")
                        or (t.get("instrument", {}) or {}).get("code", "")
                        or (t.get("instrument", {}) or {}).get("symbol", "")
                    )

                if self._key == "total_trades":
                    return len(trades_list)
                elif self._key == "buy_count":
                    count = 0
                    for t in trades_list:
                        tt = (
                            t.get("trade_type") or t.get("type") or t.get("transaction_type") or ""
                        ).upper()
                        if tt in ("BUY", "OPENING BALANCE", "SPLIT"):
                            count += 1
                    return count
                elif self._key == "sell_count":
                    count = 0
                    for t in trades_list:
                        tt = (
                            t.get("trade_type") or t.get("type") or t.get("transaction_type") or ""
                        ).upper()
                        if tt in ("SELL",):
                            count += 1
                    return count
                elif self._key == "trade_count_30d":
                    if not trades_list:
                        return 0
                    cutoff = (self._coordinator.current_date - timedelta(days=30)).isoformat()
                    count = 0
                    for t in trades_list:
                        trade_date = (
                            t.get("transaction_date")
                            or t.get("trade_date")
                            or t.get("date")
                            or t.get("traded_at", "")
                        )
                        if trade_date and str(trade_date)[:10] >= cutoff:
                            count += 1
                    return count
                elif self._key in ("total_buy_value", "total_sell_value", "net_trade_flow"):
                    total = 0.0
                    for trade in trades_list:
                        kind = _trade_type(trade)
                        if kind in ("BUY", "OPENING BALANCE", "OPENING_BALANCE"):
                            if self._key == "total_sell_value":
                                continue
                        elif kind == "SELL":
                            if self._key == "total_buy_value":
                                continue
                        else:
                            continue
                        amount = _trade_value(trade)
                        if amount is None:
                            return None
                        total += (
                            -amount if kind == "SELL" and self._key == "net_trade_flow" else amount
                        )
                    return round(total, 2)
                elif self._key in ("largest_trade_value", "largest_trade_symbol"):
                    if not trades_list or any(_trade_value(t) is None for t in trades_list):
                        return None
                    try:
                        largest = max(trades_list, key=_trade_value)
                    except ValueError, TypeError:
                        return None
                    if self._key == "largest_trade_value":
                        return round(_trade_value(largest), 2)
                    return _trade_symbol(largest) or None
                elif self._key == "trade_count_7d":
                    if not trades_list:
                        return 0
                    cutoff = (self._coordinator.current_date - timedelta(days=7)).isoformat()
                    count = 0
                    for t in trades_list:
                        td = (
                            t.get("transaction_date")
                            or t.get("trade_date")
                            or t.get("date")
                            or t.get("traded_at", "")
                        )
                        if td and str(td)[:10] >= cutoff:
                            count += 1
                    return count
                elif self._key == "trade_count_ytd":
                    if not trades_list:
                        return 0
                    cutoff = f"{self._coordinator.current_date.year}-01-01"
                    count = 0
                    for t in trades_list:
                        td = (
                            t.get("transaction_date")
                            or t.get("trade_date")
                            or t.get("date")
                            or t.get("traded_at", "")
                        )
                        if td and str(td)[:10] >= cutoff:
                            count += 1
                    return count
                elif self._key in (
                    "average_trade_value",
                    "average_buy_value",
                    "average_sell_value",
                ):
                    if not trades_list:
                        return None
                    if self._key == "average_buy_value":
                        relevant = [
                            t for t in trades_list if _trade_type(t) in ("BUY", "OPENING BALANCE")
                        ]
                    elif self._key == "average_sell_value":
                        relevant = [t for t in trades_list if _trade_type(t) == "SELL"]
                    else:
                        relevant = trades_list
                    if not relevant:
                        return None
                    values = [_trade_value(t) for t in relevant]
                    return round(sum(values) / len(relevant), 2) if None not in values else None
                elif self._key == "total_brokerage":
                    if not trades_list:
                        return 0
                    total = 0.0
                    seen = False
                    holdings = _holding_index(self._coordinator)
                    historical = analytics.historical_holding_currencies(
                        data.get("all_time"), self._portfolio_id
                    )
                    for trade in trades_list:
                        fee = analytics.trade_brokerage(trade)
                        if fee is None:
                            continue
                        holding_id = trade.get("holding_id")
                        identity = (
                            f"holding:{holding_id}"
                            if holding_id is not None
                            else analytics.market_qualified_symbol(trade)
                            or analytics.holding_symbol(trade)
                        )
                        currency = analytics.holding_currency(holdings.get(identity))
                        if currency is None and holding_id is not None:
                            currency = historical.get(str(holding_id))
                        converted = analytics.brokerage_to_portfolio_currency(
                            trade,
                            fee,
                            self._coordinator.portfolio_currency,
                            currency,
                        )
                        if converted is None:
                            return None
                        seen = True
                        total += converted
                    return round(total, 2) if seen else None
                elif self._key == "most_traded_symbol":
                    if not trades_list:
                        return None
                    counts: dict[str, int] = {}
                    for t in trades_list:
                        sym = _trade_symbol(t) or ""
                        if sym:
                            counts[sym] = counts.get(sym, 0) + 1
                    if not counts:
                        return None
                    return max(counts.items(), key=lambda kv: kv[1])[0]
                elif self._key == "trades_per_month":
                    if not trades_list:
                        return None
                    # Span from portfolio inception (preferred) or earliest trade to today.
                    inception = (self._coordinator.data.get("portfolio_detail", {}) or {}).get(
                        "inception_date"
                    )
                    start_date = None
                    if inception:
                        try:
                            start_date = datetime.strptime(str(inception)[:10], "%Y-%m-%d").date()
                        except ValueError, TypeError:
                            start_date = None
                    if start_date is None:
                        earliest = None
                        for t in trades_list:
                            td = (
                                t.get("transaction_date")
                                or t.get("trade_date")
                                or t.get("date")
                                or t.get("traded_at", "")
                            )
                            td10 = str(td or "")[:10]
                            if td10 and (earliest is None or td10 < earliest):
                                earliest = td10
                        if earliest:
                            try:
                                start_date = datetime.strptime(earliest, "%Y-%m-%d").date()
                            except ValueError, TypeError:
                                start_date = None
                    if start_date is None:
                        return None
                    days = max((self._coordinator.current_date - start_date).days, 1)
                    months = days / 30.4375
                    if months <= 0:
                        return None
                    return round(len(trades_list) / months, 2)
                elif self._key in (
                    "last_buy_date",
                    "last_buy_symbol",
                    "last_buy_value",
                    "last_sell_date",
                    "last_sell_symbol",
                    "last_sell_value",
                ):
                    target = "BUY" if self._key.startswith("last_buy") else "SELL"
                    if target == "BUY":
                        relevant = [
                            t for t in trades_list if _trade_type(t) in ("BUY", "OPENING BALANCE")
                        ]
                    else:
                        relevant = [t for t in trades_list if _trade_type(t) == "SELL"]
                    if not relevant:
                        return None
                    try:
                        sorted_rel = sorted(
                            relevant,
                            key=lambda t: (
                                t.get("transaction_date")
                                or t.get("trade_date")
                                or t.get("date")
                                or t.get("traded_at", "")
                            ),
                            reverse=True,
                        )
                        last = sorted_rel[0]
                    except TypeError, ValueError, IndexError:
                        return None
                    if self._key.endswith("_date"):
                        return (
                            last.get("transaction_date")
                            or last.get("trade_date")
                            or last.get("date")
                            or last.get("traded_at")
                        )
                    if self._key.endswith("_symbol"):
                        return _trade_symbol(last) or None
                    amount = _trade_value(last)
                    return round(amount, 2) if amount is not None else None
                else:
                    # last_trade_date, last_trade_symbol, last_trade_type, last_trade_value
                    if not trades_list:
                        return None
                    try:
                        sorted_trades = sorted(
                            trades_list,
                            key=lambda t: (
                                t.get("transaction_date")
                                or t.get("trade_date")
                                or t.get("date")
                                or t.get("traded_at", "")
                            ),
                            reverse=True,
                        )
                        last = sorted_trades[0]
                        if self._key == "last_trade_date":
                            return (
                                last.get("transaction_date")
                                or last.get("trade_date")
                                or last.get("date")
                                or last.get("traded_at")
                            )
                        elif self._key == "last_trade_symbol":
                            return (
                                last.get("symbol")
                                or last.get("code")
                                or last.get("instrument_code")
                                or (last.get("instrument", {}) or {}).get("code", "")
                                or (last.get("instrument", {}) or {}).get("symbol", "")
                            )
                        elif self._key == "last_trade_type":
                            return (
                                last.get("trade_type")
                                or last.get("type")
                                or last.get("transaction_type")
                            )
                        elif self._key == "last_trade_value":
                            val = _finite_float(last.get("value"))
                            return round(val, 2) if val is not None else None
                    except TypeError, ValueError, IndexError:
                        return None
            # Contributions sensors
            elif self._sub_key == "contributions":
                summary = self._coordinator.data.get("contributions") or {}
                cash = self._coordinator.data.get("cash_account_transactions") or {}
                if self._key.startswith("net_investment_gain"):
                    if cash.get("has_cash_accounts") is False or not (
                        summary.get("contribution_count") or summary.get("withdrawal_count")
                    ):
                        return None
                if self._key == "net_investment_gain":
                    # Portfolio value minus net contributions
                    portfolio_value = self._coordinator.data.get("report", {}).get("value")
                    net_contrib = summary.get("net_contributions")
                    if portfolio_value is not None and net_contrib is not None:
                        try:
                            return round(float(portfolio_value) - float(net_contrib), 2)
                        except ValueError, TypeError:
                            pass
                    return None
                elif self._key == "net_investment_gain_percent":
                    portfolio_value = self._coordinator.data.get("report", {}).get("value")
                    net_contrib = summary.get("net_contributions")
                    if portfolio_value is not None and net_contrib and float(net_contrib) != 0:
                        try:
                            gain = float(portfolio_value) - float(net_contrib)
                            return round(gain / float(net_contrib) * 100, 2)
                        except ValueError, TypeError, ZeroDivisionError:
                            pass
                    return None
                return summary.get(self._key)
            # Portfolio metadata sensors
            elif self._sub_key == "portfolio_detail":
                detail = self._coordinator.data.get("portfolio_detail", {})
                if not isinstance(detail, dict):
                    return None
                if self._key == "portfolio_age_days":
                    inception = detail.get("inception_date")
                    if not inception:
                        return None
                    try:
                        start = datetime.strptime(str(inception)[:10], "%Y-%m-%d").date()
                        return (self._coordinator.current_date - start).days
                    except ValueError, TypeError:
                        return None
                return detail.get(self._key)
            # Cash account transaction analytics
            elif self._sub_key == "cash_account_transactions":
                cash_tx_data = self._coordinator.data.get("cash_account_transactions", {})
                transactions = []
                if isinstance(cash_tx_data, dict):
                    transactions = cash_tx_data.get("cash_account_transactions", []) or []
                if self._key == "cash_transaction_count":
                    return len(transactions)
                if not transactions:
                    return None
                try:
                    sorted_tx = sorted(
                        transactions,
                        key=lambda t: str(t.get("date_time") or t.get("date") or ""),
                        reverse=True,
                    )
                    last = sorted_tx[0] if sorted_tx else None
                except TypeError, ValueError:
                    last = None
                if not last:
                    return None
                if self._key == "last_cash_transaction_date":
                    dt = last.get("date_time") or last.get("date")
                    return str(dt)[:10] if dt else None
                if self._key == "last_cash_transaction_amount":
                    amount = analytics.monetary_amount_details(
                        last, last.get("amount"), self._coordinator.portfolio_currency
                    )["amount"]
                    return round(amount, 2) if amount is not None else None
                return None
            # Per-holding fundamentals (joined from user_instruments)
            elif self._key == "holding_fundamental":
                lookup = self._coordinator.data.get("instrument_lookup", {})
                holding = _holding_index(self._coordinator).get(self._local_name)
                if holding is None:
                    return None
                instrument = analytics.lookup_instrument(lookup, holding) or {}
                if self._sub_key == "currency_code":
                    # Comes off the holding row itself, so it resolves even
                    # when the optional user_instruments feed is parked.
                    return analytics.holding_currency(holding)
                if self._sub_key in ("sector", "industry", "instrument_type"):
                    # Likewise embedded on the row; the feed is only a fallback.
                    return analytics.holding_classification(holding, instrument, self._sub_key)
                field = (
                    "current_price_updated_at"
                    if self._sub_key == "price_updated_at"
                    else self._sub_key
                )
                return instrument.get(field)
            # Per-holding dividend income (grouped from payouts)
            elif self._key == "holding_income":
                income_map = self._coordinator.data.get("holding_income", {})
                entry = income_map.get(self._local_name)
                if not isinstance(entry, dict):
                    return None
                field = "count" if self._sub_key == "dividend_count" else self._sub_key
                return entry.get(field)
            # Per-holding trade activity (grouped from trades)
            elif self._key == "holding_trade":
                trades_map = self._coordinator.data.get("holding_trades", {})
                entry = trades_map.get(self._local_name)
                if not isinstance(entry, dict):
                    return None
                if self._sub_key == "brokerage_paid" and entry.get("brokerage_complete") is False:
                    return None
                trade_field_map = {
                    "last_trade_date": "last_date",
                    "trade_count": "count",
                    "brokerage_paid": "brokerage",
                    "vwap_buy_price": "vwap_buy_price",
                    "net_shares": "net_shares",
                }
                return entry.get(trade_field_map.get(self._sub_key, self._sub_key))
            # Portfolio sector / industry allocation
            elif self._sub_key in _ALLOCATION_PREFIXES:
                alloc = self._coordinator.data.get(self._sub_key, {})
                breakdown = alloc.get("breakdown", []) if isinstance(alloc, dict) else []
                prefix = _ALLOCATION_PREFIXES[self._sub_key]
                if self._key == f"{prefix}_count":
                    return len(breakdown)
                if self._key in ("top_3_sectors_percent", "top_5_sectors_percent"):
                    n = 3 if "3" in self._key else 5
                    return round(sum(float(b.get("percentage", 0) or 0) for b in breakdown[:n]), 2)
                # Ranked entries: <prefix>_<rank>_<name|percent|value>
                for rank in range(1, 6):
                    for attr, out in (
                        ("name", "group_name"),
                        ("percent", "percentage"),
                        ("value", "value"),
                    ):
                        if self._key == f"{prefix}_{rank}_{attr}":
                            if len(breakdown) >= rank:
                                return breakdown[rank - 1].get(out)
                            return None
                return None
            # Account / subscription (my_user.json)
            elif self._sub_key == "my_user":
                my_user = self._coordinator.data.get("my_user", {})
                if not isinstance(my_user, dict):
                    return None
                user = my_user.get("user") if isinstance(my_user.get("user"), dict) else my_user
                if self._key == "subscription_status":
                    if user.get("is_expired"):
                        return "Expired"
                    if user.get("is_cancelled"):
                        return "Cancelled"
                    return "Active"
                return user.get(self._key)
            # Watchlist overview
            elif self._sub_key == "watchlist":
                watchlist_data = self._coordinator.data.get("watchlist", {})
                items = (
                    watchlist_data.get("watchlist", []) if isinstance(watchlist_data, dict) else []
                )
                return _watchlist_metric(items, self._key)
            elif self._sub_key == "watchlist_instrument":
                listings, _ = _watchlist_index(self._coordinator)
                item = listings.get(self._local_name)
                if not isinstance(item, dict):
                    return None
                price = item.get("price") or {}
                if not isinstance(price, dict):
                    return None
                if (
                    self._key != "watchlist_instrument_day_change_percent"
                    and not _watchlist_currency(item)
                ):
                    return None
                if self._key == "watchlist_instrument_price":
                    return price.get("value")
                if self._key == "watchlist_instrument_day_change_percent":
                    return price.get("diff_percent")
                if self._key == "watchlist_instrument_day_change":
                    return price.get("diff_value")
                return None
            # Portfolio value-trend 7d/30d change (W6)
            elif self._sub_key == "value_trend":
                trend = self._coordinator.data.get("value_trend", {})
                if not isinstance(trend, dict):
                    return None
                return trend.get(self._key)
            # Per-label allocation value / percent (W7)
            elif self._sub_key == "label_allocation":
                allocation = self._coordinator.data.get("label_allocation", [])
                if not isinstance(allocation, list):
                    return None
                entry = next(
                    (
                        e
                        for e in allocation
                        if isinstance(e, dict) and e.get("label") == self._local_name
                    ),
                    None,
                )
                if not isinstance(entry, dict):
                    return None
                if self._key == "label_value":
                    return entry.get("value")
                if self._key == "label_percent":
                    return entry.get("percentage")
                if self._key == "label_holding_count":
                    return entry.get("holding_count")
                return None
            # Capital gains tax reports (AU portfolios)
            elif self._sub_key in ("capital_gains", "unrealised_cgt"):
                tax_data = self._coordinator.data.get(self._sub_key, {})
                if not isinstance(tax_data, dict) or "error" in tax_data:
                    return None
                val = tax_data.get(self._key)
                return val if isinstance(val, (int, float, str)) else None
            elif self._sub_key == "benchmark":
                bench = self._coordinator.data.get("benchmark", {})
                if not isinstance(bench, dict):
                    return None
                instrument = bench.get("instrument") or {}
                if self._key == "benchmark_name":
                    return instrument.get("name")
                if self._key == "benchmark_code":
                    code = instrument.get("code")
                    market = instrument.get("market_code")
                    if code and market:
                        return f"{code}.{market}"
                    return code
                if self._key == "benchmark_total_gain_percent":
                    return bench.get("total_gain_percent")
                if self._key == "benchmark_capital_gain_percent":
                    # The API names this one field 'percentage', not 'percent'
                    # The apiDoc spells this field 'percentage'; every
                    # live response spells it 'percent'.  Prefer what the
                    # API really returns and keep the documented name as a
                    # fallback in case the two ever converge.
                    value = bench.get("capital_gain_percent")
                    if value is None:
                        value = bench.get("capital_gain_percentage")
                    return value
                if self._key == "benchmark_payout_gain_percent":
                    return bench.get("payout_gain_percent")
                if self._key == "benchmark_currency_gain_percent":
                    return bench.get("currency_gain_percent")
                if self._key == "benchmark_excess_return_percent":
                    # The lifetime request includes fully sold positions. Either
                    # slow endpoint can be cached independently of its sibling.
                    lifetime = self._coordinator.data.get("all_time")
                    if not isinstance(lifetime, dict) or lifetime.get("include_sales") is False:
                        return None
                    for boundary in ("start_date", "end_date"):
                        value = lifetime.get(boundary)
                        if not isinstance(value, str) or dt_util.parse_date(value) is None:
                            return None
                        if value != bench.get(boundary):
                            return None
                    annualised = lifetime.get("percentages_annualised")
                    if (
                        not isinstance(annualised, bool)
                        or bench.get("percentages_annualised") is not annualised
                    ):
                        return None
                    detail = self._coordinator.data.get("portfolio_detail") or {}
                    method = lifetime.get("interest_method") or detail.get("interest_method")
                    if (
                        method
                        and bench.get("interest_method")
                        and method != bench["interest_method"]
                    ):
                        return None
                    portfolio_pct = _finite_float(lifetime.get("total_gain_percent"))
                    benchmark_pct = _finite_float(bench.get("total_gain_percent"))
                    if portfolio_pct is None or benchmark_pct is None:
                        return None
                    return round(portfolio_pct - benchmark_pct, 2)
                return None
            # Portfolio analytics (concentration / quality / composition)
            elif self._sub_key == "portfolio_analytics":
                analytics_data = self._coordinator.data.get("portfolio_analytics", {})
                if not isinstance(analytics_data, dict):
                    return None
                return analytics_data.get(self._key)
            # All-time totals including sold positions.
            elif self._sub_key == "totals":
                # Primary source is the inception-to-today V3 performance
                # window fetched with include_sales=true, which is on the
                # PUBLIC API tier. The dedicated /totals endpoint is
                # internal-scoped and deliberately never called.
                all_time = self._coordinator.data.get("all_time")
                if isinstance(all_time, dict) and all_time:
                    if self._key in ("closed_positions_count", "closed_positions_total_gain"):
                        # The include_sales window lists exited holdings with a
                        # zero quantity and their lifetime (realised) return.
                        rows = all_time.get("holdings")
                        if not isinstance(rows, list):
                            return None
                        closed = [
                            row
                            for row in rows
                            if isinstance(row, dict) and not analytics.is_open_position(row)
                        ]
                        if self._key == "closed_positions_count":
                            return len(closed)
                        gains = [_finite_float(row.get("total_gain")) for row in closed]
                        # A partially valued collection is not a complete return.
                        if any(gain is None for gain in gains):
                            return None
                        return round(sum(gains), 2)
                    mapped = {
                        "value": all_time.get("value"),
                        "total_return": all_time.get("total_gain"),
                        "total_return_percent": all_time.get("total_gain_percent"),
                        "percentage_annualised": all_time.get("percentages_annualised"),
                        "all_time_capital_gain": all_time.get("capital_gain"),
                        "all_time_payout_gain": all_time.get("payout_gain"),
                        "all_time_currency_gain": all_time.get("currency_gain"),
                    }
                    if self._key in mapped and mapped[self._key] is not None:
                        if self._key == "percentage_annualised":
                            return "Yes" if mapped[self._key] else "No"
                        value = mapped[self._key]
                        return value if isinstance(value, (int, float)) else None
                return None
            # Integration diagnostics
            # Risk metrics derived from the daily value series, and the
            # CGT figures derived from the two tax reports.  Both are
            # flat dicts keyed exactly as the descriptions are.
            elif self._sub_key in ("value_analytics", "cgt_analytics"):
                source = self._coordinator.data.get(self._sub_key)
                if not isinstance(source, dict):
                    return None
                return source.get(self._key)
            elif self._sub_key == "_integration":
                if self._key == "last_update_timestamp":
                    # Stamped by TimestampDataUpdateCoordinator after every
                    # successful poll; None until the first one lands.  The old
                    # getattr() chain silently returned None forever, because
                    # neither attribute exists on a plain DataUpdateCoordinator.
                    # data_timestamp is when the payload was really
                    # fetched.  last_update_success_time is re-stamped by
                    # the base class on every poll that returns without
                    # raising - degraded, carry-forward ones included - so
                    # it reported 'now' while serving hours-old numbers.
                    return self._coordinator.data_timestamp
                if self._key == "update_interval_seconds":
                    interval = getattr(self._coordinator, "update_interval", None)
                    if interval is None:
                        return None
                    try:
                        return int(interval.total_seconds())
                    except AttributeError:
                        return None
                if self._key == "optional_endpoints_on_cooldown":
                    cooldown = getattr(self._coordinator, "_optional_endpoint_cooldowns", None)
                    cash_cooldown = getattr(self._coordinator, "_cash_tx_account_cooldowns", None)
                    now = monotonic()
                    active = 0
                    if isinstance(cooldown, dict):
                        for info in cooldown.values():
                            if isinstance(info, dict) and info.get("next_retry", 0) > now:
                                active += 1
                    if isinstance(cash_cooldown, dict):
                        for info in cash_cooldown.values():
                            if isinstance(info, dict) and info.get("next_retry", 0) > now:
                                active += 1
                    return active
                return None
            else:
                return self._coordinator.data[self._sub_key][0][self._key]

        except Exception as e:
            _LOGGER.debug(
                "Error accessing data for key '%s': %s: %s", self._key, type(e).__name__, e
            )
            return None

    @property
    def extra_state_attributes(self):
        """Rich attributes on a handful of anchor sensors only (Feature 1).

        Dispatches on (self._sub_key, self._key) exactly like native_value.
        Only the anchor sensors enumerated here expose attributes; every other
        sensor stays attribute-free to protect the recorder.  Lists are capped
        at 25 and the whole build is wrapped defensively so an attribute error
        can never break the entity.
        """
        try:
            data = self._coordinator.data or {}

            if self._sub_key == "index_comparison":
                observed = (data.get("index_comparison") or {}).get("date")
                return {"observation_date": observed} if observed else None

            if self._sub_key == "portfolio_analytics" and self._key == "stale_price_count":
                summary = data.get("portfolio_analytics")
                if isinstance(summary, dict):
                    return {
                        "price_timestamp_coverage_percent": summary.get(
                            "price_timestamp_coverage_percent"
                        )
                    }
                return None

            # Portfolio value — holdings ranking, movers, cash and day change.
            if self._sub_key == "report" and self._key == "value":
                report_data = data.get("report", {}) if isinstance(data.get("report"), dict) else {}
                holdings_data = data.get("holdings", {})
                holdings_list = (
                    holdings_data.get("holdings", []) if isinstance(holdings_data, dict) else []
                )
                portfolio_value = _finite_float(report_data.get("value"))
                ranked = sorted(
                    (h for h in holdings_list if _get_holding_value(h, None) is not None),
                    key=_get_holding_value,
                    reverse=True,
                )[:25]
                holdings_attr = []
                for h in ranked:
                    value = _get_holding_value(h)
                    holdings_attr.append(
                        {
                            "symbol": _get_holding_symbol(h),
                            "value": round(value, 2),
                            "percent": round(value / portfolio_value * 100, 2)
                            if portfolio_value
                            else None,
                            "gain": round(gain, 2)
                            if (gain := _get_holding_gain(h)) is not None
                            else None,
                            "gain_percent": _get_holding_gain_percent(h),
                        }
                    )
                by_gain = sorted(
                    (h for h in holdings_list if _get_holding_gain(h) is not None),
                    key=_get_holding_gain,
                    reverse=True,
                )
                top_gainers = [
                    {
                        "symbol": _get_holding_symbol(h),
                        "gain": round(_get_holding_gain(h), 2),
                        "gain_percent": _get_holding_gain_percent(h),
                    }
                    for h in by_gain[:5]
                ]
                top_losers = [
                    {
                        "symbol": _get_holding_symbol(h),
                        "gain": round(_get_holding_gain(h), 2),
                        "gain_percent": _get_holding_gain_percent(h),
                    }
                    for h in reversed(by_gain[-5:])
                ]
                cash_summary = _get_cash_accounts_summary(report_data)
                total_cash = cash_summary.get("total_cash_value")
                capital_gain = report_data.get("capital_gain")
                cost_base = None
                if capital_gain is not None:
                    try:
                        cost_base = round(portfolio_value - float(capital_gain), 2)
                    except ValueError, TypeError:
                        cost_base = None
                one_day = data.get("one-day", {}) if isinstance(data.get("one-day"), dict) else {}
                return {
                    "holdings": holdings_attr,
                    "top_gainers": top_gainers,
                    "top_losers": top_losers,
                    "cash_accounts": cash_summary.get("cash_accounts_count"),
                    "equity_value": round(portfolio_value - total_cash, 2)
                    if portfolio_value is not None and total_cash is not None
                    else None,
                    "total_cash_value": cash_summary.get("total_cash_value"),
                    "cost_base": cost_base,
                    "day_change_amount": one_day.get("total_gain"),
                    "day_change_percent": one_day.get("total_gain_percent"),
                    "as_of": report_data.get("end_date") or report_data.get("as_at"),
                }

            # Closed Positions — which holdings were exited and how each did.
            if self._sub_key == "totals" and self._key == "closed_positions_count":
                all_time = data.get("all_time") if isinstance(data.get("all_time"), dict) else {}
                rows = all_time.get("holdings")
                closed = [
                    row
                    for row in (rows if isinstance(rows, list) else [])
                    if isinstance(row, dict) and not analytics.is_open_position(row)
                ]
                closed.sort(
                    key=lambda row: _finite_float(row.get("total_gain")) or 0.0, reverse=True
                )
                return {
                    "closed_positions": [
                        {
                            "symbol": _get_holding_symbol(row),
                            "total_gain": _finite_float(row.get("total_gain")),
                            "total_gain_percent": _finite_float(row.get("total_gain_percent")),
                            "capital_gain": _finite_float(row.get("capital_gain")),
                            "payout_gain": _finite_float(row.get("payout_gain")),
                        }
                        for row in closed[:25]
                    ],
                    "as_of": all_time.get("end_date"),
                }

            # Number of Holdings — the ranked holdings list.
            if self._sub_key == "holdings" and self._key == "holding_count":
                holdings_data = data.get("holdings", {})
                holdings_list = (
                    holdings_data.get("holdings", []) if isinstance(holdings_data, dict) else []
                )
                portfolio_value = float(holdings_data.get("value", 0) or 0)
                ranked = sorted(
                    (h for h in holdings_list if _get_holding_value(h, None) is not None),
                    key=_get_holding_value,
                    reverse=True,
                )[:25]
                return {
                    "holdings": [
                        {
                            "symbol": _get_holding_symbol(h),
                            "value": round(_get_holding_value(h), 2),
                            "percent": round(_get_holding_value(h) / portfolio_value * 100, 2)
                            if portfolio_value
                            else None,
                            "gain": round(gain, 2)
                            if (gain := _get_holding_gain(h)) is not None
                            else None,
                        }
                        for h in ranked
                    ]
                }

            # Next Dividend Amount — the next payout's detail plus upcoming list.
            if self._sub_key == "income_report" and self._key == "next_dividend_amount":
                income_data = (
                    data.get("income_report", {})
                    if isinstance(data.get("income_report"), dict)
                    else {}
                )
                upcoming = _upcoming_payments(income_data, self._coordinator.current_date)
                if not upcoming:
                    return None
                _, nxt = upcoming[0]
                return {
                    "ex_date": nxt.get("goes_ex_on") or nxt.get("ex_date"),
                    "pay_date": nxt.get("pay_date") or nxt.get("paid_on"),
                    "franking_credits": nxt.get("franking_credits"),
                    "gross_amount": analytics.monetary_amount_details(
                        nxt, nxt.get("gross_amount"), self._coordinator.portfolio_currency
                    )["amount"],
                    "state": nxt.get("state") or nxt.get("status"),
                    "company": (
                        nxt.get("company_name") or nxt.get("symbol") or nxt.get("instrument_code")
                    ),
                    "all_upcoming": [
                        {
                            "symbol": p.get("symbol") or p.get("instrument_code"),
                            "ex_date": analytics.payout_ex_date(p),
                            "pay_date": analytics.payout_pay_date(p),
                            **analytics.monetary_amount_details(
                                p, p.get("amount"), self._coordinator.portfolio_currency
                            ),
                        }
                        for _, p in upcoming[:25]
                    ],
                }

            # Diversity top-1 — the full market breakdown.
            if self._sub_key == "diversity" and self._key == "market_1_name":
                breakdown = (data.get("diversity", {}) or {}).get("breakdown", [])
                ordered = sorted(
                    breakdown,
                    key=lambda x: float(x.get("percentage", 0) or 0),
                    reverse=True,
                )[:25]
                return {
                    "breakdown": [
                        {
                            "name": b.get("group_name"),
                            "percent": b.get("percentage"),
                            "value": b.get("value"),
                        }
                        for b in ordered
                    ]
                }

            # Sector / industry top-1 — the full allocation breakdown.
            if self._sub_key in ("sector_allocation", "industry_allocation") and self._key in (
                "sector_1_name",
                "industry_1_name",
            ):
                breakdown = (data.get(self._sub_key, {}) or {}).get("breakdown", [])
                return {
                    "breakdown": [
                        {
                            "name": b.get("group_name"),
                            "percent": b.get("percentage"),
                            "value": b.get("value"),
                        }
                        for b in breakdown[:25]
                    ]
                }

            # Last Trade — the most recent trade's detail.
            if self._sub_key == "trades" and self._key == "last_trade_value":
                trades_list = _trades_for_metrics(self._coordinator)
                if not trades_list:
                    return None
                last = sorted(
                    trades_list,
                    key=lambda t: (
                        t.get("transaction_date")
                        or t.get("trade_date")
                        or t.get("date")
                        or t.get("traded_at", "")
                    ),
                    reverse=True,
                )[0]
                return {
                    "quantity": last.get("quantity"),
                    "price": last.get("price"),
                    "brokerage": analytics.trade_brokerage(last),
                    "market": last.get("market")
                    or (last.get("instrument", {}) or {}).get("market_code"),
                    "value": _finite_float(last.get("value")),
                    "type": last.get("transaction_type")
                    or last.get("trade_type")
                    or last.get("type"),
                }

            # Value Change 30d — the value-trend sparkline series (W6).
            if self._sub_key == "value_trend" and self._key == "change_30d_percent":
                trend = data.get("value_trend", {})
                if not isinstance(trend, dict):
                    return None
                series = trend.get("series")
                if not isinstance(series, list):
                    return None
                return {"series": series[:31]}

            return None
        except Exception as e:
            _LOGGER.debug(
                "Error building attributes for '%s': %s: %s", self._key, type(e).__name__, e
            )
            return None

    # No ``name`` property: the display name now comes from HA's translation
    # machinery (has_entity_name + the description's translation_key, plus any
    # per-entity translation_placeholders set in __init__).  ``self._name`` is
    # still used above solely to derive the hand-assigned entity_id slug, so
    # entity_ids are unchanged.

    @property
    def state_class(self):
        return self._state_class

    @property
    def last_reset(self):
        """The real source-report boundary for current-FY CGT totals.

        These three sensors already use ``TOTAL`` and may increase or
        decrease.  Supplying the capital-gains report's own start date keeps
        recorder from treating the financial-year rollover as a giant loss.
        A carried-forward old report retains its old boundary, so a failed
        rollover fetch cannot reset statistics ahead of the data.
        """
        if (
            self._state_class != SensorStateClass.TOTAL
            or self._sub_key != "cgt_analytics"
            or self._key not in _CGT_PERIOD_TOTAL_KEYS
        ):
            return None
        capital_gains = self._coordinator.data.get("capital_gains")
        if not isinstance(capital_gains, dict):
            return None
        start = dt_util.parse_date(str(capital_gains.get("start_date") or "")[:10])
        if start is None:
            return None
        boundary = getattr(self._coordinator, "portfolio_start_of_day", None)
        return boundary(start) if boundary is not None else dt_util.start_of_local_day(start)

    @property
    def icon(self):
        """An ``icon=`` on the description wins; otherwise icons.json.

        Without the fallback this override shadowed
        ``SharesightBaseEntity.icon`` and pinned every sensor to ``None``
        (no description sets ``icon=``), leaving ``attributes.icon`` unset.
        """
        return self._icon or super().icon

    @property
    def entity_category(self):
        return self._entity_category

    @property
    def unique_id(self):
        return self._unique_id

    @property
    def suggested_display_precision(self):
        return self._suggested_display_precision

    @property
    def device_class(self):
        return self._device_class

    @property
    def native_unit_of_measurement(self):
        """Return the native unit of measurement of the sensor."""
        if (
            self._sub_key == "watchlist_instrument"
            and self._key != "watchlist_instrument_day_change_percent"
        ):
            listings, _ = _watchlist_index(self._coordinator)
            if row := listings.get(self._local_name):
                return _watchlist_currency(row)
        if self._uses_portfolio_currency:
            return self._coordinator.portfolio_currency
        return self._native_unit_of_measurement

    @property
    def available(self) -> bool:
        """Remain available when stale-but-valid coordinator data exists.

        The coordinator is designed to return old data on transient failures,
        so as long as data has ever been populated, entities stay available.
        This prevents the "entity is unavailable, remove it" prompt caused by
        transient API hiccups during polling.

        Diagnostic sensors under sub_key '_integration' (last successful
        update, update interval, optional endpoints on cooldown) are *always*
        available — their whole point is to surface state about the
        integration itself, including during failures.

        The one exception is an entity from a per-item family whose item has
        left the portfolio — a holding sold, a market exited, a cash account
        closed.  Reporting Unknown (or worse, a stale history-derived figure)
        makes a closed position look live, so those go unavailable instead,
        which is the cue that the device is ready to delete. As with the
        holding_closed activity event, that is only ever concluded from a
        valid source list (including an authoritative empty list); a missing
        or malformed one means the endpoint failed, not that everything
        vanished. See ``_dynamic_item_present``.
        """
        if self._sub_key == "_integration":
            return True
        if not super().available:
            return False
        if self._optional_source_present() is False:
            return False
        if not self._coordinator.data:
            # Very first poll cycle, before any data exists.
            return self._coordinator.last_update_success
        backing = _BACKING_KEYS.get(self._sub_key) or _BACKING_KEYS.get(self._device_group)
        if backing and backing not in self._coordinator.data:
            return False
        present = self._dynamic_item_present()
        return True if present is None else present
