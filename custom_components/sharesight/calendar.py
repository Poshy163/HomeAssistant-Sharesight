"""Dividend calendar for the Sharesight integration.

Exposes one calendar entity per portfolio containing every received payout
plus announced-but-unpaid dividends (from the coordinator's forward payouts
window), so upcoming income shows up in HA calendar cards and can trigger
calendar-based automations.  Each payout with a known ex-dividend date also
contributes a distinct "ex-dividend" entry on that date (its own uid/dedupe
key) so users can automate against a holding going ex.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import date, timedelta
from hashlib import sha256
from operator import attrgetter

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import analytics
from .const import APP_VERSION
from .coordinator import SharesightCoordinator
from .data import SharesightConfigEntry
from .entity import SharesightBaseEntity

PARALLEL_UPDATES = 0


def _payout_date(payout: dict) -> date | None:
    """Best-effort payment date for a payout entry."""
    raw = analytics.payout_pay_date(payout)
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError, TypeError:
        return None


def _ex_dividend_date(payout: dict) -> date | None:
    """Ex-dividend date for a payout entry, or None when absent/unparseable.

    The V2 payout carries the ex date as ``goes_ex_on`` (the derived forecast
    shape uses ``ex_date``); either can be an empty string when the company
    event has no ex date, which must be skipped rather than emitted (W5).
    """
    raw = analytics.payout_ex_date(payout)
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError, TypeError:
        return None


def _payout_symbol(payout: dict) -> str:
    """Instrument symbol for a payout, mirroring the income sensors."""
    holding = payout.get("holding")
    instrument = holding.get("instrument") if isinstance(holding, dict) else None
    return str(
        payout.get("symbol")
        or payout.get("instrument_code")
        or (instrument.get("code") if isinstance(instrument, dict) else None)
        or payout.get("company_name", "")
        or "Dividend"
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SharesightConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    runtime_data = entry.runtime_data
    coordinator: SharesightCoordinator = runtime_data.coordinator
    portfolio_id = runtime_data.portfolio_id
    edge = runtime_data.edge

    async_add_entities([SharesightDividendCalendar(coordinator, portfolio_id, edge)])


class SharesightDividendCalendar(SharesightBaseEntity, CalendarEntity):
    """Calendar of received and announced dividends for the portfolio."""

    _attr_icon = "mdi:hand-coin"
    _attr_translation_key = "dividends"
    _event_sources: tuple | None = None
    _events: list[CalendarEvent]

    def __init__(self, coordinator, portfolio_id, edge):
        super().__init__(coordinator, portfolio_id, edge)
        self._attr_unique_id = f"{self._resource_id}_dividend_calendar_{APP_VERSION}"
        self.entity_id = f"calendar.sharesight_dividends_{self._resource_id}"
        # Attach to the existing Income device (same identifiers as the
        # income sensors in sensor.py).
        self._attr_device_info = self._service_device_info("income", "Income", "Income")

    @property
    def available(self) -> bool:
        data = self.coordinator.data or {}
        income = data.get("income_report") or {}
        return super().available and bool(
            income.get("payouts_available")
            or income.get("upcoming_payouts_available")
            or isinstance(data.get("investment_maturities"), list)
        )

    def _build_events(self) -> list[CalendarEvent]:
        """Materialize the calendar once per changed source, shared by state and range queries."""
        data = self.coordinator.data or {}
        income = data.get("income_report") or {}
        received = income.get("payouts") or []
        upcoming = income.get("upcoming_payouts") or []
        maturities = data.get("investment_maturities") or []
        currency = self.coordinator.portfolio_currency
        # The coordinator publishes new snapshots. Equal lists also cover a
        # normal price update that reused the slower payout feeds.
        sources = (received, upcoming, maturities, currency)
        if self._event_sources == sources:
            return self._events

        events: list[CalendarEvent] = []
        seen: set[tuple] = set()
        for payout in received + upcoming:
            if not isinstance(payout, dict):
                continue
            if str(payout.get("state") or payout.get("status") or "").lower() == "rejected":
                continue
            symbol = _payout_symbol(payout)
            try:
                amount_details = analytics.monetary_amount_details(
                    payout,
                    payout.get("amount", 0),
                    currency,
                )
                amount = amount_details["amount"] or 0.0
                dedupe_amount = amount_details["native_amount"]
            except ValueError, TypeError:
                amount = 0.0
                dedupe_amount = payout.get("amount")

            ident = payout.get("id")
            if ident in (None, ""):
                # Some pending announcements have no payout ID. Distinguish
                # same-day payouts from different holdings without exposing
                # the amount or symbol in the calendar UID.
                fields = (
                    payout.get("holding_id"),
                    symbol,
                    dedupe_amount,
                    payout.get("currency_code"),
                )
                ident = sha256(repr(fields).encode()).hexdigest()[:24]
            ident = str(ident)

            # Payment-date event: the received/announced payout on its pay date.
            day = _payout_date(payout)
            if day is not None:
                # A payout paid today can appear in both the historic and the
                # forward window — emit it once.
                dedupe_key = ("pay", ident, day)
                if dedupe_key not in seen:
                    seen.add(dedupe_key)

                    summary = f"{symbol} dividend"
                    if amount:
                        summary += f" {amount:.2f} {currency}"

                    description_parts = [payout.get("company_name") or symbol]
                    state = payout.get("state") or payout.get("status")
                    if state:
                        description_parts.append(f"State: {state}")
                    goes_ex = payout.get("goes_ex_on") or payout.get("ex_date")
                    if goes_ex:
                        description_parts.append(f"Ex-dividend: {str(goes_ex)[:10]}")

                    events.append(
                        CalendarEvent(
                            start=day,
                            end=day + timedelta(days=1),
                            summary=summary,
                            description="\n".join(str(p) for p in description_parts if p),
                            uid=f"{self._resource_id}_pay_{ident}_{day.isoformat()}",
                        )
                    )

            # Ex-dividend event (W5): a distinct calendar entry on the ex date,
            # so users can automate against "goes ex tomorrow".  It carries its
            # OWN dedupe key (prefixed so it never clashes with the payment
            # event's key above, even when both fall on the same day) and a
            # stable, distinct uid.  Payouts with no ex date are skipped.
            ex_day = _ex_dividend_date(payout)
            if ex_day is not None:
                ex_dedupe = ("ex", ident, ex_day)
                if ex_dedupe not in seen:
                    seen.add(ex_dedupe)

                    ex_summary = f"{symbol} ex-dividend"
                    if amount:
                        ex_summary += f" {amount:.2f} {currency}"

                    ex_parts = [
                        payout.get("company_name") or symbol,
                        "Ex-dividend date",
                    ]
                    pay_on = payout.get("paid_on") or payout.get("date")
                    if pay_on:
                        ex_parts.append(f"Pays: {str(pay_on)[:10]}")
                    ex_state = payout.get("state") or payout.get("status")
                    if ex_state:
                        ex_parts.append(f"State: {ex_state}")

                    uid = f"{self._resource_id}_exdiv_{ident}_{ex_day.isoformat()}"

                    events.append(
                        CalendarEvent(
                            start=ex_day,
                            end=ex_day + timedelta(days=1),
                            summary=ex_summary,
                            description="\n".join(str(p) for p in ex_parts if p),
                            uid=uid,
                        )
                    )

        for investment in maturities:
            if not isinstance(investment, dict) or investment.get("id") in (None, ""):
                continue
            try:
                day = date.fromisoformat(investment.get("maturity_date"))
            except ValueError, TypeError:
                continue
            key = ("maturity", str(investment["id"]), day)
            if key in seen:
                continue
            seen.add(key)
            name = investment.get("name") or investment.get("code") or "Investment"
            events.append(
                CalendarEvent(
                    start=day,
                    end=day + timedelta(days=1),
                    summary=f"{name} matures",
                    uid=f"{self._resource_id}_maturity_{investment['id']}",
                )
            )
        events.sort(key=lambda ev: ev.start)
        self._event_sources = sources
        self._events = events
        return events

    @property
    def event(self) -> CalendarEvent | None:
        """Return today's or the next all-day event, including maturities."""
        today = dt_util.now().date()
        events = self._build_events()
        index = bisect_left(events, today, key=attrgetter("start"))
        return events[index] if index < len(events) else None

    async def async_get_events(self, hass, start_date, end_date) -> list[CalendarEvent]:
        """Return all dividend events overlapping the requested window."""
        if start_date >= end_date:
            return []
        events = self._build_events()
        first = bisect_left(events, dt_util.as_local(start_date).date(), key=attrgetter("start"))
        last = bisect_right(events, dt_util.as_local(end_date).date(), key=attrgetter("start"))
        return [
            ev
            for ev in events[first:last]
            if ev.start_datetime_local < end_date and ev.end_datetime_local > start_date
        ]
