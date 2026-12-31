"""Water Heater platform for Viessmann Climate Devices."""

from __future__ import annotations

import logging
from typing import Any

# TODO(HA 2026.10): Import WaterHeaterEntityFeature from
# homeassistant.components.water_heater.const and drop the pyright ignore.
from homeassistant.components.water_heater import (
    STATE_ECO,
    STATE_GAS,
    STATE_HEAT_PUMP,
    STATE_PERFORMANCE,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,  # pyright: ignore[reportPrivateImportUsage]
    WaterHeaterServiceArgument,
)
from homeassistant.const import ATTR_TEMPERATURE, STATE_OFF, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from vi_api_client import Feature

from . import ViClimateDevicesConfigEntry
from .coordinator import ViClimateDataUpdateCoordinator
from .entity import ViClimateEntity, async_setup_dynamic_entities
from .exceptions import (
    ExceptionTranslationKey,
    home_assistant_error,
    service_validation_error,
)
from .utils import (
    align_value_to_constraints,
    get_feature_number_value,
    get_feature_string_options,
    get_feature_string_value,
    get_suggested_precision,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

# Features to look for
FEATURE_TARGET_TEMP = "heating.dhw.temperature.main"
FEATURE_CURRENT_TEMP = "heating.dhw.sensors.temperature.hotWaterStorage"
FEATURE_MODE = "heating.dhw.operating.modes.active"

# Mapping from Viessmann API modes to Home Assistant standard states.
# The ``balanced`` API mode is device-family-specific and is handled separately.
VIESSMANN_TO_HA_MODE = {
    "off": STATE_OFF,
    "standby": STATE_OFF,
    "eco": STATE_ECO,
    "efficient": STATE_ECO,
    "efficientWithMinComfort": STATE_PERFORMANCE,
    "comfort": STATE_PERFORMANCE,
    "standard": STATE_GAS,
}

# Reverse mapping for device-independent modes. The first available mode wins.
HA_TO_VIESSMANN_MODES = {
    STATE_OFF: ["off", "standby"],
    STATE_ECO: ["eco", "efficient"],
    STATE_PERFORMANCE: ["comfort", "efficientWithMinComfort"],
    STATE_GAS: ["standard"],
}

DEVICE_FAMILY_MODE_MAPPINGS = {
    "vitocal": {"balanced": STATE_HEAT_PUMP},
    "vitodens": {"balanced": STATE_GAS},
}

# Device roles that identify a family. Legacy heat pumps such as the
# Vitocal 300-G (model ID CU401B_G) report no product family role.
DEVICE_FAMILY_ROLES = {
    "vitocal": frozenset(
        {"type:dhwHeatpump", "type:heatpump", "type:productFamily;Vitocal"}
    ),
    "vitodens": frozenset({"type:productFamily;Vitodens"}),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViClimateDevicesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viessmann Climate Devices water heater."""
    coordinator = entry.runtime_data
    async_setup_dynamic_entities(
        hass,
        entry,
        coordinator,
        async_add_entities,
        lambda: _discover_water_heaters(coordinator),
    )


def _discover_water_heaters(
    coordinator: ViClimateDataUpdateCoordinator,
) -> list[ViClimateWaterHeater]:
    """Discover water heater entities from the current coordinator data."""
    entities: list[ViClimateWaterHeater] = []

    if coordinator.data:
        for map_key, device in coordinator.data.items():
            target_feat = device.get_feature(FEATURE_TARGET_TEMP)
            mode_feat = device.get_feature(FEATURE_MODE)

            if (
                target_feat
                and target_feat.is_writable
                and mode_feat
                and mode_feat.is_writable
            ):
                entities.append(ViClimateWaterHeater(coordinator, map_key, target_feat))
    return entities


# Home Assistant declares `available` as a cached_property while ViClimateEntity
# overrides it with a plain property; the MRO conflict is a false positive.
class ViClimateWaterHeater(ViClimateEntity, WaterHeaterEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Viessmann Water Heater."""

    _attr_translation_key = "dhw_water_heater"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(
        self,
        coordinator: ViClimateDataUpdateCoordinator,
        map_key: str,
        target_feature: Feature,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator, map_key)
        # Primary feature is the Target Temperature control
        self._target_feature_name = target_feature.name
        self._availability_feature_names = (target_feature.name, FEATURE_MODE)

        self._attr_unique_id = f"{self._unique_id_prefix}-water_heater"
        self._optimistic_temp: float | None = None
        self._optimistic_mode: str | None = None

    @property
    def min_temp(self) -> float:
        """Return the minimum target temperature from current constraints."""
        feat = self._get_feature(self._target_feature_name)
        if feat and feat.constraints and feat.constraints.min is not None:
            return feat.constraints.min
        return super().min_temp

    @property
    def max_temp(self) -> float:
        """Return the maximum target temperature from current constraints."""
        feat = self._get_feature(self._target_feature_name)
        if feat and feat.constraints and feat.constraints.max is not None:
            return feat.constraints.max
        return super().max_temp

    @property
    def target_temperature_step(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the target temperature step from current constraints."""
        feat = self._get_feature(self._target_feature_name)
        if feat and feat.constraints and feat.constraints.step is not None:
            return feat.constraints.step
        return None

    def _get_device_family_mode_mapping(self) -> dict[str, str] | None:
        """Return the current device family's API-to-HA mode mapping.

        The device roles decide first. Devices without a family role fall
        back to the family name inside the model ID, such as
        ``E3_Vitodens_300_0419``.
        """
        device = self.coordinator.data.get(self._map_key)
        if not device:
            return None
        for family, family_modes in DEVICE_FAMILY_MODE_MAPPINGS.items():
            if DEVICE_FAMILY_ROLES[family].intersection(device.roles):
                return family_modes
        model_id = device.model_id.lower()
        for family, family_modes in DEVICE_FAMILY_MODE_MAPPINGS.items():
            if family in model_id:
                return family_modes
        return None

    def _map_api_mode_to_ha_mode(self, api_mode: str) -> str | None:
        """Map an API mode to the device family's HA operation mode."""
        if family_modes := self._get_device_family_mode_mapping():
            return family_modes.get(api_mode) or VIESSMANN_TO_HA_MODE.get(api_mode)
        return VIESSMANN_TO_HA_MODE.get(api_mode)

    def _get_api_mode_candidates(self, operation_mode: str) -> list[str]:
        """Return API modes that represent an HA operation on this device."""
        if family_modes := self._get_device_family_mode_mapping():
            family_candidates = [
                api_mode
                for api_mode, ha_mode in family_modes.items()
                if ha_mode == operation_mode
            ]
            return family_candidates + HA_TO_VIESSMANN_MODES.get(operation_mode, [])
        return HA_TO_VIESSMANN_MODES.get(operation_mode, [])

    @property
    def suggested_display_precision(self) -> int | None:
        """Return the suggested number of decimal places."""
        return get_suggested_precision(self.target_temperature_step)

    # --- Properties ---

    @property
    def native_current_temperature(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the current temperature."""
        feat = self._get_feature(FEATURE_CURRENT_TEMP)
        if feat is None:
            return None
        number = get_feature_number_value(feat.value)
        return float(number) if number is not None else None

    @property
    def native_target_temperature(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the temperature we try to reach."""
        if self._optimistic_temp is not None:
            return self._optimistic_temp
        feat = self._get_feature(self._target_feature_name)
        if feat is None:
            return None
        number = get_feature_number_value(feat.value)
        return float(number) if number is not None else None

    @property
    def current_operation(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return current operation mode mapped to HA standard state."""
        if self._optimistic_mode is not None:
            return self._optimistic_mode
        feat = self._get_feature(FEATURE_MODE)
        if feat is None:
            return None
        api_mode = get_feature_string_value(feat.value)
        if api_mode is None:
            return None
        return self._map_api_mode_to_ha_mode(api_mode)

    @property
    def operation_list(self) -> list[str]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return available operation modes as HA standard states."""
        feat = self._get_feature(FEATURE_MODE)
        if not feat or not feat.constraints or not feat.constraints.options:
            # Fallback
            return [STATE_OFF, STATE_ECO, STATE_PERFORMANCE]

        # Get API modes from constraints
        api_modes = get_feature_string_options(feat.constraints.options)

        # Convert to HA standard states (deduplicated)
        ha_modes: set[str] = set()
        for api_mode in api_modes:
            ha_mode = self._map_api_mode_to_ha_mode(api_mode)
            if ha_mode:
                ha_modes.add(ha_mode)

        return sorted(ha_modes)

    # --- Actions ---

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature and optional operation mode."""
        value = kwargs.get(ATTR_TEMPERATURE)
        operation_mode = kwargs.get(WaterHeaterServiceArgument.OPERATION_MODE)
        if value is None and operation_mode is None:
            return

        feat = (
            self._get_feature(self._target_feature_name) if value is not None else None
        )
        if value is not None and not feat:
            raise home_assistant_error(ExceptionTranslationKey.FEATURE_UNAVAILABLE)

        if operation_mode is not None:
            if not self._get_feature(FEATURE_MODE):
                raise home_assistant_error(ExceptionTranslationKey.FEATURE_UNAVAILABLE)
            if operation_mode not in self.operation_list:
                raise service_validation_error(ExceptionTranslationKey.UNSUPPORTED_MODE)

        mode_changed = False
        if operation_mode is not None and operation_mode not in (
            STATE_OFF,
            self.current_operation,
        ):
            await self.async_set_operation_mode(operation_mode)
            mode_changed = True

        if value is not None and feat is not None:
            aligned_value = align_value_to_constraints(value, feat.constraints)
            self._optimistic_temp = aligned_value
            self.async_write_ha_state()
            await self._async_write_feature(
                feat.name,
                aligned_value,
                ExceptionTranslationKey.TEMPERATURE_CHANGE_FAILED,
                self._clear_optimistic_temp,
            )

        if (
            operation_mode is not None
            and not mode_changed
            and operation_mode != self.current_operation
        ):
            await self.async_set_operation_mode(operation_mode)

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set new operation mode."""
        feat = self._get_feature(FEATURE_MODE)
        if not feat:
            raise home_assistant_error(ExceptionTranslationKey.FEATURE_UNAVAILABLE)

        # Get available API modes from device
        available_api_modes = self._get_available_api_modes(feat)

        # Convert HA standard state to Viessmann API mode
        # Find first candidate that's actually available on device
        candidates = self._get_api_mode_candidates(operation_mode)
        viessmann_mode = None
        for candidate in candidates:
            if candidate in available_api_modes:
                viessmann_mode = candidate
                break

        if viessmann_mode is None:
            # Fallback: use first candidate even if not in list
            viessmann_mode = candidates[0] if candidates else operation_mode
            _LOGGER.warning(
                "Mode %s not in available modes %s, trying %s anyway",
                operation_mode,
                available_api_modes,
                viessmann_mode,
            )

        self._optimistic_mode = operation_mode
        self.async_write_ha_state()
        await self._async_write_feature(
            feat.name,
            viessmann_mode,
            ExceptionTranslationKey.MODE_CHANGE_FAILED,
            self._clear_optimistic_mode,
        )

    def _clear_optimistic_temp(self) -> None:
        """Forget the unconfirmed target temperature."""
        self._optimistic_temp = None

    def _clear_optimistic_mode(self) -> None:
        """Forget the unconfirmed operation mode."""
        self._optimistic_mode = None

    def _get_available_api_modes(self, feat: Feature) -> list[str]:
        """Get list of available API modes from feature constraints."""
        if feat.constraints and feat.constraints.options:
            return get_feature_string_options(feat.constraints.options)
        return []
