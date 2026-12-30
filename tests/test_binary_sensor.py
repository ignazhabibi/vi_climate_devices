"""Tests for the Viessmann Heat binary sensor platform."""

import dataclasses
import logging
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from vi_api_client import Feature, FeatureValue, FixtureViClient

from custom_components.vi_climate_devices.binary_sensor import ViClimateBinarySensor
from custom_components.vi_climate_devices.const import DOMAIN


@pytest.mark.asyncio
async def test_binary_sensor_handles_device_removed_by_refresh() -> None:
    """Expose an unavailable state when a refreshed device is no longer present."""
    # Arrange: Build an auto-discovered entity from a fixture device.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature = device.features[0]
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateBinarySensor(
        coordinator,
        "device",
        feature.name,
        BinarySensorEntityDescription(key=feature.name),
    )

    # Act: Simulate a refresh which no longer includes the device.
    coordinator.data = {}

    # Assert: Entity state clears and the entity becomes unavailable.
    assert entity.feature_data is None
    assert entity.is_on is None
    assert not entity.available
    assert entity.available is False

    # Act and assert: An entity cannot be created for an absent device.
    with pytest.raises(ValueError, match="Device missing"):
        ViClimateBinarySensor(
            MagicMock(data={}),
            "missing",
            feature.name,
            BinarySensorEntityDescription(key=feature.name),
        )


@pytest.mark.parametrize(
    ("device_name", "entity_id", "expected_disabled_by"),
    [
        pytest.param(
            "Vitocal250A",
            "binary_sensor.e3_vitocal_16_dhw_status",
            er.RegistryEntryDisabler.INTEGRATION,
            id="tested-device-disabled",
        ),
        pytest.param(
            "Vitocal252A",
            "binary_sensor.vitocal252a_dhw_status",
            None,
            id="untested-device-enabled",
        ),
    ],
)
@pytest.mark.asyncio
async def test_binary_sensor_discovers_generic_on_off_string(
    hass: HomeAssistant,
    device_name: str,
    entity_id: str,
    expected_disabled_by: er.RegistryEntryDisabler | None,
):
    """Test that a feature with 'on'/'off' string value IS created as a binary sensor.

    Using real fixture key: heating.dhw.status (value: "on")
    This feature is NOT in BINARY_SENSOR_TYPES, so it tests the generic discovery.
    Only devices in TESTED_DEVICES create it disabled by default.
    """
    mock_client = FixtureViClient(device_name)
    # Arrange: Setup integration and mock client fixture.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "1", "token": "x"})
    entry.add_to_hass(hass)

    # Note: MockClient provided by fixture.

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        # Act: Initialize the integration to trigger discovery.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Assert: Verify the generic 'on' feature is discovered as a binary sensor.
        registry = er.async_get(hass)

        reg_entry = registry.async_get(entity_id)
        assert reg_entry is not None
        assert reg_entry.disabled_by is expected_disabled_by

        # Cleanup: Unload the integration to prevent thread leaks.
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("value", "expected_is_on"),
    [
        (True, True),
        ("on", True),
        ("active", True),
        (False, False),
        ("off", False),
        ("inactive", False),
        ("standby", None),
    ],
)
@pytest.mark.asyncio
async def test_binary_sensor_preserves_boolean_representations(
    value: FeatureValue, expected_is_on: bool | None
) -> None:
    """Interpret supported boolean representations without losing availability.

    The "standby" case pins that a semantically invalid value yields an
    unknown state while the entity stays available.
    """
    # Arrange: Build a binary sensor whose feature carries the given value.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature = dataclasses.replace(device.features[0], value=value, is_enabled=True)
    coordinator = MagicMock(
        data={"device": dataclasses.replace(device, features=[feature])}
    )
    entity = ViClimateBinarySensor(
        coordinator,
        "device",
        feature.name,
        BinarySensorEntityDescription(key=feature.name),
    )

    # Act and assert: The state reflects the value while the entity stays available.
    assert entity.is_on is expected_is_on
    assert entity.available


@pytest.mark.asyncio
async def test_binary_sensor_feature_discovered_after_setup_is_added_once(
    hass: HomeAssistant, mock_client
) -> None:
    """Test a new boolean-like feature is added dynamically without duplicates."""
    # Arrange: Set up the integration with the original fixture feature set.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "1", "token": "x"})
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = entry.runtime_data
    device_key, device = next(iter(coordinator.data.items()))
    feature = Feature(
        name="custom.dynamic.status",
        value="on",
        unit=None,
        is_enabled=True,
        is_ready=True,
    )
    coordinator.data = {
        device_key: dataclasses.replace(device, features=[*device.features, feature])
    }

    # Act: Publish the updated device twice through the coordinator seam.
    coordinator.async_update_listeners()
    coordinator.async_update_listeners()
    await hass.async_block_till_done()

    # Assert: One fallback binary sensor appears for the newly exposed feature.
    registry = er.async_get(hass)
    unique_id = f"{device.gateway_serial}-{device.id}-{feature.name}"
    entries = [
        item
        for item in registry.entities.values()
        if item.platform == DOMAIN and item.unique_id == unique_id
    ]
    assert len(entries) == 1
    # The tested Vitocal 250-A creates fallback entities disabled by default.
    assert entries[0].disabled_by is er.RegistryEntryDisabler.INTEGRATION

    # Cleanup: Unload the integration to stop the coordinator listener.
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_enabled_dynamic_entity_does_not_race_across_consecutive_updates(
    hass: HomeAssistant, mock_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Two consecutive updates before registration finish add an enabled entity once."""
    # Arrange: Set up the integration before the device reports the solar pump.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "x"})
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    coordinator = entry.runtime_data
    device_key, device = next(iter(coordinator.data.items()))
    solar_pump = Feature(
        name="heating.solar.pumps.circuit.status",
        value="on",
        unit=None,
        is_enabled=True,
        is_ready=True,
    )
    coordinator.data = {
        device_key: dataclasses.replace(device, features=[*device.features, solar_pump])
    }

    # Act: Fire two synchronous listener updates before the event loop registers it.
    with caplog.at_level(logging.ERROR):
        coordinator.async_update_listeners()
        coordinator.async_update_listeners()
        await hass.async_block_till_done()

    # Assert: The enabled entity is registered once without duplicate unique-ID errors.
    assert not any(
        "does not generate unique IDs" in rec.message for rec in caplog.records
    )
    registry = er.async_get(hass)
    unique_id = f"{device.gateway_serial}-{device.id}-{solar_pump.name}"
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id)
    assert entity_id is not None
    assert hass.states.get(entity_id) is not None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_user_deleted_entity_is_not_recreated_on_next_update(
    hass: HomeAssistant, mock_client
) -> None:
    """Deleting a registry entity does not cause the next coordinator update to re-add it."""
    # Arrange: Set up the integration and locate a disabled binary sensor entry.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "x"})
    entry.add_to_hass(hass)

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    entity_id = "binary_sensor.e3_vitocal_16_dhw_status"
    assert registry.async_get(entity_id) is not None

    # Act: Delete the entity from the registry and publish a subsequent refresh.
    registry.async_remove(entity_id)
    entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()

    # Assert: The deleted entity stays absent while the entry remains loaded.
    assert registry.async_get(entity_id) is None

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("feature_name", "expected_name"),
    [
        (
            "heating.circuits.0.operating.programs.summerEco.active",
            "E3_Vitocal_16 Summer Eco Mode",
        ),
        ("heating.operating.programs.holiday.active", "E3_Vitocal_16 Holiday Mode"),
        (
            "heating.operating.programs.holidayAtHome.active",
            "E3_Vitocal_16 Holiday at Home Mode",
        ),
    ],
)
@pytest.mark.asyncio
async def test_special_state_binary_sensors(
    hass: HomeAssistant, mock_client, feature_name: str, expected_name: str
):
    """Expose summer eco and holiday programs as disabled, named binary sensors."""
    # Arrange: Set up the integration with the Vitocal250A fixture.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "client_id": "123",
            "token": {
                "access_token": "mock_access_token",
                "refresh_token": "mock_refresh_token",
                "expires_at": 3800000000,
                "token_type": "Bearer",
            },
        },
    )
    entry.add_to_hass(hass)
    device = (await mock_client.get_full_installation_status("99999"))[0]

    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=mock_client,
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.async_get_config_entry_implementation",
            return_value=MagicMock(),
        ),
        patch(
            "homeassistant.helpers.config_entry_oauth2_flow.OAuth2Session.async_ensure_token_valid",
            return_value=None,
        ),
        patch("custom_components.vi_climate_devices.HAAuth"),
    ):
        # Act: Initialize the integration.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Assert: The feature keeps its unique ID and is disabled by default.
        registry = er.async_get(hass)
        unique_id = f"{device.gateway_serial}-{device.id}-{feature_name}"
        entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, unique_id)
        assert entity_id is not None
        registry_entry = registry.async_get(entity_id)
        assert registry_entry is not None
        assert registry_entry.translation_key is not None
        assert registry_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None

        # Act: Enable the entity and reload the integration.
        registry.async_update_entity(entity_id, disabled_by=None)
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        # Assert: The enabled entity reports its state with a translated name.
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "off"
        assert state.attributes["friendly_name"] == expected_name

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
