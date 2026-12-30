"""Tests for ViClimate climate entities."""

import asyncio
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate.const import (
    PRESET_COMFORT,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import SERVICE_TURN_OFF, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    OAuth2TokenRequestReauthError,
    ServiceValidationError,
)
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry
from vi_api_client import (
    Device,
    Feature,
    FeatureValue,
    FixtureViClient,
    ViCommandRejectedError,
)

from custom_components.vi_climate_devices.climate import ViClimate
from custom_components.vi_climate_devices.const import DOMAIN

ACTIVE_PROGRAM_FEATURE = "heating.circuits.0.operating.programs.active"
BURNER_ACTIVE_FEATURE = "heating.burners.0.active"
CIRCUIT_MODE_FEATURE = "heating.circuits.0.operating.modes.active"
CIRCUIT_PUMP_FEATURE = "heating.circuits.0.circulation.pump.status"
COMPRESSOR_ACTIVE_FEATURE = "heating.compressors.0.active"
COOLING_DEMAND_FEATURE = (
    "heating.circuits.0.operating.programs.normalCoolingEnergySaving.demand"
)
CURVE_SHIFT_FEATURE = "heating.circuits.0.heating.curve.shift"
CURVE_SLOPE_FEATURE = "heating.circuits.0.heating.curve.slope"
DEFROSTING_FEATURE = "heating.outdoor.defrosting.active"
HEATING_DEMAND_FEATURE = "heating.circuits.0.operating.programs.normalHeating.demand"
HEATING_ROD_ACTIVE_FEATURE = "heating.heatingRod.active"
ROOM_TEMPERATURE_FEATURE = "heating.circuits.0.sensors.temperature.room"
VALVE_POSITION_FEATURE = "heating.valves.fourThreeWay.position"


async def _create_hvac_action_entity(
    mock_client: FixtureViClient,
    feature_values: dict[str, FeatureValue],
    removed_feature_names: frozenset[str],
) -> ViClimate:
    """Create a climate entity from an adjusted Vitocal250A fixture."""
    fixture_devices = await mock_client.get_full_installation_status("99999")
    fixture_device = fixture_devices[0]
    fixture_feature_names = {feature.name for feature in fixture_device.features}

    updated_features = [
        replace(feature, value=feature_values.get(feature.name, feature.value))
        for feature in fixture_device.features
        if feature.name not in removed_feature_names
    ]
    updated_features.extend(
        Feature(
            name=feature_name,
            value=feature_value,
            unit=None,
            is_enabled=True,
            is_ready=True,
        )
        for feature_name, feature_value in feature_values.items()
        if feature_name not in fixture_feature_names
    )

    device = Device(
        id=fixture_device.id,
        gateway_serial=fixture_device.gateway_serial,
        installation_id=fixture_device.installation_id,
        model_id=fixture_device.model_id,
        device_type=fixture_device.device_type,
        status=fixture_device.status,
        features=updated_features,
    )
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock()
    coordinator.data = {map_key: device}
    return ViClimate(coordinator, map_key, "0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("feature_values", "removed_feature_names", "expected_action"),
    [
        pytest.param(
            {CIRCUIT_MODE_FEATURE: "standby"},
            frozenset(),
            HVACAction.OFF,
            id="standby-is-off",
        ),
        pytest.param(
            {CIRCUIT_MODE_FEATURE: "standby", DEFROSTING_FEATURE: True},
            frozenset(),
            HVACAction.DEFROSTING,
            id="defrosting-takes-priority",
        ),
        pytest.param(
            {
                COMPRESSOR_ACTIVE_FEATURE: True,
                DEFROSTING_FEATURE: False,
                VALVE_POSITION_FEATURE: "climatCircuitTwoDefrost",
            },
            frozenset(),
            HVACAction.HEATING,
            id="defrost-valve-position-is-not-defrosting",
        ),
        pytest.param(
            {VALVE_POSITION_FEATURE: "domesticHotWater"},
            frozenset(),
            HVACAction.IDLE,
            id="domestic-hot-water-valve-idles-circuit",
        ),
        pytest.param(
            {CIRCUIT_PUMP_FEATURE: "off"},
            frozenset(),
            HVACAction.IDLE,
            id="stopped-circuit-pump-is-idle",
        ),
        pytest.param(
            {
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
                HEATING_DEMAND_FEATURE: "heating",
            },
            frozenset(),
            HVACAction.HEATING,
            id="active-compressor-with-heating-demand",
        ),
        pytest.param(
            {
                ACTIVE_PROGRAM_FEATURE: "normalCoolingEnergySaving",
                CIRCUIT_MODE_FEATURE: "cooling",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
                COOLING_DEMAND_FEATURE: "cooling",
            },
            frozenset(),
            HVACAction.COOLING,
            id="active-compressor-with-cooling-demand",
        ),
        pytest.param(
            {
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: False,
            },
            frozenset(),
            None,
            id="inactive-compressor-is-unknown",
        ),
        pytest.param(
            {
                CIRCUIT_MODE_FEATURE: "dhwAndHeatingCooling",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
            },
            frozenset({HEATING_DEMAND_FEATURE}),
            None,
            id="combined-mode-without-demand-is-unknown",
        ),
        pytest.param(
            {
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: False,
                HEATING_ROD_ACTIVE_FEATURE: True,
            },
            frozenset(),
            None,
            id="heating-rod-does-not-drive-action",
        ),
        pytest.param(
            {
                BURNER_ACTIVE_FEATURE: True,
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: False,
                HEATING_DEMAND_FEATURE: "heating",
            },
            frozenset(),
            HVACAction.HEATING,
            id="active-burner-drives-action",
        ),
        pytest.param(
            {
                CIRCUIT_MODE_FEATURE: "heating",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
            },
            frozenset({HEATING_DEMAND_FEATURE}),
            HVACAction.HEATING,
            id="heating-mode-is-demand-fallback",
        ),
        pytest.param(
            {
                ACTIVE_PROGRAM_FEATURE: "normalCoolingEnergySaving",
                CIRCUIT_MODE_FEATURE: "cooling",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
            },
            frozenset({COOLING_DEMAND_FEATURE}),
            HVACAction.COOLING,
            id="cooling-mode-is-demand-fallback",
        ),
        pytest.param(
            {
                "heating.circuits.1.circulation.pump.status": "on",
                "heating.circuits.1.operating.programs.active": "normalCooling",
                "heating.circuits.1.operating.programs.normalCooling.demand": "cooling",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
                HEATING_DEMAND_FEATURE: "heating",
            },
            frozenset(),
            None,
            id="opposite-running-circuit-demand-is-unknown",
        ),
        pytest.param(
            {
                "heating.circuits.1.circulation.pump.status": "on",
                "heating.circuits.1.operating.programs.active": ["normalCooling"],
                "heating.circuits.1.operating.programs.normalCooling.demand": "cooling",
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
                HEATING_DEMAND_FEATURE: "heating",
            },
            frozenset(),
            HVACAction.HEATING,
            id="malformed-conflicting-program-is-skipped",
        ),
        pytest.param(
            {
                "heating.circuits.1.circulation.pump.status": "on",
                "heating.circuits.1.operating.programs.active": "normalCooling",
                "heating.circuits.1.operating.programs.normalCooling.demand": [
                    "cooling"
                ],
                CIRCUIT_PUMP_FEATURE: "on",
                COMPRESSOR_ACTIVE_FEATURE: True,
                HEATING_DEMAND_FEATURE: "heating",
            },
            frozenset(),
            HVACAction.HEATING,
            id="malformed-conflicting-demand-is-skipped",
        ),
    ],
)
async def test_hvac_action(
    mock_client: FixtureViClient,
    feature_values: dict[str, FeatureValue],
    removed_feature_names: frozenset[str],
    expected_action: HVACAction | None,
) -> None:
    """Test current HVAC action from authoritative Viessmann signals."""
    # Arrange: Build a climate entity from the adjusted Vitocal250A signals.
    entity = await _create_hvac_action_entity(
        mock_client, feature_values, removed_feature_names
    )

    # Act: Resolve the circuit's current HVAC action.
    action = entity.hvac_action

    # Assert: Report only the action supported by the supplied signals.
    assert action == expected_action


@pytest.mark.asyncio
async def test_climate_creation_and_services(  # noqa: PLR0915
    hass: HomeAssistant, mock_client
) -> None:
    """Test climate entity creation, attributes, and service calls."""
    # Arrange: Mock Config Entry and setup integration.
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

        # Retrieve the climate entity.
        entity_id = "climate.e3_vitocal_16_heating_circuit"
        state = hass.states.get(entity_id)
        assert state is not None

        # Assert: Verify initial attributes mapped from Vitocal250A fixture.
        # Mode: 'heating' maps to HVACMode.HEAT.
        # Target Temp: 20.0 (from normalHeating program temperature).
        # Min Temp: 3.0, Max Temp: 37.0, Step: 1.0 (from normalHeating program control).
        assert state.state == HVACMode.HEAT
        assert (
            state.attributes["supported_features"]
            & ClimateEntityFeature.TARGET_TEMPERATURE
        )
        assert float(state.attributes["temperature"]) == 20.0
        assert state.attributes["min_temp"] == 3.0
        assert state.attributes["max_temp"] == 37.0
        assert state.attributes["target_temp_step"] == 1.0
        # Programs are reported as an attribute, not as presets.
        assert "preset_mode" not in state.attributes
        assert "preset_modes" not in state.attributes
        assert sorted(state.attributes["hvac_modes"]) == sorted(
            [HVACMode.HEAT, HVACMode.OFF]
        )
        assert state.attributes["active_program"] == "normalHeating"
        assert state.attributes["heating_curve_slope"] == 0.6
        assert state.attributes["heating_curve_shift"] == 6.0

        # Act: Set temperature to 22.0 and turn the circuit off in one service call.
        await hass.services.async_call(
            "climate",
            SERVICE_SET_TEMPERATURE,
            {
                "entity_id": entity_id,
                "temperature": 22.0,
                "hvac_mode": HVACMode.OFF,
            },
            blocking=True,
        )

        # Assert: The temperature and requested HVAC mode were both written.
        assert mock_client.set_feature.call_count == 2
        args, _ = mock_client.set_feature.call_args_list[0]
        assert (
            args[1].name
            == "heating.circuits.0.operating.programs.normalHeating.temperature"
        )
        assert args[2] == 22.0
        args, _ = mock_client.set_feature.call_args_list[1]
        assert args[1].name == "heating.circuits.0.operating.modes.active"
        assert args[2] == "standby"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == HVACMode.OFF

        # Reset Mock.
        mock_client.set_feature.reset_mock()

        # Act: Set HVAC mode to HVACMode.HEAT.
        await hass.services.async_call(
            "climate",
            SERVICE_SET_HVAC_MODE,
            {"entity_id": entity_id, "hvac_mode": HVACMode.HEAT},
            blocking=True,
        )

        # Assert: We expect set_feature to write 'heating' to the operating modes active feature.
        assert mock_client.set_feature.call_count == 1
        args, _ = mock_client.set_feature.call_args
        assert args[1].name == "heating.circuits.0.operating.modes.active"
        assert args[2] == "heating"

        # Act: Use the supported Climate turn actions across real transitions.
        mock_client.set_feature.reset_mock()
        await hass.services.async_call(
            "climate", SERVICE_TURN_OFF, {"entity_id": entity_id}, blocking=True
        )
        await hass.services.async_call(
            "climate", SERVICE_TURN_ON, {"entity_id": entity_id}, blocking=True
        )

        # Assert: The actions change the operating mode instead of being rejected.
        assert mock_client.set_feature.call_count == 2
        args, _ = mock_client.set_feature.call_args_list[0]
        assert args[1].name == "heating.circuits.0.operating.modes.active"
        assert args[2] == "standby"
        args, _ = mock_client.set_feature.call_args_list[1]
        assert args[1].name == "heating.circuits.0.operating.modes.active"
        assert args[2] == "heating"

        # Act & Assert: Attempting to set preset mode raises HomeAssistantError since it is not supported.
        with pytest.raises(
            HomeAssistantError,
            match=r"does not support action climate\.set_preset_mode",
        ):
            await hass.services.async_call(
                "climate",
                SERVICE_SET_PRESET_MODE,
                {"entity_id": entity_id, "preset_mode": PRESET_COMFORT},
                blocking=True,
            )

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_climate_rejects_target_temperature_in_standby(
    hass: HomeAssistant,
) -> None:
    """Test standby circuits do not advertise target-temperature control."""
    # Arrange: Set up the integration with the standby Vitocal333G fixture.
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
        # Act: Load the integration and retrieve the first heating circuit.
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        state = next(
            state
            for state in hass.states.async_all("climate")
            if state.entity_id.endswith("heating_circuit_1")
        )

        # Assert: Keep reporting HVAC state but reject temperature control in HA.
        assert state.state == HVACMode.HEAT
        assert not (
            state.attributes["supported_features"]
            & ClimateEntityFeature.TARGET_TEMPERATURE
        )

        with pytest.raises(
            HomeAssistantError,
            match=r"does not support action climate\.set_temperature",
        ):
            await hass.services.async_call(
                "climate",
                SERVICE_SET_TEMPERATURE,
                {"entity_id": state.entity_id, "temperature": 20.0},
                blocking=True,
            )

        client.set_feature.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "temperature_feature_state",
    ["missing", "disabled", "read-only"],
)
async def test_climate_requires_writable_active_program_temperature(
    mock_client: FixtureViClient,
    temperature_feature_state: str,
) -> None:
    """Test unavailable program temperatures do not disable the climate entity."""
    # Arrange: Remove one requirement from the active program temperature feature.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    temperature_feature_name = (
        "heating.circuits.0.operating.programs.normalHeating.temperature"
    )
    features = []
    for feature in device.features:
        if feature.name != temperature_feature_name:
            features.append(feature)
        elif temperature_feature_state == "disabled":
            features.append(replace(feature, is_enabled=False))
        elif temperature_feature_state == "read-only":
            # A hand-built feature carries no write binding and is read-only.
            features.append(
                Feature(
                    name=feature.name,
                    value=feature.value,
                    unit=feature.unit,
                    is_enabled=feature.is_enabled,
                    is_ready=feature.is_ready,
                )
            )

    device = replace(device, features=features)
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock()
    coordinator.data = {map_key: device}
    coordinator.async_set_feature = AsyncMock()
    entity = ViClimate(coordinator, map_key, "0")

    # Act: Resolve the entity's state and advertised capabilities.
    hvac_mode = entity.hvac_mode
    supported_features = entity.supported_features
    target_temperature = entity.native_target_temperature

    # Assert: Keep HVAC state but neither expose nor accept target-temperature control.
    assert hvac_mode == HVACMode.HEAT
    assert not (supported_features & ClimateEntityFeature.TARGET_TEMPERATURE)
    assert target_temperature is None

    with pytest.raises(HomeAssistantError) as error:
        await entity.async_set_temperature(temperature=21.0)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "feature_unavailable"
    assert error.value.translation_placeholders is None

    coordinator.async_set_feature.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial_mode", "initial_program", "requested_mode", "requested_program"),
    [
        pytest.param(
            "heating",
            "normalHeating",
            HVACMode.COOL,
            "normalCooling",
            id="heating-to-cooling",
        ),
        pytest.param(
            "cooling",
            "normalCooling",
            HVACMode.HEAT,
            "normalHeating",
            id="cooling-to-heating",
        ),
        pytest.param(
            "heating",
            "normalHeating",
            HVACMode.HEAT_COOL,
            "normalHeating",
            id="heating-to-heat-cool",
        ),
    ],
)
async def test_climate_sets_temperature_on_program_selected_by_requested_mode(
    mock_client: FixtureViClient,
    initial_mode: str,
    initial_program: str,
    requested_mode: HVACMode,
    requested_program: str,
) -> None:
    """Test combined mode and temperature actions use the selected program."""
    # Arrange: Model the authoritative device state before and after a mode change.
    requested_api_mode = {
        HVACMode.COOL: "cooling",
        HVACMode.HEAT: "heating",
        HVACMode.HEAT_COOL: "heatingCooling",
    }[requested_mode]
    initial_device = (await mock_client.get_full_installation_status("99999"))[0]
    normal_heating_temperature = next(
        feature
        for feature in initial_device.features
        if feature.name
        == "heating.circuits.0.operating.programs.normalHeating.temperature"
    )
    cooling_temperature = replace(
        normal_heating_temperature,
        name="heating.circuits.0.operating.programs.normalCooling.temperature",
        value=18.0,
    )
    mode_constraints = next(
        feature.constraints
        for feature in initial_device.features
        if feature.name == CIRCUIT_MODE_FEATURE
    )
    assert mode_constraints is not None
    initial_features = [
        replace(feature, value=initial_program)
        if feature.name == ACTIVE_PROGRAM_FEATURE
        else replace(
            feature,
            value=initial_mode,
            constraints=replace(
                mode_constraints,
                options=("heating", "cooling", "heatingCooling", "standby"),
            ),
        )
        if feature.name == CIRCUIT_MODE_FEATURE
        else feature
        for feature in initial_device.features
    ]
    initial_device = replace(
        initial_device, features=[*initial_features, cooling_temperature]
    )
    transitioned_device = replace(
        initial_device,
        features=[
            replace(feature, value=requested_program)
            if feature.name == ACTIVE_PROGRAM_FEATURE
            else replace(feature, value=requested_api_mode)
            if feature.name == CIRCUIT_MODE_FEATURE
            else feature
            for feature in initial_device.features
        ],
    )
    map_key = f"{initial_device.gateway_serial}_{initial_device.id}"
    coordinator = MagicMock()
    coordinator.data = {map_key: initial_device}
    coordinator.async_set_feature = AsyncMock(return_value=None)

    async def refresh_after_mode_change() -> None:
        coordinator.data = {map_key: transitioned_device}

    coordinator.async_refresh = AsyncMock(side_effect=refresh_after_mode_change)
    entity = ViClimate(coordinator, map_key, "0")

    # Act: Apply temperature and a different HVAC mode in one climate action.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_temperature(temperature=21.0, hvac_mode=requested_mode)

    # Assert: Refresh before resolving the target temperature of the new program.
    coordinator.async_refresh.assert_awaited_once()
    assert [call.args[1] for call in coordinator.async_set_feature.await_args_list] == [
        CIRCUIT_MODE_FEATURE,
        f"heating.circuits.0.operating.programs.{requested_program}.temperature",
    ]
    assert coordinator.async_set_feature.await_args_list[1].args[2] == 21.0

    # Arrange: Simulate a rejected temperature write after the mode transition.
    coordinator.data = {map_key: initial_device}
    coordinator.async_set_feature.reset_mock()
    coordinator.async_set_feature.side_effect = [
        None,
        ViCommandRejectedError("temperature rejected"),
    ]

    # Act and assert: Preserve the successful mode change in the failure message.
    with (
        pytest.raises(ServiceValidationError) as error,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(temperature=21.0, hvac_mode=requested_mode)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "command_rejected"
    assert error.value.translation_placeholders is None


@pytest.mark.asyncio
async def test_climate_error_handling_and_rollback(
    hass: HomeAssistant, mock_client
) -> None:
    """Test climate temperature service error handling and state rollback."""
    # Arrange: Setup integration and simulate API error.
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "123", "token": "abc"})
    entry.add_to_hass(hass)

    async def mock_set_feature_error(device, feature, value):
        raise HomeAssistantError("Connection Error")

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

        entity_id = "climate.e3_vitocal_16_heating_circuit"
        state = hass.states.get(entity_id)
        assert state is not None
        original_temp = float(state.attributes["temperature"])

        # Act: Set temperature to 25.0 (should fail).
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                "climate",
                SERVICE_SET_TEMPERATURE,
                {"entity_id": entity_id, "temperature": 25.0},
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
async def test_dhw_only_circuit_mode_is_reported_as_off() -> None:
    """Test a DHW-only circuit does not report an unknown HVAC state."""
    # Arrange: Use a fixture where a heating circuit offers the DHW-only mode.
    client = FixtureViClient("Vitocal333G-with-Vitovent300F")
    device = (await client.get_full_installation_status("99999"))[0]
    mode_feature_name = "heating.circuits.0.operating.modes.active"
    device = replace(
        device,
        features=[
            replace(feature, value="dhw")
            if feature.name == mode_feature_name
            else feature
            for feature in device.features
        ],
    )
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock()
    coordinator.data = {map_key: device}
    entity = ViClimate(coordinator, map_key, "0")

    # Act: Read the active Viessmann DHW-only operation mode.
    hvac_mode = entity.hvac_mode

    # Assert: The heating circuit is off while domestic hot water stays available.
    assert hvac_mode == HVACMode.OFF


@pytest.mark.asyncio
async def test_climate_handles_device_removed_by_refresh() -> None:
    """Expose unavailable climate state when its device disappears on refresh."""
    # Arrange: Construct a heating circuit from the normal fixture data.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock(data={map_key: device})
    entity = ViClimate(coordinator, map_key, "0")

    # Act: A later refresh no longer contains the device.
    coordinator.data = {}

    # Assert: Public entity values fall back and the entity becomes unavailable.
    assert not entity.available
    assert entity.native_current_temperature is None
    assert entity.hvac_mode is None
    assert entity.hvac_modes == [HVACMode.HEAT, HVACMode.OFF]
    assert entity.extra_state_attributes == {}

    # Act and assert: A missing temperature is ignored, while unavailable controls fail.
    await entity.async_set_temperature()
    with pytest.raises(HomeAssistantError) as feature_error:
        await entity.async_set_hvac_mode(HVACMode.HEAT)
    assert feature_error.value.translation_domain == DOMAIN
    assert feature_error.value.translation_key == "feature_unavailable"
    assert feature_error.value.translation_placeholders is None

    # Act and assert: A climate entity requires its device at construction time.
    with pytest.raises(ValueError, match="Device missing"):
        ViClimate(MagicMock(data={}), "missing", "0")


@pytest.mark.asyncio
async def test_climate_rejects_unknown_and_rejected_hvac_commands() -> None:
    """Reject unsupported modes and roll back an API-rejected mode change."""
    # Arrange: Use a live mode feature with a coordinator that rejects writes.
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock(data={map_key: device})
    coordinator.async_set_feature = AsyncMock(
        side_effect=ViCommandRejectedError("Locked")
    )
    entity = ViClimate(coordinator, map_key, "0")

    # Act and assert: An unmapped HA mode is rejected before any API write.
    with pytest.raises(ServiceValidationError) as mode_error:
        await entity.async_set_hvac_mode(cast(HVACMode, "legacy-mode"))
    assert mode_error.value.translation_domain == DOMAIN
    assert mode_error.value.translation_key == "unsupported_mode"
    assert mode_error.value.translation_placeholders is None

    # Act and assert: A device rejection clears the optimistic mode.
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as command_error,
    ):
        await entity.async_set_hvac_mode(HVACMode.OFF)
    assert command_error.value.translation_domain == DOMAIN
    assert command_error.value.translation_key == "command_rejected"
    assert command_error.value.translation_placeholders is None
    assert entity.hvac_mode == HVACMode.HEAT


@pytest.mark.asyncio
async def test_climate_translates_client_validation_and_mode_failures() -> None:
    """Translate client validation and mode-write failures without provider text."""
    device = (
        await FixtureViClient("Vitocal250A").get_full_installation_status("99999")
    )[0]
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock(data={map_key: device})
    coordinator.async_set_feature = AsyncMock(side_effect=ValueError("secret detail"))
    entity = ViClimate(coordinator, map_key, "0")

    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as temperature_error,
    ):
        await entity.async_set_temperature(temperature=21.0)
    assert temperature_error.value.translation_key == "command_rejected"
    assert isinstance(temperature_error.value.__cause__, ValueError)

    coordinator.async_set_feature = AsyncMock(side_effect=HomeAssistantError("detail"))
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(HomeAssistantError) as mode_error,
    ):
        await entity.async_set_hvac_mode(HVACMode.OFF)
    assert mode_error.value.translation_key == "mode_change_failed"
    assert isinstance(mode_error.value.__cause__, HomeAssistantError)

    coordinator.async_set_feature = AsyncMock(side_effect=ValueError("private detail"))
    with (
        patch.object(entity, "async_write_ha_state"),
        pytest.raises(ServiceValidationError) as value_mode_error,
    ):
        await entity.async_set_hvac_mode(HVACMode.OFF)
    assert value_mode_error.value.translation_key == "command_rejected"


@pytest.mark.asyncio
async def test_climate_ignores_an_unknown_circuit_pump_status() -> None:
    """Do not infer an HVAC action from an unsupported pump status value."""
    # Arrange: The API can report an unrecognised string during a transient state.
    entity = await _create_hvac_action_entity(
        FixtureViClient("Vitocal250A"),
        {CIRCUIT_PUMP_FEATURE: "transitioning"},
        frozenset(),
    )

    # Act and assert: The entity reports no action rather than a false demand.
    assert entity.hvac_action is None


PROGRAM_PREFIX = "heating.circuits.0.operating.programs."
COOLING_SETPOINTS = {
    "comfortCooling": 24.0,
    "normalCooling": 25.0,
    "reducedCooling": 26.0,
}


async def _create_program_entity(
    device_name: str, active_program: str, *, cooling_first: bool = False
) -> ViClimate:
    """Create a climate entity whose device also reports cooling setpoints."""
    device = (await FixtureViClient(device_name).get_full_installation_status("99999"))[
        0
    ]
    features = [
        replace(feature, value=active_program)
        if feature.name == ACTIVE_PROGRAM_FEATURE
        else feature
        for feature in device.features
    ]
    heating_setpoint = next(
        feature
        for feature in features
        if feature.name.endswith(".temperature")
        and feature.name.startswith(PROGRAM_PREFIX)
    )
    cooling_features = [
        replace(
            heating_setpoint,
            name=f"{PROGRAM_PREFIX}{program}.temperature",
            value=setpoint,
        )
        for program, setpoint in COOLING_SETPOINTS.items()
    ]
    # The API lists programs alphabetically, so "...Cooling" precedes
    # "...Heating"; both orders must resolve to the same setpoint.
    features = (
        [*cooling_features, *features]
        if cooling_first
        else [*features, *cooling_features]
    )
    device = replace(device, features=features)
    map_key = f"{device.gateway_serial}_{device.id}"
    return ViClimate(MagicMock(data={map_key: device}), map_key, "0")


@pytest.mark.parametrize(
    "cooling_first", [True, False], ids=["cooling-first", "heating-first"]
)
@pytest.mark.parametrize(
    ("device_name", "active_program", "expected_program", "expected_setpoint"),
    [
        ("Vitocal250A", "normalHeating", "normalHeating", 20.0),
        ("Vitocal250A", "comfortEnergySaving", "comfortHeating", 22.0),
        ("Vitocal250A", "normalEnergySaving", "normalHeating", 20.0),
        ("Vitocal250A", "reducedEnergySaving", "reducedHeating", 18.0),
        ("Vitocal250A", "normalCooling", "normalCooling", 25.0),
        ("Vitocal250A", "comfortCoolingEnergySaving", "comfortCooling", 24.0),
        ("Vitocal250A", "normalCoolingEnergySaving", "normalCooling", 25.0),
        ("Vitocal250A", "reducedCoolingEnergySaving", "reducedCooling", 26.0),
        ("Vitodens200W", "normal", "normal", None),
        ("Vitodens200W", "reducedEnergySaving", "reduced", None),
    ],
)
@pytest.mark.asyncio
async def test_climate_program_setpoint_matches_direction(
    device_name: str,
    active_program: str,
    expected_program: str,
    expected_setpoint: float | None,
    cooling_first: bool,
) -> None:
    """Resolve each program to the setpoint of its level and direction."""
    # Arrange: Report heating and cooling setpoints in the given order.
    entity = await _create_program_entity(
        device_name, active_program, cooling_first=cooling_first
    )

    # Act: Resolve the setpoint for the active program.
    feature = entity._get_program_temperature_feature(active_program)

    # Assert: Energy saving keeps its base program; cooling never uses heating.
    assert feature is not None
    assert feature.name == f"{PROGRAM_PREFIX}{expected_program}.temperature"
    if expected_setpoint is not None:
        assert entity.native_target_temperature == expected_setpoint


@pytest.mark.parametrize(
    "active_program", ["frostprotection", "standby", "summerEco", "holiday"]
)
@pytest.mark.asyncio
async def test_climate_special_programs_have_no_setpoint(active_program: str) -> None:
    """Special states never borrow a temperature level's setpoint."""
    # Arrange: Report a special state on a device with heating and cooling.
    entity = await _create_program_entity("Vitocal250A", active_program)

    # Act and assert: No setpoint and no target-temperature capability.
    assert entity._get_program_temperature_feature(active_program) is None
    assert entity.native_target_temperature is None
    assert not entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE


@pytest.mark.asyncio
async def test_climate_exposes_display_precision_from_step(
    mock_client: FixtureViClient,
) -> None:
    """Test the display precision follows the active program's step size."""
    # Arrange: Build an entity from the unmodified fixture.
    entity = await _create_hvac_action_entity(mock_client, {}, frozenset())

    # Act and assert: The one-degree step yields zero decimal places.
    assert entity.target_temperature_step == 1.0
    assert entity.suggested_display_precision == 0


@pytest.mark.parametrize(
    "room_temperature",
    [True, "warm", ["21"], {"celsius": 21}],
)
@pytest.mark.asyncio
async def test_climate_reports_unknown_temperature_for_malformed_values(
    mock_client: FixtureViClient, room_temperature: FeatureValue
) -> None:
    """Test a malformed room temperature affects only its own property."""
    # Arrange: Publish a non-numeric room temperature next to valid mode signals.
    entity = await _create_hvac_action_entity(
        mock_client,
        {ROOM_TEMPERATURE_FEATURE: room_temperature},
        frozenset(),
    )

    # Act: Read the malformed temperature alongside the unaffected controls.
    current_temperature = entity.native_current_temperature
    hvac_mode = entity.hvac_mode
    hvac_modes = entity.hvac_modes

    # Assert: Only the malformed property is unknown; the controls stay intact.
    assert current_temperature is None
    assert hvac_mode == HVACMode.HEAT
    assert hvac_modes == [HVACMode.HEAT, HVACMode.OFF]
    assert entity.available


@pytest.mark.parametrize(
    "mode_value",
    [5, ["standby"], {"mode": "standby"}],
)
@pytest.mark.asyncio
async def test_climate_reports_unknown_mode_for_malformed_values(
    mock_client: FixtureViClient, mode_value: FeatureValue
) -> None:
    """Test a malformed circuit mode affects only mode reads, not mode writes."""
    # Arrange: Publish a non-string mode value next to a valid mode control.
    entity = await _create_hvac_action_entity(
        mock_client,
        {CIRCUIT_MODE_FEATURE: mode_value},
        frozenset(),
    )
    entity.coordinator.async_set_feature = AsyncMock(return_value=None)

    # Act: Still execute the mode control with a malformed mode read.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_hvac_mode(HVACMode.OFF)

    # Assert: The malformed read is unknown while the control wrote its candidate.
    assert entity.hvac_mode is None
    entity.coordinator.async_set_feature.assert_awaited_once()
    await_args = entity.coordinator.async_set_feature.await_args
    assert await_args is not None
    args = await_args.args
    assert args[1] == CIRCUIT_MODE_FEATURE
    assert args[2] == "standby"


@pytest.mark.parametrize(
    "program_value",
    [5, ["normalHeating"], {"program": "normalHeating"}],
)
@pytest.mark.asyncio
async def test_climate_reports_unknown_program_for_malformed_values(
    mock_client: FixtureViClient, program_value: FeatureValue
) -> None:
    """Test a malformed active program affects only program-derived properties."""
    # Arrange: Publish a non-string active program next to valid mode signals.
    entity = await _create_hvac_action_entity(
        mock_client,
        {ACTIVE_PROGRAM_FEATURE: program_value},
        frozenset(),
    )

    # Act: Read the program-derived properties and the mode control.
    attributes = entity.extra_state_attributes

    # Assert: The program never becomes a string; the mode control stays intact.
    assert entity.native_target_temperature is None
    assert "active_program" not in attributes
    assert attributes["heating_curve_slope"] == 0.6
    assert attributes["heating_curve_shift"] == 6.0
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.available


@pytest.mark.asyncio
async def test_climate_excludes_malformed_curve_attributes(
    mock_client: FixtureViClient,
) -> None:
    """Test malformed curve values are excluded without failing attribute reads."""
    # Arrange: Publish non-numeric curve slope and shift values.
    entity = await _create_hvac_action_entity(
        mock_client,
        {CURVE_SLOPE_FEATURE: "steep", CURVE_SHIFT_FEATURE: True},
        frozenset(),
    )

    # Act: Read the optional attributes.
    attributes = entity.extra_state_attributes

    # Assert: The malformed values are skipped; the valid program attribute remains.
    assert "heating_curve_slope" not in attributes
    assert "heating_curve_shift" not in attributes
    assert attributes["active_program"] == "normalHeating"


@pytest.mark.parametrize(
    ("mode_options", "expected_api_mode"),
    [
        pytest.param(
            ("cooling", "heating", "heatingCooling", "standby"),
            "heatingCooling",
            id="e3",
        ),
        pytest.param(
            ("dhw", "dhwAndHeating", "dhwAndHeatingCooling", "standby"),
            "dhwAndHeatingCooling",
            id="legacy",
        ),
    ],
)
@pytest.mark.asyncio
async def test_climate_heating_and_cooling_mode(
    mock_client: FixtureViClient,
    mode_options: tuple[str, ...],
    expected_api_mode: str,
) -> None:
    """Map the combined heating and cooling mode in both directions."""
    # Arrange: Offer the combined mode while it is active.
    device = (await mock_client.get_full_installation_status("99999"))[0]
    device = replace(
        device,
        features=[
            replace(
                feature,
                value=expected_api_mode,
                constraints=replace(feature.constraints, options=mode_options),
            )
            if feature.name == CIRCUIT_MODE_FEATURE and feature.constraints
            else feature
            for feature in device.features
        ],
    )
    map_key = f"{device.gateway_serial}_{device.id}"
    coordinator = MagicMock(data={map_key: device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimate(coordinator, map_key, "0")

    # Act: Read the mode while active, then switch into it from standby.
    hvac_mode = entity.hvac_mode
    hvac_modes = entity.hvac_modes
    coordinator.data = {
        map_key: replace(
            device,
            features=[
                replace(feature, value="standby")
                if feature.name == CIRCUIT_MODE_FEATURE
                else feature
                for feature in device.features
            ],
        )
    }
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)

    # Assert: The combined mode is readable, offered and written as API value.
    assert hvac_mode == HVACMode.HEAT_COOL
    assert HVACMode.HEAT_COOL in hvac_modes
    await_args = coordinator.async_set_feature.await_args
    assert await_args is not None
    assert await_args.args[1:] == (CIRCUIT_MODE_FEATURE, expected_api_mode)


@pytest.mark.asyncio
async def test_climate_reports_cooling_in_heating_and_cooling_mode(
    mock_client: FixtureViClient,
) -> None:
    """Report cooling for a cooling demand while heating and cooling is selected."""
    # Arrange: Run the compressor for a cooling program in the combined mode.
    entity = await _create_hvac_action_entity(
        mock_client,
        {
            ACTIVE_PROGRAM_FEATURE: "normalCoolingEnergySaving",
            CIRCUIT_MODE_FEATURE: "heatingCooling",
            CIRCUIT_PUMP_FEATURE: "on",
            COMPRESSOR_ACTIVE_FEATURE: True,
            COOLING_DEMAND_FEATURE: "cooling",
        },
        frozenset(),
    )

    # Act and assert: The demand direction drives the action.
    assert entity.hvac_mode == HVACMode.HEAT_COOL
    assert entity.hvac_action == HVACAction.COOLING


@pytest.mark.asyncio
async def test_climate_clears_optimistic_temperature_when_later_mode_is_rejected(
    mock_client: FixtureViClient,
) -> None:
    """Clear the optimistic temperature if the follow-up mode change is rejected."""
    # Arrange: Accept the temperature write and reject the following mode write.
    entity = await _create_hvac_action_entity(mock_client, {}, frozenset())
    assert entity.hvac_mode == HVACMode.HEAT
    entity.coordinator.async_set_feature = AsyncMock(
        side_effect=[None, ViCommandRejectedError("mode rejected")]
    )

    # Act and assert: The rejection reaches the caller as a validation error.
    with (
        pytest.raises(ServiceValidationError) as error,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(temperature=21.0, hvac_mode=HVACMode.OFF)

    assert error.value.translation_key == "command_rejected"
    assert entity.coordinator.async_set_feature.await_count == 2
    assert entity._optimistic_temp is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refresh_succeeds", "refreshed_mode", "refreshed_program"),
    [
        pytest.param(False, "cooling", "normalCooling", id="refresh-failed"),
        pytest.param(True, "heating", "normalHeating", id="stale-mode"),
        pytest.param(True, "cooling", "normalHeating", id="stale-program-direction"),
    ],
)
async def test_climate_set_temperature_aborts_when_mode_refresh_is_inconsistent(
    mock_client: FixtureViClient,
    refresh_succeeds: bool,
    refreshed_mode: str,
    refreshed_program: str,
) -> None:
    """Abort the temperature write rather than overwriting the wrong program."""
    # Arrange: Start in heating mode with both heating and cooling options.
    base_device = (await mock_client.get_full_installation_status("99999"))[0]
    mode_constraints = next(
        feature.constraints
        for feature in base_device.features
        if feature.name == CIRCUIT_MODE_FEATURE
    )
    assert mode_constraints is not None
    initial_device = replace(
        base_device,
        features=[
            replace(
                feature,
                value="heating",
                constraints=replace(
                    mode_constraints, options=("heating", "cooling", "standby")
                ),
            )
            if feature.name == CIRCUIT_MODE_FEATURE
            else feature
            for feature in base_device.features
        ],
    )
    refreshed_device = replace(
        initial_device,
        features=[
            replace(feature, value=refreshed_mode)
            if feature.name == CIRCUIT_MODE_FEATURE
            else replace(feature, value=refreshed_program)
            if feature.name == ACTIVE_PROGRAM_FEATURE
            else feature
            for feature in initial_device.features
        ],
    )
    map_key = f"{initial_device.gateway_serial}_{initial_device.id}"
    coordinator = MagicMock()
    coordinator.data = {map_key: initial_device}
    coordinator.last_update_success = True
    coordinator.is_device_available.return_value = True
    coordinator.async_set_feature = AsyncMock(return_value=None)

    async def fake_refresh() -> None:
        coordinator.last_update_success = refresh_succeeds
        coordinator.data = {map_key: refreshed_device}

    coordinator.async_refresh = AsyncMock(side_effect=fake_refresh)
    entity = ViClimate(coordinator, map_key, "0")

    # Act and assert: Fail after the mode write without writing the heating setpoint.
    with (
        pytest.raises(HomeAssistantError) as error,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(temperature=22.0, hvac_mode=HVACMode.COOL)

    assert error.value.translation_key == "temperature_change_failed"
    coordinator.async_refresh.assert_awaited_once()
    assert [call.args[1] for call in coordinator.async_set_feature.await_args_list] == [
        CIRCUIT_MODE_FEATURE
    ]


@pytest.mark.asyncio
async def test_climate_clears_optimistic_temperature_on_cancellation(
    mock_client: FixtureViClient,
) -> None:
    """Clear the optimistic temperature if a write task is cancelled."""
    # Arrange: Cancel the coordinator write mid-flight.
    entity = await _create_hvac_action_entity(mock_client, {}, frozenset())
    entity.coordinator.async_set_feature = AsyncMock(
        side_effect=asyncio.CancelledError()
    )

    # Act and assert: Cancellation propagates and the real temperature stays visible.
    with (
        pytest.raises(asyncio.CancelledError),
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(temperature=25.0)

    assert entity._optimistic_temp is None
    assert entity.native_target_temperature == 20.0


@pytest.mark.asyncio
async def test_climate_preserves_oauth_reauth_error_on_temperature_write(
    mock_client: FixtureViClient,
) -> None:
    """Preserve OAuth reauth errors instead of wrapping them as write failures."""
    # Arrange: Raise an HA OAuth reauth error (translation_domain='homeassistant').
    reauth_error = OAuth2TokenRequestReauthError(
        request_info=MagicMock(),
        history=(),
        status=400,
        message="Bad Request",
        headers=MagicMock(),
        domain=DOMAIN,
    )
    entity = await _create_hvac_action_entity(mock_client, {}, frozenset())
    entity.coordinator.async_set_feature = AsyncMock(side_effect=reauth_error)

    # Act and assert: Reauth error propagates unchanged and optimistic temp clears.
    with (
        pytest.raises(OAuth2TokenRequestReauthError) as raised,
        patch.object(entity, "async_write_ha_state"),
    ):
        await entity.async_set_temperature(temperature=25.0)

    assert raised.value is reauth_error
    assert entity._optimistic_temp is None


@pytest.mark.asyncio
async def test_climate_off_preserves_dhw_and_skips_redundant_writes(
    mock_client: FixtureViClient,
) -> None:
    """Keep hot water active when turning off a combined-mode circuit and skip no-ops."""
    # Arrange: Use the legacy CU401B fixture offering dhw, dhwAndHeating, standby.
    cu_device = (
        await FixtureViClient("Vitocal300G-CU401B").get_full_installation_status(
            "99999"
        )
    )[0]
    map_key = f"{cu_device.gateway_serial}_{cu_device.id}"
    coordinator = MagicMock(data={map_key: cu_device})
    coordinator.async_set_feature = AsyncMock(return_value=None)
    entity = ViClimate(coordinator, map_key, "1")
    assert entity.hvac_mode == HVACMode.HEAT

    # Act: Turn off the heating circuit from dhwAndHeating.
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_hvac_mode(HVACMode.OFF)

    # Assert: Selects 'dhw' so domestic hot water stays active.
    coordinator.async_set_feature.assert_awaited_once_with(
        map_key, "heating.circuits.1.operating.modes.active", "dhw"
    )

    # Act: Turning off while already in 'dhw' (HVACMode.OFF) is a no-op.
    coordinator.async_set_feature.reset_mock()
    coordinator.data = {
        map_key: replace(
            cu_device,
            features=[
                replace(feature, value="dhw")
                if feature.name == "heating.circuits.1.operating.modes.active"
                else feature
                for feature in cu_device.features
            ],
        )
    }
    with patch.object(entity, "async_write_ha_state"):
        await entity.async_set_hvac_mode(HVACMode.OFF)

    # Assert: Never overwrites 'dhw' with 'standby'.
    coordinator.async_set_feature.assert_not_awaited()

    # Act and assert: Reject a mode absent from reported options; fall back without constraints.
    with pytest.raises(ServiceValidationError) as error:
        await entity.async_set_hvac_mode(HVACMode.COOL)
    assert error.value.translation_key == "unsupported_mode"

    device_no_constraints = replace(
        (await mock_client.get_full_installation_status("99999"))[0],
        features=[
            replace(feature, constraints=None)
            if feature.name == CIRCUIT_MODE_FEATURE
            else feature
            for feature in (await mock_client.get_full_installation_status("99999"))[
                0
            ].features
        ],
    )
    fallback_key = f"{device_no_constraints.gateway_serial}_{device_no_constraints.id}"
    fallback_coord = MagicMock(data={fallback_key: device_no_constraints})
    fallback_coord.async_set_feature = AsyncMock(return_value=None)
    fallback_entity = ViClimate(fallback_coord, fallback_key, "0")
    with patch.object(fallback_entity, "async_write_ha_state"):
        await fallback_entity.async_set_hvac_mode(HVACMode.OFF)
    fallback_coord.async_set_feature.assert_awaited_once_with(
        fallback_key, CIRCUIT_MODE_FEATURE, "standby"
    )


@pytest.mark.asyncio
async def test_climate_turn_on_off_features_update_dynamically(
    mock_client: FixtureViClient,
) -> None:
    """Compute TURN_ON/TURN_OFF from the latest mode options rather than caching them."""
    # Arrange: Start with only heating mode available (no OFF mode).
    base_device = (await mock_client.get_full_installation_status("99999"))[0]
    mode_constraints = next(
        feature.constraints
        for feature in base_device.features
        if feature.name == CIRCUIT_MODE_FEATURE
    )
    assert mode_constraints is not None
    heating_only = replace(
        base_device,
        features=[
            replace(
                feature,
                constraints=replace(mode_constraints, options=("heating",)),
            )
            if feature.name == CIRCUIT_MODE_FEATURE
            else feature
            for feature in base_device.features
        ],
    )
    map_key = f"{base_device.gateway_serial}_{base_device.id}"
    coordinator = MagicMock(data={map_key: heating_only})
    entity = ViClimate(coordinator, map_key, "0")

    assert not (entity.supported_features & ClimateEntityFeature.TURN_OFF)

    # Act: Update coordinator data to expose standby as well.
    coordinator.data = {map_key: base_device}

    # Assert: TURN_ON and TURN_OFF are now advertised dynamically.
    assert entity.supported_features & ClimateEntityFeature.TURN_ON
    assert entity.supported_features & ClimateEntityFeature.TURN_OFF


@pytest.mark.asyncio
async def test_climate_snaps_fahrenheit_temperature_to_device_step(
    hass: HomeAssistant, mock_client: FixtureViClient
) -> None:
    """Snap Fahrenheit-converted climate setpoints onto the Celsius step grid."""
    # Arrange: Configure Home Assistant for Fahrenheit and spy on real client writes.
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

        # Act: Set 70 °F (21.111... °C) against a 1 °C step constraint.
        await hass.services.async_call(
            "climate",
            SERVICE_SET_TEMPERATURE,
            {
                "entity_id": "climate.e3_vitocal_16_heating_circuit",
                "temperature": 70,
            },
            blocking=True,
        )

        # Assert: The write snapped to 21.0 °C and passed client validation.
        mock_client.set_feature.assert_awaited_once()
        await_args = mock_client.set_feature.await_args
        assert await_args is not None
        args = await_args.args
        assert (
            args[1].name
            == "heating.circuits.0.operating.programs.normalHeating.temperature"
        )
        assert args[2] == 21.0

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
