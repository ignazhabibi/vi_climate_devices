"""Tests for the Viessmann Heat select platform."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.select import (
    SelectEntityDescription,
    SelectService,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from pytest_homeassistant.common import MockConfigEntry
from vi_api_client import (
    FeatureConstraints,
    FeatureValue,
    FixtureViClient,
    ViCommandRejectedError,
)

from custom_components.vi_climate_devices.const import DOMAIN
from custom_components.vi_climate_devices.exceptions import config_entry_auth_failed
from custom_components.vi_climate_devices.select import (
    ViClimateSelect,
    _discover_selects,
)
from custom_components.vi_climate_devices.switch import _discover_switches

# Heating circuit, DHW, and ventilation modes have no select; the battery
# control mode of the Vitocharge Evolution 08 is a defined select.
SELECT_FIXTURE = "VitochargeEvolution08"
SELECT_FEATURE = "ess.battery.control.mode.active"
SELECT_ENTITY = "select.e3_vitocharge_evolution_08_battery_control_mode"


async def _setup_integration(hass: HomeAssistant, client: FixtureViClient) -> None:
    """Set up the integration with the given fixture client."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "client_id": "123",
            "token": {"access_token": "mock", "expires_at": 9999999999},
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.vi_climate_devices.ViessmannClient",
            return_value=client,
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


@pytest.mark.asyncio
async def test_select_handles_device_removed_by_refresh() -> None:
    """Do not expose stale options after the coordinator loses a device."""
    # Arrange: Build a select using the fixture's writable DHW mode feature.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature_name = "heating.dhw.operating.modes.active"
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateSelect(
        coordinator,
        "device",
        feature_name,
        SelectEntityDescription(key=feature_name),
    )

    # Act: Simulate a refresh which removes the device.
    coordinator.data = {}

    # Assert: State, availability, and attempted writes fail safely.
    assert entity.feature_data is None
    assert entity.current_option is None
    assert not entity.available

    # Act and assert: A write and a new entity both require an available device.
    with pytest.raises(HomeAssistantError) as error:
        await entity.async_select_option("efficient")

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "feature_unavailable"
    assert error.value.translation_placeholders is None

    with pytest.raises(ValueError, match="Device missing"):
        ViClimateSelect(
            MagicMock(data={}),
            "missing",
            feature_name,
            SelectEntityDescription(key=feature_name),
        )


@pytest.mark.asyncio
async def test_heating_and_dhw_modes_have_no_select(hass: HomeAssistant, mock_client):
    """Set heating circuit and DHW modes only through climate and water heater."""
    # Act: Set up the integration with the Vitocal 250-A fixture.
    await _setup_integration(hass, mock_client)

    # Assert: No select exists, the climate and water heater entities do.
    assert hass.states.async_entity_ids("select") == []
    assert hass.states.get("climate.e3_vitocal_16_heating_circuit") is not None
    assert hass.states.get("water_heater.e3_vitocal_16_dhw_water_heater") is not None


@pytest.mark.asyncio
async def test_select_creation_and_services(hass: HomeAssistant):
    """Translate the options of a defined select and write the API value."""
    # Arrange: Spy on writes of the energy storage fixture client.
    client = FixtureViClient(SELECT_FIXTURE)
    client.set_feature = AsyncMock(wraps=client.set_feature)
    await _setup_integration(hass, client)

    # Assert: The initial state and options come from the fixture.
    state = hass.states.get(SELECT_ENTITY)
    assert state is not None
    assert state.state == "nothing"
    assert state.attributes["options"] == [
        "power_control_mode",
        "nothing",
        "pcc_control_mode",
    ]

    # Act: Select another option.
    await hass.services.async_call(
        "select",
        SelectService.SELECT_OPTION,
        {"entity_id": SELECT_ENTITY, "option": "power_control_mode"},
        blocking=True,
    )

    # Assert: The option is written and shown.
    assert client.set_feature.call_count == 1
    args, _ = client.set_feature.call_args
    assert args[1].name == SELECT_FEATURE
    assert args[2] == "powerControlMode"
    state = hass.states.get(SELECT_ENTITY)
    assert state is not None
    assert state.state == "power_control_mode"


@pytest.mark.asyncio
async def test_select_error_handling(hass: HomeAssistant):
    """Roll back the optimistic option when the write fails."""
    # Arrange: Fail every write.
    client = FixtureViClient(SELECT_FIXTURE)
    client.set_feature = AsyncMock(side_effect=HomeAssistantError("API Error"))
    await _setup_integration(hass, client)

    # Act: Try to change the option.
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "select",
            SelectService.SELECT_OPTION,
            {"entity_id": SELECT_ENTITY, "option": "power_control_mode"},
            blocking=True,
        )

    # Assert: The error is translated and the previous option is restored.
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "selection_failed"
    assert error.value.translation_placeholders is None
    assert isinstance(error.value.__cause__, HomeAssistantError)
    state = hass.states.get(SELECT_ENTITY)
    assert state is not None
    assert state.state == "nothing"


@pytest.mark.asyncio
async def test_select_api_rejection(hass: HomeAssistant):
    """Roll back the optimistic option when the API rejects the command."""

    # Arrange: Reject every write command.
    client = FixtureViClient(SELECT_FIXTURE)
    client.set_feature = AsyncMock(
        side_effect=ViCommandRejectedError("Rejected", reason="COMMAND_NOT_EXECUTABLE")
    )
    await _setup_integration(hass, client)

    # Act: Try to change the option.
    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(
            "select",
            SelectService.SELECT_OPTION,
            {"entity_id": SELECT_ENTITY, "option": "power_control_mode"},
            blocking=True,
        )

    # Assert: The rejection is translated and the previous option is restored.
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "command_rejected"
    assert error.value.translation_placeholders is None
    state = hass.states.get(SELECT_ENTITY)
    assert state is not None
    assert state.state == "nothing"


@pytest.mark.asyncio
async def test_fallback_select_keeps_the_api_options() -> None:
    """Offer the raw API values of an auto-discovered select."""
    # Arrange: Load the fixture whose system interface mode has no definition.
    device = (
        await FixtureViClient(SELECT_FIXTURE).get_full_installation_status("99999")
    )[0]

    # Act: Discover the fixture's selects.
    entities = {
        entity.entity_description.key: entity
        for entity in _discover_selects(MagicMock(data={"device": device}))
    }

    # Assert: The fallback keeps the API values and starts disabled.
    fallback = entities["ess.systemInterface.mode.active"]
    assert fallback.entity_description.translation_key is None
    assert fallback.options == ["timeToLive", "heartbeat"]
    assert fallback.current_option == "heartbeat"
    assert fallback.entity_registry_enabled_default is False


@pytest.mark.asyncio
async def test_select_preserves_reauthentication_failure() -> None:
    """Preserve reauthentication signals from a select action."""
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature_name = "heating.dhw.operating.modes.active"
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(side_effect=config_entry_auth_failed())
    entity = ViClimateSelect(
        coordinator,
        "device",
        feature_name,
        SelectEntityDescription(key=feature_name, name="Mode"),
    )

    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ConfigEntryAuthFailed) as error,
    ):
        await entity.async_select_option("off")

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "authentication_failed"
    # Assert: The unconfirmed option is not left visible after the failure.
    assert entity.current_option == "efficient"


@pytest.mark.asyncio
async def test_select_options_reject_non_string_shapes() -> None:
    """Build options only from string entries, never by stringifying JSON."""
    # Arrange: Replace the mode constraints with options carrying mixed shapes.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature_name = "heating.dhw.operating.modes.active"
    constraints = FeatureConstraints(
        options=(
            5,
            True,
            ["efficient"],
            {"value": 5},
            {"label": "misplaced"},
            {"value": "ok"},
            "standby",
        ),
    )
    feature = device.get_feature(feature_name)
    assert feature is not None
    feature = dataclasses.replace(feature, constraints=constraints, is_enabled=True)
    coordinator = MagicMock(
        data={"device": dataclasses.replace(device, features=[feature])}
    )
    entity = ViClimateSelect(
        coordinator,
        "device",
        feature_name,
        SelectEntityDescription(key=feature_name),
    )

    # Act and assert: Only strings and string-valued entries become options.
    assert entity.options == ["ok", "standby"]


@pytest.mark.parametrize(
    ("value", "expected_current_option"),
    [
        ("efficient", "efficient"),
        (5, None),
        (["efficient"], None),
        ({"active": "efficient"}, None),
        ("bogus", None),
    ],
)
@pytest.mark.asyncio
async def test_select_reports_unknown_state_for_non_option_values(
    mock_client, value: FeatureValue, expected_current_option: str | None
) -> None:
    """Expose unknown states for values outside the announced options.

    The non-string cases pin that states are never fabricated by converting
    arbitrary JSON lists or objects to strings.
    """
    # Arrange: Build a select whose feature carries the given value.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.dhw.operating.modes.active"
    feature = dataclasses.replace(
        device.get_feature(feature_name), value=value, is_enabled=True
    )
    coordinator = MagicMock(
        data={"device": dataclasses.replace(device, features=[feature])}
    )
    entity = ViClimateSelect(
        coordinator,
        "device",
        feature_name,
        SelectEntityDescription(key=feature_name),
    )

    # Act and assert: Only announced string options become states.
    assert entity.current_option == expected_current_option
    assert entity.available


@pytest.mark.asyncio
async def test_select_translates_client_validation_error(mock_client) -> None:
    """Translate client value validation without exposing its detail."""
    # Arrange: Reject the next write at the client's control-contract boundary.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.dhw.operating.modes.active"
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(side_effect=ValueError("private detail"))
    entity = ViClimateSelect(
        coordinator,
        "device",
        feature_name,
        SelectEntityDescription(key=feature_name, name="Mode"),
    )

    # Act and assert: The rejection surfaces as a translated error only.
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as error,
    ):
        await entity.async_select_option("off")

    assert error.value.translation_key == "command_rejected"
    assert isinstance(error.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_select_updates_options_and_api_mapping_dynamically() -> None:
    """Track option changes after refresh for both state reads and writes."""
    # Arrange: Build a defined translated select from the battery control fixture.
    device = (
        await FixtureViClient(SELECT_FIXTURE).get_full_installation_status("99999")
    )[0]
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateSelect(
        coordinator,
        "device",
        SELECT_FEATURE,
        SelectEntityDescription(
            key=SELECT_FEATURE,
            translation_key="battery_control_mode",
        ),
    )
    assert "new_control_mode" not in entity.options

    # Act: Refresh the device with a newly advertised camelCase option as active.
    base_feature = device.get_feature(SELECT_FEATURE)
    assert base_feature is not None
    updated_feature = dataclasses.replace(
        base_feature,
        value="newControlMode",
        constraints=FeatureConstraints(options=("nothing", "newControlMode")),
    )
    coordinator.data = {
        "device": dataclasses.replace(device, features=[updated_feature])
    }

    # Assert: New option is visible, recognized as current, and mapped back on write.
    assert entity.options == ["nothing", "new_control_mode"]
    assert entity.current_option == "new_control_mode"
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_select_option("new_control_mode")
    coordinator.async_set_feature.assert_awaited_once_with(
        "device", SELECT_FEATURE, "newControlMode"
    )


@pytest.mark.asyncio
async def test_auto_discovered_select_and_switch_partition_by_options() -> None:
    """Classify writable controls by advertised options so they never flap."""
    # Arrange: Cover empty options, boolean-only options, and multi-mode enums
    # whose current value happens to be boolean-like ("off").
    device = (
        await FixtureViClient(SELECT_FIXTURE).get_full_installation_status("99999")
    )[0]
    base_feature = device.get_feature(SELECT_FEATURE)
    assert base_feature is not None
    features = [
        dataclasses.replace(
            base_feature,
            name="heating.custom.emptyOptions",
            value="none",
            constraints=FeatureConstraints(options=()),
        ),
        dataclasses.replace(
            base_feature,
            name="heating.custom.booleanControl",
            value="on",
            constraints=FeatureConstraints(options=("on", "off")),
        ),
        dataclasses.replace(
            base_feature,
            name="heating.custom.enumCurrentlyOff",
            value="off",
            constraints=FeatureConstraints(options=("off", "eco", "comfort")),
        ),
        dataclasses.replace(
            base_feature,
            name="heating.custom.modeControl",
            value="auto",
            constraints=FeatureConstraints(options=("auto", "manual")),
        ),
    ]
    custom_device = dataclasses.replace(device, features=features)
    coordinator = MagicMock(data={"device": custom_device})

    # Act: Run both fallback discoverers on the same snapshot.
    select_keys = [
        entity.entity_description.key for entity in _discover_selects(coordinator)
    ]
    switch_keys = [
        entity.entity_description.key for entity in _discover_switches(coordinator)
    ]

    # Assert: Multi-option enums stay selects even when "off"; boolean-only stays switch.
    assert select_keys == [
        "heating.custom.enumCurrentlyOff",
        "heating.custom.modeControl",
    ]
    assert switch_keys == ["heating.custom.booleanControl"]
