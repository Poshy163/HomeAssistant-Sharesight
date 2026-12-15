"""Runtime data types for the Sharesight integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry

if TYPE_CHECKING:
    from .coordinator import SharesightCoordinator


@dataclass
class SharesightRuntimeData:
    """State for a single configured portfolio, stored on the config entry.

    Holds the API connection and discovery state for this portfolio.
    """

    coordinator: SharesightCoordinator
    client: Any
    portfolio_id: Any
    edge: bool
    # The display names of the per-item entities each platform has already
    # created.  Kept as lists because __init__'s stale-device pruning rewrites
    # them in place, with a parallel set for membership tests: the discovery
    # callback runs on every coordinator refresh and used to do a linear scan
    # of these lists once per (item x description) pair.
    market_sensors: list[Any] = field(default_factory=list)
    cash_sensors: list[Any] = field(default_factory=list)
    # The startup and manual history imports share one entry-scoped task.
    backfill_task: asyncio.Task[None] | None = None
    # Display-name membership for dynamic discovery callbacks.
    created_unique_ids: set[str] = field(default_factory=set)
    # Actual sensor registry identities claimed during this platform setup.
    # Kept separate from display names so historical candidate adoption is
    # one-to-one even when two old slug recipes collide.
    claimed_sensor_unique_ids: set[str] = field(default_factory=set)
    discovered_holdings: set[str] = field(default_factory=set)
    # Registry identities and discovery names owned by each per-item device.
    device_sensor_claims: dict[str, dict[str, str]] = field(default_factory=dict)
    last_prune_poll: int | None = None
    # device_id -> consecutive polls its item has been missing from the
    # portfolio, counted only while auto-removal is enabled (see __init__).
    stale_device_strikes: dict[str, int] = field(default_factory=dict)


type SharesightConfigEntry = ConfigEntry[SharesightRuntimeData]
