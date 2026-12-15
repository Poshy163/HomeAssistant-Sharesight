"""Contract checks for the on-demand public label action."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import ServiceValidationError
import pytest
import voluptuous as vol

from custom_components.sharesight import services


@pytest.mark.parametrize("label", [None, "Long term", "  spaced label  ", "Growth/Income"])
@pytest.mark.parametrize("consolidated", [None, False, True])
def test_label_action_preserves_exact_names_options_and_envelope(monkeypatch, label, consolidated):
    response = {"labels": [], "api_transaction": {"id": 123}}
    coordinator = SimpleNamespace(
        async_get_labels=AsyncMock(return_value=response), lockout_seconds_remaining=0
    )
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_args: coordinator)
    fields = {}
    if label is not None:
        fields["label"] = label
    if consolidated is not None:
        fields["consolidated"] = consolidated
    call = SimpleNamespace(data=services.GET_LABELS_SCHEMA(fields))

    assert asyncio.run(services._get_labels(None, call)) is response
    coordinator.async_get_labels.assert_awaited_once_with(label, consolidated=consolidated)


@pytest.mark.parametrize("label", ["", " \t\n", ".", "..", 1, True, [], {}])
def test_invalid_label_action_names_are_rejected_by_the_schema(label):
    with pytest.raises(vol.Invalid):
        services.GET_LABELS_SCHEMA({"label": label})


def test_label_action_obeys_existing_global_cooldown(monkeypatch):
    coordinator = SimpleNamespace(async_get_labels=AsyncMock(), lockout_seconds_remaining=30)
    monkeypatch.setattr(services, "_resolve_coordinator", lambda *_args: coordinator)
    with pytest.raises(ServiceValidationError) as raised:
        asyncio.run(services._get_labels(None, SimpleNamespace(data={})))
    assert raised.value.translation_key == "api_lockout"
    coordinator.async_get_labels.assert_not_awaited()
