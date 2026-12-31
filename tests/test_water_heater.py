"""Tests for ViClimate water heater entities."""

from collections.abc import Sequence
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.water_heater import (
    STATE_ECO,
    STATE_GAS,
    STATE_HEAT_PUMP,
    STATE_PERFORMANCE,
    # TODO(HA 2026.10): Import WaterHeaterEntityFeature from
    # homeassistant.components.water_heater.const and drop the pyright ignore.
    WaterHeaterEntityFeature,  # pyright: ignore[reportPrivateImportUsage]
    WaterHeaterService,
    WaterHeaterServiceArgument,
)
from homeassistant.const import STATE_OFF
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry
from vi_api_client import (
    Device,
    Feature,
    FeatureConstraints,
    FeatureValue,
    FixtureViClient,
    GatewayDeviceRefreshResult,
    ViCommandRejectedError,
)

from custom_components.vi_climate_devices.const import DOMAIN, FEATURE_SUCCESSORS
from custom_components.vi_climate_devices.water_heater import (
    FEATURE_CURRENT_TEMP,
    FEATURE_MODE,
    FEATURE_TARGET_TEMP,
    ViClimateWaterHeater,
)


@pytest.mark.asyncio
async def test_water_heater_handles_missing_controls_after_refresh() -> None:
    """Clear water-heater state and reject commands when controls disappear."""
    # Arrange: Build an entity from a device that initially has both controls.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act: Simulate a refresh which removes the device and its controls.
    coordinator.data = {}

    # Assert: Read state falls back safely and writes explain the unavailable control.
    assert not entity.available
    assert entity.native_current_temperature is None
    assert entity.native_target_temperature is None
    assert entity.current_operation is None
    assert entity.operation_list == [STATE_OFF, STATE_ECO, STATE_PERFORMANCE]

    # Act and assert: Missing controls cannot accept values or mode changes.
    await entity.async_set_temperature()
    with pytest.raises(HomeAssistantError) as temperature_error:
        await entity.async_set_temperature(temperature=45)
    assert temperature_error.value.translation_domain == DOMAIN
    assert temperature_error.value.translation_key == "feature_unavailable"
    assert temperature_error.value.translation_placeholders is None

    with pytest.raises(HomeAssistantError) as mode_error:
        await entity.async_set_operation_mode(STATE_ECO)
    assert mode_error.value.translation_domain == DOMAIN
    assert mode_error.value.translation_key == "feature_unavailable"
    assert mode_error.value.translation_placeholders is None

    # Act and assert: A water-heater entity requires its device at construction time.
    with pytest.raises(ValueError, match="Device missing"):
        ViClimateWaterHeater(MagicMock(data={}), "missing", target_feature)


@pytest.mark.asyncio
async def test_water_heater_uses_requested_mode_when_device_lists_no_match() -> None:
    """Attempt a requested operation when an older device omits its mode list."""
    # Arrange: Use a real target feature with a coordinator that accepts writes.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act: Request an operation that has no known candidates for this device.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_operation_mode("legacy-mode")

    # Assert: The command attempts the requested mode rather than silently ignoring it.
    coordinator.async_set_feature.assert_awaited_once_with(
        "device", FEATURE_MODE, "legacy-mode"
    )


@pytest.mark.asyncio
async def test_water_heater_uses_standard_fallback_without_mode_constraints() -> None:
    """Send the standard API fallback when an older device omits mode options."""
    # Arrange: Remove only the optional mode constraint from a valid fixture device.
    fixture_device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    device = replace(
        fixture_device,
        features=[
            replace(feature, constraints=None)
            if feature.name == FEATURE_MODE
            else feature
            for feature in fixture_device.features
        ],
    )
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act: Request the supported off operation without advertised API options.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_operation_mode(STATE_OFF)

    # Assert: The documented off fallback is sent to the device.
    coordinator.async_set_feature.assert_awaited_once_with(
        "device", FEATURE_MODE, "off"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device_name", "api_mode", "api_modes", "ha_mode", "expected_api_mode"),
    [
        pytest.param(
            "Vitodens200W",
            "balanced",
            ("balanced", "off"),
            STATE_GAS,
            "balanced",
            id="vitodens-balanced-is-gas",
        ),
        pytest.param(
            "Vitodens200W",
            "standard",
            ("standard", "off"),
            STATE_GAS,
            "standard",
            id="vitodens-standard-is-gas",
        ),
        pytest.param(
            "Vitodens300W-B3HF-19",
            "balanced",
            ("balanced", "off"),
            STATE_GAS,
            "balanced",
            id="e3-vitodens-balanced-is-gas",
        ),
        pytest.param(
            "Vitocal250A",
            "balanced",
            ("balanced", "off"),
            STATE_HEAT_PUMP,
            "balanced",
            id="vitocal-balanced-is-heat-pump",
        ),
    ],
)
async def test_water_heater_maps_device_family_operation_modes(
    device_name: str,
    api_mode: str,
    api_modes: Sequence[str],
    ha_mode: str,
    expected_api_mode: str,
) -> None:
    """Expose and set device-family-specific water-heater operations."""
    # Arrange: Create a device with the requested DHW mode configuration.
    client = FixtureViClient(device_name)
    fixture_device = (await client.get_full_installation_status("99999"))[0]
    mode_feature = fixture_device.get_feature(FEATURE_MODE)
    assert mode_feature is not None
    assert mode_feature.constraints is not None
    configured_mode_feature = replace(
        mode_feature,
        value=api_mode,
        constraints=replace(mode_feature.constraints, options=api_modes),
    )
    device = replace(
        fixture_device,
        features=[
            configured_mode_feature if feature.name == FEATURE_MODE else feature
            for feature in fixture_device.features
        ],
    )
    coordinator = MagicMock()
    coordinator.data = {"device": device}
    coordinator.async_set_feature = AsyncMock(return_value=None)
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act and assert: Report only the standard HA operation and translate it back.
    assert entity.current_operation == ha_mode
    assert entity.operation_list == [ha_mode, STATE_OFF]
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_operation_mode(ha_mode)

    coordinator.async_set_feature.assert_awaited_once_with(
        "device", FEATURE_MODE, expected_api_mode
    )


@pytest.mark.asyncio
async def test_water_heater_detects_heat_pump_family_from_roles() -> None:
    """Map balanced to heat pump when only the device roles name the family."""
    # Arrange: Report a legacy heat pump whose model ID omits the family name.
    client = FixtureViClient("Vitocal250A")
    fixture_device = (await client.get_full_installation_status("99999"))[0]
    mode_feature = fixture_device.get_feature(FEATURE_MODE)
    assert mode_feature is not None
    assert mode_feature.constraints is not None
    configured_mode_feature = replace(
        mode_feature,
        value="balanced",
        constraints=replace(mode_feature.constraints, options=("balanced", "off")),
    )
    device = replace(
        fixture_device,
        model_id="CU401B_G",
        roles=("type:heatpump", "type:legacy"),
        features=[
            configured_mode_feature if feature.name == FEATURE_MODE else feature
            for feature in fixture_device.features
        ],
    )
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    entity = ViClimateWaterHeater(
        MagicMock(data={"device": device}), "device", target_feature
    )

    # Act and assert: The role identifies the heat pump family.
    assert entity.current_operation == STATE_HEAT_PUMP


@pytest.mark.asyncio
async def test_water_heater_without_family_maps_only_common_modes() -> None:
    """Map only device-independent modes when no family is identified."""
    # Arrange: Report a device without family role or family name in the model.
    client = FixtureViClient("Vitocal250A")
    fixture_device = (await client.get_full_installation_status("99999"))[0]
    device = replace(fixture_device, model_id="VScotHO1_200", roles=())
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act: Read the fixture mode and select the eco operation.
    current_operation = entity.current_operation
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_operation_mode(STATE_ECO)

    # Assert: The common mapping still applies without a family.
    assert current_operation == STATE_ECO
    coordinator.async_set_feature.assert_awaited_once_with(
        "device", FEATURE_MODE, "efficient"
    )


@pytest.mark.asyncio
async def test_water_heater_omits_unknown_api_operation_modes() -> None:
    """Do not expose unknown API modes as Home Assistant operations."""
    # Arrange: Create a Vitocal device reporting an unsupported mode.
    client = FixtureViClient("Vitocal250A")
    fixture_device = (await client.get_full_installation_status("99999"))[0]
    mode_feature = fixture_device.get_feature(FEATURE_MODE)
    assert mode_feature is not None
    assert mode_feature.constraints is not None
    unknown_mode_feature = replace(
        mode_feature,
        value="unknownMode",
        constraints=replace(mode_feature.constraints, options=("unknownMode",)),
    )
    device = replace(
        fixture_device,
        features=[
            unknown_mode_feature if feature.name == FEATURE_MODE else feature
            for feature in fixture_device.features
        ],
    )
    coordinator = MagicMock()
    coordinator.data = {"device": device}
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act and assert: Do not pass unknown vendor values to Home Assistant.
    assert entity.current_operation is None
    assert entity.operation_list == []


@pytest.mark.asyncio
async def test_water_heater_creation_and_services(hass: HomeAssistant, mock_client):
    """Test water heater entity creation and service calls."""
    # Arrange: Mock Config Entry.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "client_id": "123",
            "token": {
                "access_token": "mock",
                "refresh_token": "mock",
                "expires_at": 9999999999,
                "token_type": "Bearer",
            },
        },
    )
    entry.add_to_hass(hass)

    # Spy on set_feature to verify service calls.
    mock_client.set_feature = AsyncMock(wraps=mock_client.set_feature)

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
        # Act: Load Integration.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Get the Water Heater Entity.
        entity_id = "water_heater.e3_vitocal_16_dhw_water_heater"
        state = hass.states.get(entity_id)
        assert state is not None

        # Verify Initial Attributes from Fixture.
        # Temp: 55.0, Current: 46.3, Mode: efficient -> STATE_ECO.
        assert state.state == STATE_ECO
        assert float(state.attributes["current_temperature"]) == 46.3
        assert float(state.attributes["temperature"]) == 55.0
        assert state.attributes["min_temp"] == 10.0
        assert state.attributes["max_temp"] == 60.0
        # Verify constraints on entity
        component = hass.data.get("water_heater")
        assert component is not None
        entity = component.get_entity(entity_id)
        assert entity is not None
        # Use getattr because property might not exist in all HA versions
        assert (
            getattr(entity, "target_temperature_step", None) == 1.0
            or getattr(entity, "_attr_target_temperature_step", None) == 1.0
        )
        assert entity.suggested_display_precision == 0

        # Verify it is also in attributes (via extra_state_attributes)
        assert state.attributes["target_temp_step"] == 1.0
        assert state.attributes["supported_features"] == (
            WaterHeaterEntityFeature.TARGET_TEMPERATURE
            | WaterHeaterEntityFeature.OPERATION_MODE
        )

        # Act: Set Temperature to 45.0.
        await hass.services.async_call(
            "water_heater",
            WaterHeaterService.SET_TEMPERATURE,
            {"entity_id": entity_id, "temperature": 45.0},
            blocking=True,
        )

        # Verify Service Call (Set Temp).
        # We expect set_feature to be called with "heating.dhw.temperature.main" and 45.0.
        # Note: Since set_feature is called multiple times if we chain tests, we check specific call.
        assert mock_client.set_feature.call_count == 1
        args, _ = mock_client.set_feature.call_args
        assert args[1].name == FEATURE_TARGET_TEMP
        assert args[2] == 45.0

        # Verify Optimistic Update (Temp).
        state = hass.states.get(entity_id)
        assert state is not None
        assert float(state.attributes["temperature"]) == 45.0

        # Reset Mock.
        mock_client.set_feature.reset_mock()

        # Act: Set Mode to STATE_PERFORMANCE.
        # Based on mapping, STATE_PERFORMANCE maps to ["comfort", "efficientWithMinComfort"].
        # Fixture has "efficientWithMinComfort" available, so it should use that.
        await hass.services.async_call(
            "water_heater",
            WaterHeaterService.SET_OPERATION_MODE,
            {"entity_id": entity_id, "operation_mode": STATE_PERFORMANCE},
            blocking=True,
        )

        # Verify Service Call (Set Mode).
        assert mock_client.set_feature.call_count == 1
        args, _ = mock_client.set_feature.call_args
        assert args[1].name == FEATURE_MODE
        assert args[2] == "efficientWithMinComfort"

        # Verify Optimistic Update (Mode).
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == STATE_PERFORMANCE

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("missing_feature_name", "read_only_feature_name"),
    [
        pytest.param(FEATURE_MODE, None, id="missing-mode-control"),
        pytest.param(None, FEATURE_TARGET_TEMP, id="read-only-target-control"),
    ],
)
async def test_water_heater_requires_writable_target_and_mode(
    hass: HomeAssistant,
    mock_client,
    missing_feature_name: str | None,
    read_only_feature_name: str | None,
) -> None:
    """Do not create a water heater without both writable controls."""
    fixture_device = (await mock_client.get_full_installation_status("99999"))[0]
    device_without_controls = Device(
        id=fixture_device.id,
        gateway_serial=fixture_device.gateway_serial,
        installation_id=fixture_device.installation_id,
        model_id=fixture_device.model_id,
        device_type=fixture_device.device_type,
        status=fixture_device.status,
        features=[
            Feature(
                name=feature.name,
                value=feature.value,
                unit=feature.unit,
                is_enabled=feature.is_enabled,
                is_ready=feature.is_ready,
            )
            if feature.name == read_only_feature_name
            else feature
            for feature in fixture_device.features
            if feature.name != missing_feature_name
        ],
    )
    mock_client.refresh_gateway_devices = AsyncMock(
        return_value=GatewayDeviceRefreshResult([device_without_controls], {})
    )

    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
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

        assert hass.states.get("water_heater.e3_vitocal_16_dhw_water_heater") is None

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_water_heater_error_handling(hass: HomeAssistant, mock_client):
    """Test water heater error handling and rollback (Option B)."""
    # Arrange: Setup integration.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
    entry.add_to_hass(hass)

    # Simulate API Error.
    async def mock_set_feature_error(device, feature, value):
        raise HomeAssistantError("API Error")

    mock_client.set_feature = AsyncMock(side_effect=mock_set_feature_error)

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

        entity_id = "water_heater.e3_vitocal_16_dhw_water_heater"
        state = hass.states.get(entity_id)
        assert state is not None
        original_temp = float(state.attributes["temperature"])

        # Act: Try to set temperature (Should fail).
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                "water_heater",
                WaterHeaterService.SET_TEMPERATURE,
                {"entity_id": entity_id, "temperature": 40.0},
                blocking=True,
            )

        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "temperature_change_failed"
        assert error.value.translation_placeholders is None
        assert isinstance(error.value.__cause__, HomeAssistantError)

        # Assert: Rollback occurred.
        state = hass.states.get(entity_id)
        assert state is not None
        assert float(state.attributes["temperature"]) == original_temp

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_water_heater_api_rejection(hass: HomeAssistant, mock_client):
    """Test water heater handling of a command the API rejects."""
    # Arrange: Setup integration and reject every write command.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
    entry.add_to_hass(hass)
    mock_client.set_feature = AsyncMock(side_effect=ViCommandRejectedError("Locked"))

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

        entity_id = "water_heater.e3_vitocal_16_dhw_water_heater"
        state = hass.states.get(entity_id)
        assert state is not None
        original_temp = float(state.attributes["temperature"])

        # Act: Try to set temperature.
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(
                "water_heater",
                WaterHeaterService.SET_TEMPERATURE,
                {"entity_id": entity_id, "temperature": 40.0},
                blocking=True,
            )

        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "command_rejected"
        assert error.value.translation_placeholders is None

        # Assert: Rollback occurred.
        state = hass.states.get(entity_id)
        assert state is not None
        assert float(state.attributes["temperature"]) == original_temp

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_water_heater_translates_mode_and_temperature_failures() -> None:
    """Translate client failures from water-heater actions."""
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    coordinator.async_set_feature = AsyncMock(side_effect=ValueError("private detail"))
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as temperature_error,
    ):
        await entity.async_set_temperature(temperature=45)
    assert temperature_error.value.translation_key == "command_rejected"
    assert isinstance(temperature_error.value.__cause__, ValueError)

    coordinator.async_set_feature = AsyncMock(side_effect=HomeAssistantError("detail"))
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError) as mode_error,
    ):
        await entity.async_set_operation_mode(STATE_ECO)
    assert mode_error.value.translation_key == "mode_change_failed"
    assert isinstance(mode_error.value.__cause__, HomeAssistantError)

    coordinator.async_set_feature = AsyncMock(
        side_effect=ViCommandRejectedError("private detail")
    )
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as rejection_error,
    ):
        await entity.async_set_operation_mode(STATE_ECO)
    assert rejection_error.value.translation_key == "command_rejected"


async def _create_water_heater_with_values(
    mock_client: FixtureViClient,
    feature_values: dict[str, FeatureValue],
) -> ViClimateWaterHeater:
    """Create a water heater from an adjusted Vitocal250A fixture."""
    fixture_device = (await mock_client.get_full_installation_status("99999"))[0]
    device = replace(
        fixture_device,
        features=[
            replace(feature, value=feature_values[feature.name])
            if feature.name in feature_values
            else feature
            for feature in fixture_device.features
        ],
    )
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    return ViClimateWaterHeater(coordinator, "device", target_feature)


@pytest.mark.parametrize(
    "storage_temperature",
    [True, "hot", ["46"], {"celsius": 46}],
)
@pytest.mark.asyncio
async def test_water_heater_reports_unknown_temperature_for_malformed_values(
    mock_client: FixtureViClient, storage_temperature: FeatureValue
) -> None:
    """Test a malformed storage temperature affects only its own property."""
    # Arrange: Publish a non-numeric storage temperature next to valid controls.
    entity = await _create_water_heater_with_values(
        mock_client,
        {
            FEATURE_CURRENT_TEMP: storage_temperature,
            FEATURE_SUCCESSORS[FEATURE_CURRENT_TEMP]: storage_temperature,
        },
    )

    # Act: Read the malformed temperature alongside the unaffected controls.
    current_temperature = entity.native_current_temperature
    target_temperature = entity.native_target_temperature
    current_operation = entity.current_operation

    # Assert: Only the malformed property is unknown; the controls stay intact.
    assert current_temperature is None
    assert target_temperature == 55.0
    assert current_operation == STATE_ECO
    assert entity.operation_list == [STATE_ECO, STATE_OFF, STATE_PERFORMANCE]
    assert entity.available


@pytest.mark.parametrize(
    "mode_value",
    [5, ["efficient"], {"mode": "efficient"}],
)
@pytest.mark.asyncio
async def test_water_heater_reports_unknown_operation_for_malformed_mode_values(
    mock_client: FixtureViClient, mode_value: FeatureValue
) -> None:
    """Test a malformed mode value affects only operation reads, not writes."""
    # Arrange: Publish a non-string mode value next to a valid mode control.
    entity = await _create_water_heater_with_values(
        mock_client, {FEATURE_MODE: mode_value}
    )
    entity.coordinator.async_set_feature = AsyncMock(return_value=None)

    # Act: Still execute the temperature control with a malformed operation read.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(temperature=45.0)

    # Assert: The malformed read is unknown while the control wrote its value.
    assert entity.current_operation is None
    entity.coordinator.async_set_feature.assert_awaited_once()
    await_args = entity.coordinator.async_set_feature.await_args
    assert await_args is not None
    args = await_args.args
    assert args[1] == FEATURE_TARGET_TEMP
    assert args[2] == 45.0
    assert entity.native_current_temperature == 46.3
    assert entity.operation_list == [STATE_ECO, STATE_OFF, STATE_PERFORMANCE]


@pytest.mark.parametrize(
    "target_value",
    [True, "55", [55]],
)
@pytest.mark.asyncio
async def test_water_heater_reports_unknown_target_for_malformed_values(
    mock_client: FixtureViClient, target_value: FeatureValue
) -> None:
    """Test a malformed target temperature affects only its own property."""
    # Arrange: Publish a non-numeric target temperature next to valid controls.
    entity = await _create_water_heater_with_values(
        mock_client, {FEATURE_TARGET_TEMP: target_value}
    )
    entity.coordinator.async_set_feature = AsyncMock(return_value=None)

    # Act: Still execute the temperature control with a malformed target read.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(temperature=45.0)

    # Assert: The malformed read is unknown while the control wrote its value.
    assert entity.native_target_temperature is None
    entity.coordinator.async_set_feature.assert_awaited_once()
    assert entity.native_current_temperature == 46.3
    assert entity.current_operation == STATE_ECO


@pytest.mark.asyncio
async def test_water_heater_reads_successor_temperature_and_falls_back(
    mock_client: FixtureViClient,
) -> None:
    """Read the successor DHW temperature and fall back without it."""
    # Arrange: Report different values for the deprecated feature and successor.
    successor_name = FEATURE_SUCCESSORS[FEATURE_CURRENT_TEMP]
    entity = await _create_water_heater_with_values(
        mock_client, {FEATURE_CURRENT_TEMP: 40.0, successor_name: 50.0}
    )

    # Act: Read the current temperature while both features are reported.
    successor_temperature = entity.native_current_temperature

    # Assert: The successor wins.
    assert successor_temperature == 50.0

    # Act: Publish a refreshed device that does not report the successor yet.
    device = entity.coordinator.data["device"]
    entity.coordinator.data = {
        "device": replace(
            device,
            features=[
                feature for feature in device.features if feature.name != successor_name
            ],
        )
    }

    # Assert: The deprecated feature is read as the fallback.
    assert entity.native_current_temperature == 40.0


@pytest.mark.asyncio
async def test_water_heater_updates_constraints_dynamically(
    mock_client: FixtureViClient,
) -> None:
    """Read live min/max/step limits after coordinator refreshes."""
    # Arrange: Build a water heater with the fixture's initial 10..60 step 1 limits.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)
    assert (entity.min_temp, entity.max_temp, entity.target_temperature_step) == (
        10.0,
        60.0,
        1.0,
    )

    # Act: Refresh the device with updated limits and 0.5 step.
    updated_target = replace(
        target_feature,
        constraints=FeatureConstraints(min=15.0, max=65.0, step=0.5),
    )
    coordinator.data = {
        "device": replace(
            device,
            features=[
                updated_target if feature.name == FEATURE_TARGET_TEMP else feature
                for feature in device.features
            ],
        )
    }

    # Assert: Properties and display precision update immediately.
    assert (entity.min_temp, entity.max_temp, entity.target_temperature_step) == (
        15.0,
        65.0,
        0.5,
    )
    assert entity.suggested_display_precision == 1

    # Assert: Missing constraints fall back to base defaults without error.
    coordinator.data = {}
    assert entity.target_temperature_step is None
    assert entity.min_temp < entity.max_temp


@pytest.mark.asyncio
async def test_water_heater_snaps_fahrenheit_temperature_to_step(
    hass: HomeAssistant, mock_client: FixtureViClient
) -> None:
    """Snap Fahrenheit-converted setpoints onto the device's Celsius step grid."""
    # Arrange: Configure Home Assistant for Fahrenheit and spy on client writes.
    hass.config.units = US_CUSTOMARY_SYSTEM
    mock_client.set_feature = AsyncMock(wraps=mock_client.set_feature)
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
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

        # Act: Set 130 °F (54.444... °C) against a 1 °C step constraint.
        await hass.services.async_call(
            "water_heater",
            WaterHeaterService.SET_TEMPERATURE,
            {
                "entity_id": "water_heater.e3_vitocal_16_dhw_water_heater",
                "temperature": 130,
            },
            blocking=True,
        )

        # Assert: The write snapped to 54.0 °C and passed client validation.
        mock_client.set_feature.assert_awaited_once()
        await_args = mock_client.set_feature.await_args
        assert await_args is not None
        args = await_args.args
        assert args[1].name == FEATURE_TARGET_TEMP
        assert args[2] == 54.0

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_water_heater_set_temperature_handles_operation_mode(
    mock_client: FixtureViClient,
) -> None:
    """Apply or validate optional operation_mode passed to set_temperature."""
    # Arrange: Device starts in STATE_ECO with eco, off, performance available.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    target_feature = device.get_feature(FEATURE_TARGET_TEMP)
    assert target_feature is not None
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateWaterHeater(coordinator, "device", target_feature)

    # Act: Change both mode (to performance) and temperature.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(
            temperature=50.0,
            **{WaterHeaterServiceArgument.OPERATION_MODE: STATE_PERFORMANCE},
        )

    # Assert: Mode switches first, then temperature is written.
    assert [
        (call.args[1], call.args[2])
        for call in coordinator.async_set_feature.await_args_list
    ] == [
        (FEATURE_MODE, "efficientWithMinComfort"),
        (FEATURE_TARGET_TEMP, 50.0),
    ]

    # Act: Passing OFF writes temperature first, then turns off.
    coordinator.async_set_feature.reset_mock()
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(
            temperature=45.0,
            **{WaterHeaterServiceArgument.OPERATION_MODE: STATE_OFF},
        )
    assert [
        (call.args[1], call.args[2])
        for call in coordinator.async_set_feature.await_args_list
    ] == [
        (FEATURE_TARGET_TEMP, 45.0),
        (FEATURE_MODE, "off"),
    ]

    # Act: Passing the already-active mode writes only temperature.
    coordinator.async_set_feature.reset_mock()
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(
            temperature=48.0,
            **{WaterHeaterServiceArgument.OPERATION_MODE: STATE_ECO},
        )
    assert [
        (call.args[1], call.args[2])
        for call in coordinator.async_set_feature.await_args_list
    ] == [(FEATURE_TARGET_TEMP, 48.0)]

    # Act and assert: Unsupported mode fails upfront with zero writes.
    coordinator.async_set_feature.reset_mock()
    with (
        pytest.raises(ServiceValidationError) as invalid_error,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(
            temperature=48.0,
            **{WaterHeaterServiceArgument.OPERATION_MODE: "invalid_mode"},
        )
    assert invalid_error.value.translation_key == "unsupported_mode"
    coordinator.async_set_feature.assert_not_awaited()

    # Act and assert: Missing mode feature fails upfront with zero writes.
    coordinator.data = {
        "device": replace(
            device,
            features=[
                feature for feature in device.features if feature.name != FEATURE_MODE
            ],
        )
    }
    with (
        pytest.raises(HomeAssistantError) as unavailable_error,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(
            temperature=48.0,
            **{WaterHeaterServiceArgument.OPERATION_MODE: STATE_PERFORMANCE},
        )
    assert unavailable_error.value.translation_key == "feature_unavailable"
    coordinator.async_set_feature.assert_not_awaited()
