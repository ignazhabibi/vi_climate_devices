"""Tests for the Viessmann Heat number platform."""

import dataclasses
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.number import NumberEntityDescription
from homeassistant.components.number.const import (
    NumberEntityCapabilityAttribute,
    NumberService,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry
from vi_api_client import (
    FeatureConstraints,
    FeatureValue,
    FixtureViClient,
    ViCommandRejectedError,
)

from custom_components.vi_climate_devices.const import DOMAIN
from custom_components.vi_climate_devices.number import (
    ViClimateNumber,
    _discover_numbers,
)


@pytest.mark.asyncio
async def test_read_only_known_number_is_exposed_as_sensor(
    hass: HomeAssistant,
) -> None:
    """Test known read-only controls remain sensors without Number services."""
    # Arrange: Load the fixture where the known switch-off value is read-only.
    client = FixtureViClient("Vitocal333G-with-Vitovent300F")
    client.set_feature = AsyncMock(wraps=client.set_feature)
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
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
        # Act: Initialize the integration.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Assert: The read-only feature has no Number entity or service target.
        number_entity_id = (
            "number.vitocal333g_with_vitovent300f_dhw_hysteresis_switch_off"
        )
        assert hass.states.get(number_entity_id) is None

        # Act: Try to set the missing Number entity.
        await hass.services.async_call(
            "number",
            NumberService.SET_VALUE,
            {"entity_id": number_entity_id, "value": 6.0},
            blocking=True,
        )

        # Assert: No write request reaches the client.
        client.set_feature.assert_not_awaited()

        # Assert: The value remains exposed through sensor discovery.
        sensor = hass.states.get(
            "sensor.vitocal333g_with_vitovent300f_dhw_hysteresis_switch_off"
        )
        assert sensor is not None
        assert sensor.state == "5"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_number_creation_and_services(hass: HomeAssistant, mock_client):
    """Test number entity creation, values, and service calls."""
    # Arrange: Mock Config Entry.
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

        # Test 1: Heating Curve Slope (Regex/Template Entity).

        # Verify initial state and attributes from fixture.
        # Fixture: Value=0.6, Min=0.2, Max=3.5, Step=0.1.
        slope = hass.states.get("number.e3_vitocal_16_heating_curve_slope")
        assert slope is not None
        assert slope.state == "0.6"
        assert slope.attributes[NumberEntityCapabilityAttribute.MIN] == 0.2
        assert slope.attributes[NumberEntityCapabilityAttribute.MAX] == 3.5
        assert slope.attributes[NumberEntityCapabilityAttribute.STEP] == 0.1

        # Verify precision on entity
        component = hass.data.get("number")
        assert component is not None
        entity_id = "number.e3_vitocal_16_heating_curve_slope"
        entity = component.get_entity(entity_id)
        assert entity is not None
        assert entity.suggested_display_precision == 1

        # Assert: The noisy DHW hysteresis control stays disabled by default.
        registry = er.async_get(hass)
        hysteresis_entry = registry.async_get("number.e3_vitocal_16_dhw_hysteresis")
        assert hysteresis_entry is not None
        assert hysteresis_entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION

        # Act: Set slope to 1.6.
        await hass.services.async_call(
            "number",
            NumberService.SET_VALUE,
            {
                "entity_id": "number.e3_vitocal_16_heating_curve_slope",
                "value": 1.6,
            },
            blocking=True,
        )

        # Verify Service Call.
        assert mock_client.set_feature.call_count == 1
        args, _ = mock_client.set_feature.call_args
        assert args[1].name == "heating.circuits.0.heating.curve.slope"
        assert args[2] == 1.6

        # Verify Optimistic Update (Option A).
        # State should update immediately to 1.6.
        slope = hass.states.get("number.e3_vitocal_16_heating_curve_slope")
        assert slope is not None
        assert slope.state == "1.6"

        # Test 2: DHW Target Temperature (Standard Entity).

        # Verify initial state (Fixture has 55.0).
        dhw_temp = hass.states.get("number.e3_vitocal_16_dhw_target_temperature")
        assert dhw_temp is not None
        assert float(dhw_temp.state) == 55.0
        assert dhw_temp.attributes[NumberEntityCapabilityAttribute.MIN] == 10.0
        assert dhw_temp.attributes[NumberEntityCapabilityAttribute.MAX] == 60.0

        # Reset Mock.
        mock_client.set_feature.reset_mock()

        # Act: Set DHW Temp to 45.0.
        await hass.services.async_call(
            "number",
            NumberService.SET_VALUE,
            {"entity_id": "number.e3_vitocal_16_dhw_target_temperature", "value": 45.0},
            blocking=True,
        )

        # Verify Service Call.
        assert mock_client.set_feature.call_count == 1
        args, _ = mock_client.set_feature.call_args
        assert args[1].name == "heating.dhw.temperature.main"
        assert args[2] == 45.0

        # Verify Optimistic Update.
        dhw_temp = hass.states.get("number.e3_vitocal_16_dhw_target_temperature")
        assert dhw_temp is not None
        assert float(dhw_temp.state) == 45.0

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_curve_shift_uses_temperature_delta_conversion(
    hass: HomeAssistant, mock_client
) -> None:
    """Test the heating curve shift converts as a temperature difference."""
    # Arrange: Use Fahrenheit as the Home Assistant display unit.
    hass.config.units = US_CUSTOMARY_SYSTEM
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
        # Act: Load the integration with the fixture's six-degree Celsius shift.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Assert: Temperature-delta values remain in their native Celsius unit.
        shift = hass.states.get("number.e3_vitocal_16_heating_curve_shift")
        assert shift is not None
        assert shift.attributes["unit_of_measurement"] == "°C"
        assert float(shift.state) == 6.0

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_number_error_handling(hass: HomeAssistant, mock_client):
    """Test number entity error handling and rollback (Option B)."""
    # Arrange: Setup integration with mock client.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "client_id": "123",
            "token": {"access_token": "mock", "expires_at": 9999999999},
        },
    )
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
        # Act: Initialize integration.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        # Check Initial State.
        entity_id = "number.e3_vitocal_16_heating_curve_slope"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "0.6"

        # Act: Try to set value to 2.0 (Should fail).
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                "number",
                NumberService.SET_VALUE,
                {"entity_id": entity_id, "value": 2.0},
                blocking=True,
            )

        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "number_change_failed"
        assert error.value.translation_placeholders is None
        assert isinstance(error.value.__cause__, HomeAssistantError)

        # Assert: Rollback occurred.
        # State should still be 0.6, not 2.0.
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == "0.6"

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_number_api_rejection(hass: HomeAssistant, mock_client):
    """Test number handling of a command the API rejects."""
    # Arrange: Setup integration.
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "client_id": "123",
            "token": {"access_token": "mock", "expires_at": 9999999999},
        },
    )
    entry.add_to_hass(hass)

    mock_client.set_feature = AsyncMock(
        side_effect=ViCommandRejectedError("Parameter out of range")
    )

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
        # Act: Initialize.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_id = "number.e3_vitocal_16_heating_curve_slope"
        state = hass.states.get(entity_id)
        assert state is not None
        original_state = state.state  # "0.6"

        # Act: Try to set value.
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(
                "number",
                NumberService.SET_VALUE,
                {"entity_id": entity_id, "value": 2.0},
                blocking=True,
            )

        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "command_rejected"
        assert error.value.translation_placeholders is None

        # Assert: Rollback occurred.
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == original_state

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_number_translates_client_validation_error(mock_client) -> None:
    """Translate client value validation without exposing its detail."""
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.circuits.0.heating.curve.slope"
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(side_effect=ValueError("private detail"))
    entity = ViClimateNumber(
        coordinator,
        "device",
        feature_name,
        NumberEntityDescription(key=feature_name, name="Slope"),
    )

    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as error,
    ):
        await entity.async_set_native_value(1.0)

    assert error.value.translation_key == "command_rejected"
    assert isinstance(error.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_number_floating_point_precision(hass: HomeAssistant, mock_client):
    """Test number entity rounds floating-point values before API calls."""
    # Arrange: Setup integration with mock client that records exact values sent.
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

    # Track the actual values sent to the API.
    api_calls = []

    async def mock_set_feature(device, feature, value):
        api_calls.append({"feature": feature.name, "value": value})
        return device

    mock_client.set_feature = AsyncMock(side_effect=mock_set_feature)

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

        # Test Case 1: Heating Curve Slope with step=0.1 (precision=1).
        # Send value with floating-point noise: 0.7000000000000001.
        # Expected API call: 0.7 (rounded to 1 decimal place).
        await hass.services.async_call(
            "number",
            NumberService.SET_VALUE,
            {
                "entity_id": "number.e3_vitocal_16_heating_curve_slope",
                "value": 0.7000000000000001,
            },
            blocking=True,
        )

        # Assert: API received clean value 0.7.
        assert len(api_calls) == 1
        assert api_calls[0]["feature"] == "heating.circuits.0.heating.curve.slope"
        assert api_calls[0]["value"] == 0.7

        # Test Case 2: DHW Temperature with step=1.0 (precision=0).
        # Send value with floating-point noise: 45.00000000001.
        # Expected API call: 45.0 (rounded to 0 decimal places).
        api_calls.clear()

        await hass.services.async_call(
            "number",
            NumberService.SET_VALUE,
            {
                "entity_id": "number.e3_vitocal_16_dhw_target_temperature",
                "value": 45.00000000001,
            },
            blocking=True,
        )

        # Assert: API received clean value 45.0.
        assert len(api_calls) == 1
        assert api_calls[0]["feature"] == "heating.dhw.temperature.main"
        assert api_calls[0]["value"] == 45.0

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("value", "expected_native_value"),
    [
        (12, 12),
        (12.5, 12.5),
        (True, None),
        ("12", None),
        (["entries"], None),
        ({"value": 12}, None),
    ],
)
@pytest.mark.asyncio
async def test_number_reports_unknown_state_for_invalid_value_shapes(
    mock_client, value: FeatureValue, expected_native_value: float | None
) -> None:
    """Expose unknown states for non-numeric values without losing availability.

    The boolean, string, list, and dict cases pin that no state is fabricated
    from a value that is not a real number.
    """
    # Arrange: Build a number entity whose feature carries the given value.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.circuits.0.heating.curve.slope"
    feature = dataclasses.replace(
        device.get_feature(feature_name), value=value, is_enabled=True
    )
    coordinator = MagicMock(
        data={"device": dataclasses.replace(device, features=[feature])}
    )
    entity = ViClimateNumber(
        coordinator,
        "device",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )

    # Act and assert: Only real numbers become states; availability is preserved.
    assert entity.native_value == expected_native_value
    assert entity.available


@pytest.mark.asyncio
async def test_number_write_without_feature_raises_translated_error() -> None:
    """Reject a write when the feature is absent from coordinator data."""
    # Arrange: Build a number entity, then simulate a refresh losing its feature.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    feature_name = "heating.circuits.0.heating.curve.slope"
    coordinator = MagicMock(data={"device": device})
    entity = ViClimateNumber(
        coordinator,
        "device",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )
    coordinator.data = {}

    # Act and assert: The write raises a translated error, not a raw failure.
    with pytest.raises(HomeAssistantError) as error:
        await entity.async_set_native_value(1.0)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "feature_unavailable"
    assert error.value.translation_placeholders is None


@pytest.mark.parametrize(
    ("feature_name", "written_value", "refreshed_value", "expected_state"),
    [
        ("heating.circuits.0.heating.curve.shift", 6.0, 6, "6"),
        ("heating.dhw.temperature.hysteresis.switchOnValue", 5.0, 5, "5.0"),
    ],
    ids=["whole-number-step", "fractional-step"],
)
@pytest.mark.asyncio
async def test_number_state_is_stable_between_write_and_refresh(
    mock_client,
    feature_name: str,
    written_value: float,
    refreshed_value: int,
    expected_state: str,
) -> None:
    """Report one state for a value whether it was written or refreshed.

    Home Assistant writes floats such as 6.0, while the API returns whole
    numbers as int. Whole-number steps keep integer states, fractional steps
    keep float states, so a confirmed write and the following refresh never
    record a spurious state change.
    """
    # Arrange: Build entities whose feature carries the written and refreshed shape.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    states: list[str] = []
    for value in (written_value, refreshed_value):
        feature = dataclasses.replace(device.get_feature(feature_name), value=value)
        coordinator = MagicMock(
            data={"device": dataclasses.replace(device, features=[feature])}
        )
        entity = ViClimateNumber(
            coordinator,
            "device",
            feature_name,
            NumberEntityDescription(key=feature_name),
        )

        # Act: Read the state Home Assistant would store.
        states.append(str(entity.state))

    # Assert: Both shapes produce the step-appropriate state.
    assert states == [expected_state, expected_state]


@pytest.mark.asyncio
async def test_dhw_hygiene_temperature_is_a_defined_number(hass: HomeAssistant):
    """Expose the DHW hygiene temperature as a named, enabled config number."""
    # Arrange: Use the Vitocal 250-A fixture that has the hygiene program set up.
    client = FixtureViClient("Vitocal250A-TwoCircuits")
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

    # Act: Set up the integration.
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

    # Assert: The tested device keeps it enabled with the reported limits.
    entity_id = "number.e3_vitocal_17_dhw_hygiene_temperature"
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.disabled_by is None
    assert registry_entry.entity_category == "config"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "60"
    assert state.attributes["friendly_name"] == "E3_Vitocal_17 DHW Hygiene Temperature"
    assert state.attributes[NumberEntityCapabilityAttribute.MIN] == 10
    assert state.attributes[NumberEntityCapabilityAttribute.MAX] == 85
    assert state.attributes[NumberEntityCapabilityAttribute.STEP] == 1

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("model_id", "is_enabled"),
    [
        pytest.param("E3_ViAir_300F_13", False, id="tested-device"),
        pytest.param("Unknown_Model", True, id="untested-device"),
    ],
)
@pytest.mark.asyncio
async def test_unknown_writable_number_becomes_a_fallback(
    model_id: str, is_enabled: bool
) -> None:
    """Expose an unmapped bounded control as a named configuration number."""
    # Arrange: Report the Vitoair runtime control under an unmapped name.
    device = (
        await FixtureViClient("VitoairFs300E").get_full_installation_status("99999")
    )[0]
    unmapped_name = "ventilation.quickmodes.custom.defaultRuntime"
    features = [
        dataclasses.replace(feature, name=unmapped_name)
        if feature.name == "ventilation.quickmodes.temporaryShutdown.defaultRuntime"
        else feature
        for feature in device.features
    ]
    device = dataclasses.replace(device, features=features, model_id=model_id)

    # Act: Discover the device's numbers.
    numbers = {
        entity.entity_description.key: entity
        for entity in _discover_numbers(MagicMock(data={"device": device}))
    }

    # Assert: The fallback is a configuration number, hidden on tested devices.
    fallback = numbers[unmapped_name]
    assert fallback.entity_description.translation_key is None
    assert fallback.entity_description.entity_category == "config"
    assert fallback.entity_registry_enabled_default is is_enabled
    assert (fallback.native_min_value, fallback.native_max_value) == (1, 1440)


@pytest.mark.asyncio
async def test_number_updates_constraints_dynamically_and_snaps_to_live_step(
    mock_client: FixtureViClient,
) -> None:
    """Reflect updated API constraints and snap writes to the live step."""
    # Arrange: Start with DHW target temp (min=10, max=60, step=1).
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.dhw.temperature.main"
    coordinator = MagicMock(data={"device": device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateNumber(
        coordinator,
        "device",
        feature_name,
        NumberEntityDescription(
            key=feature_name,
            native_min_value=5.0,
            native_max_value=70.0,
            native_step=2.0,
        ),
    )

    assert (entity.native_min_value, entity.native_max_value, entity.native_step) == (
        10.0,
        60.0,
        1.0,
    )
    assert entity.suggested_display_precision == 0

    # Act: Refresh the device with expanded range and 0.5 step.
    updated_constraints = FeatureConstraints(min=15.0, max=65.0, step=0.5)
    coordinator.data = {
        "device": dataclasses.replace(
            device,
            features=[
                dataclasses.replace(feature, constraints=updated_constraints)
                if feature.name == feature_name
                else feature
                for feature in device.features
            ],
        )
    }

    # Assert: Live properties and precision track the new constraints.
    assert (entity.native_min_value, entity.native_max_value, entity.native_step) == (
        15.0,
        65.0,
        0.5,
    )
    assert entity.suggested_display_precision == 1

    # Act: Write 54.5 (valid on new 0.5 grid) and 54.7 (snaps to 54.5).
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_native_value(54.5)
        await entity.async_set_native_value(54.7)

    assert [call.args[2] for call in coordinator.async_set_feature.await_args_list] == [
        54.5,
        54.5,
    ]

    # Assert: Missing feature falls back to entity description, then HA defaults.
    coordinator.data = {}
    assert (entity.native_min_value, entity.native_max_value, entity.native_step) == (
        5.0,
        70.0,
        2.0,
    )
    default_entity = ViClimateNumber(
        MagicMock(data={"device": device}),
        "device",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )
    default_entity.coordinator.data = {}
    assert default_entity.native_min_value == 0.0
    assert default_entity.native_max_value == 100.0
    assert default_entity.native_step is None


@pytest.mark.asyncio
async def test_number_without_step_constraint_writes_without_error(
    mock_client: FixtureViClient,
) -> None:
    """Allow reads and writes on a bounded number that reports no step."""
    # Arrange: Remove the step constraint from a writable bounded feature.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    feature_name = "heating.dhw.temperature.main"
    base_feature = device.get_feature(feature_name)
    assert base_feature is not None
    no_step_feature = dataclasses.replace(
        base_feature,
        constraints=FeatureConstraints(min=10.0, max=60.0, step=None),
    )
    coordinator = MagicMock(
        data={"device": dataclasses.replace(device, features=[no_step_feature])}
    )
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimateNumber(
        coordinator,
        "device",
        feature_name,
        NumberEntityDescription(key=feature_name),
    )

    # Act: Inspect precision and write a fractional value.
    assert entity.native_step is None
    assert entity.suggested_display_precision is None
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_native_value(45.3)

    # Assert: Value is written cleanly and optimistic state is cleared.
    coordinator.async_set_feature.assert_awaited_once_with("device", feature_name, 45.3)
    assert entity._optimistic_value is None
