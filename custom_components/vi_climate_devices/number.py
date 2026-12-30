"""Number platform for Viessmann Climate Devices."""

from __future__ import annotations

import re
from dataclasses import replace

from homeassistant.components.number import (
    DEFAULT_MAX_VALUE,
    DEFAULT_MIN_VALUE,
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from vi_api_client import Device

from . import ViClimateDevicesConfigEntry
from .const import IGNORED_FEATURES, TESTED_DEVICES
from .coordinator import ViClimateDataUpdateCoordinator
from .entity import (
    EntityTemplate,
    ViClimateFeatureEntity,
    async_setup_dynamic_entities,
    get_template_translation,
)
from .exceptions import (
    ExceptionTranslationKey,
    home_assistant_error,
)
from .utils import (
    align_value_to_constraints,
    beautify_name,
    get_feature_number_value,
    get_suggested_precision,
    is_feature_ignored,
)

PARALLEL_UPDATES = 0


# Templates with regex patterns for dynamic feature names
NUMBER_TEMPLATES: tuple[EntityTemplate[NumberEntityDescription], ...] = (
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.heating\.curve\.slope$"),
        description=NumberEntityDescription(
            key="placeholder",
            translation_key="heating_curve_slope",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.heating\.curve\.shift$"),
        description=NumberEntityDescription(
            key="placeholder",
            translation_key="heating_curve_shift",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=NumberDeviceClass.TEMPERATURE_DELTA,
        ),
    ),
    EntityTemplate(
        # Matches: comfort, normal, reduced, eco, comfortCooling, comfortHeating, etc.
        # Flat name example: heating.circuits.0.operating.programs.comfort.temperature
        pattern=re.compile(
            r"^heating\.circuits\.(\d+)\.operating\.programs\."
            r"((?:comfort|normal|reduced|eco)(?:Cooling|Heating|))\.temperature$"
        ),
        description=NumberEntityDescription(
            key="placeholder",
            translation_key="heating_circuit_program_temperature",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=NumberDeviceClass.TEMPERATURE,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.temperature\.levels\.min$"),
        description=NumberEntityDescription(
            key="placeholder",
            translation_key="heating_circuit_temperature_limit_min",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=NumberDeviceClass.TEMPERATURE,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.temperature\.levels\.max$"),
        description=NumberEntityDescription(
            key="placeholder",
            translation_key="heating_circuit_temperature_limit_max",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=NumberDeviceClass.TEMPERATURE,
        ),
    ),
)

NUMBER_TYPES: dict[str, NumberEntityDescription] = {
    "heating.dhw.temperature.hysteresis": NumberEntityDescription(
        key="heating.dhw.temperature.hysteresis",
        translation_key="dhw_hysteresis",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTemperature.KELVIN,
        device_class=NumberDeviceClass.TEMPERATURE_DELTA,
        entity_registry_enabled_default=False,
    ),
    "heating.dhw.temperature.hysteresis.switchOnValue": (
        NumberEntityDescription(
            key="heating.dhw.temperature.hysteresis.switchOnValue",
            translation_key="dhw_hysteresis_on",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.KELVIN,
            device_class=NumberDeviceClass.TEMPERATURE_DELTA,
        )
    ),
    "heating.dhw.temperature.hysteresis.switchOffValue": (
        NumberEntityDescription(
            key="heating.dhw.temperature.hysteresis.switchOffValue",
            translation_key="dhw_hysteresis_off",
            mode=NumberMode.BOX,
            entity_category=EntityCategory.CONFIG,
            native_unit_of_measurement=UnitOfTemperature.KELVIN,
            device_class=NumberDeviceClass.TEMPERATURE_DELTA,
        )
    ),
    "heating.dhw.temperature.hygiene": NumberEntityDescription(
        key="heating.dhw.temperature.hygiene",
        translation_key="dhw_hygiene_temperature",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=NumberDeviceClass.TEMPERATURE,
    ),
    "heating.dhw.temperature.main": NumberEntityDescription(
        key="heating.dhw.temperature.main",
        translation_key="dhw_target_temperature",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=NumberDeviceClass.TEMPERATURE,
    ),
    # Second DHW setpoint of controllers such as the CU401B
    "heating.dhw.temperature.temp2": NumberEntityDescription(
        key="heating.dhw.temperature.temp2",
        translation_key="dhw_target_temperature_2",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=NumberDeviceClass.TEMPERATURE,
    ),
    # How long a ventilation quick mode runs once started.
    "ventilation.quickmodes.forcedLevelFour.defaultRuntime": NumberEntityDescription(
        key="ventilation.quickmodes.forcedLevelFour.defaultRuntime",
        translation_key="ventilation_quick_mode_forced_level_four_runtime",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=NumberDeviceClass.DURATION,
    ),
    "ventilation.quickmodes.silent.defaultRuntime": NumberEntityDescription(
        key="ventilation.quickmodes.silent.defaultRuntime",
        translation_key="ventilation_quick_mode_silent_runtime",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=NumberDeviceClass.DURATION,
    ),
    "ventilation.quickmodes.temporaryShutdown.defaultRuntime": NumberEntityDescription(
        key="ventilation.quickmodes.temporaryShutdown.defaultRuntime",
        translation_key="ventilation_quick_mode_temporary_shutdown_runtime",
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        device_class=NumberDeviceClass.DURATION,
    ),
}


def _get_number_entity_description(
    feature_name: str, device: Device
) -> tuple[NumberEntityDescription, dict[str, str]] | None:
    """Find a matching entity description for a dynamic feature name."""
    for template in NUMBER_TEMPLATES:
        match = template.pattern.match(feature_name)
        if not match:
            continue
        groups = match.groups()
        # If pattern has 2 groups, second is program
        program = groups[1] if len(groups) > 1 else None

        base_desc = template.description
        base_trans_key = str(base_desc.translation_key)

        # Program specific logic
        if program:
            program_snake = re.sub(r"(?<!^)(?=[A-Z])", "_", program).lower()
            base_trans_key = f"heating_circuit_program_{program_snake}_temperature"

        new_trans_key, placeholders = get_template_translation(
            match, base_trans_key, device
        )
        new_desc = replace(
            base_desc,
            key=feature_name,
            translation_key=new_trans_key,
        )
        return new_desc, placeholders
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViClimateDevicesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viessmann Climate Devices number based on a config entry."""
    coordinator = entry.runtime_data
    async_setup_dynamic_entities(
        hass,
        entry,
        coordinator,
        async_add_entities,
        lambda: _discover_numbers(coordinator),
    )


def _discover_numbers(
    coordinator: ViClimateDataUpdateCoordinator,
) -> list[ViClimateNumber]:
    """Discover number entities from the current coordinator data."""
    entities: list[ViClimateNumber] = []

    if coordinator.data:
        for map_key, device in coordinator.data.items():
            for feature in device.features:
                # Skip ignored features early
                if is_feature_ignored(feature.name, IGNORED_FEATURES):
                    continue

                # Numbers need a writable feature and bounded constraints.
                if (
                    not feature.is_writable
                    or not feature.constraints
                    or (
                        feature.constraints.min is None
                        and feature.constraints.max is None
                    )
                ):
                    continue

                # 1. Defined Entities
                if feature.name in NUMBER_TYPES:
                    desc = NUMBER_TYPES[feature.name]
                    entities.append(
                        ViClimateNumber(coordinator, map_key, feature.name, desc)
                    )
                    continue

                # 2. Configured Templates
                if match_result := _get_number_entity_description(feature.name, device):
                    desc, placeholders = match_result
                    entities.append(
                        ViClimateNumber(
                            coordinator,
                            map_key,
                            feature.name,
                            desc,
                            translation_placeholders=placeholders,
                        )
                    )
                    continue

                # Automatic Discovery (Fallback)
                # Control must exist and have min/max constraints
                description = NumberEntityDescription(
                    key=feature.name,
                    name=beautify_name(feature.name),
                    entity_category=EntityCategory.CONFIG,
                )
                # Only disable entities by default for thoroughly tested devices
                is_tested = device.model_id in TESTED_DEVICES
                entities.append(
                    ViClimateNumber(
                        coordinator,
                        map_key,
                        feature.name,
                        description,
                        enabled_default=not is_tested,
                    )
                )
    return entities


# Home Assistant declares `available` as a cached_property while ViClimateEntity
# overrides it with a plain property; the MRO conflict is a false positive.
class ViClimateNumber(ViClimateFeatureEntity, NumberEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Viessmann Climate Devices Number Entity."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        coordinator: ViClimateDataUpdateCoordinator,
        map_key: str,
        feature_name: str,
        description: NumberEntityDescription,
        translation_placeholders: dict[str, str] | None = None,
        enabled_default: bool | None = None,
    ) -> None:
        """Initialize the entity."""
        super().__init__(
            coordinator,
            map_key,
            feature_name,
            description,
            translation_placeholders,
            enabled_default,
        )
        self.entity_description = description
        self._optimistic_value: float | None = None

    @property
    def native_min_value(self) -> float:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the minimum value from current feature constraints."""
        feat = self.feature_data
        if feat and feat.constraints and feat.constraints.min is not None:
            return float(feat.constraints.min)
        if self.entity_description.native_min_value is not None:
            return self.entity_description.native_min_value
        return DEFAULT_MIN_VALUE

    @property
    def native_max_value(self) -> float:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the maximum value from current feature constraints."""
        feat = self.feature_data
        if feat and feat.constraints and feat.constraints.max is not None:
            return float(feat.constraints.max)
        if self.entity_description.native_max_value is not None:
            return self.entity_description.native_max_value
        return DEFAULT_MAX_VALUE

    @property
    def native_step(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the increment/decrement step from current feature constraints."""
        feat = self.feature_data
        if feat and feat.constraints and feat.constraints.step is not None:
            return float(feat.constraints.step)
        return self.entity_description.native_step

    @property
    def extra_state_attributes(self) -> dict[str, str]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return entity specific state attributes."""
        return {
            "viessmann_feature_name": self._feature_name,
        }

    @property
    def suggested_display_precision(self) -> int | None:
        """Return the suggested number of decimal places."""
        return get_suggested_precision(self.native_step)

    @property
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the current value in the representation its step implies."""
        # Return optimistic value if set, otherwise from coordinator
        if self._optimistic_value is not None:
            value: float | None = self._optimistic_value
        else:
            feat = self.feature_data
            value = get_feature_number_value(feat.value) if feat else None
        if value is None:
            return None
        # The API returns whole numbers as int, while Home Assistant writes
        # floats. Normalizing by step keeps a confirmed write and the next
        # refresh on one state: "6" for whole-number steps, "0.5" otherwise.
        if get_suggested_precision(self.native_step) == 0:
            return round(value)
        return float(value)

    async def async_set_native_value(self, value: float) -> None:
        """Update the current value."""
        feat = self.feature_data
        if not feat:
            raise home_assistant_error(ExceptionTranslationKey.FEATURE_UNAVAILABLE)

        aligned_value = align_value_to_constraints(value, feat.constraints)
        self._optimistic_value = aligned_value
        self.async_write_ha_state()

        await self._async_write_feature(
            feat.name,
            aligned_value,
            ExceptionTranslationKey.NUMBER_CHANGE_FAILED,
            self._clear_optimistic_value,
        )

    def _clear_optimistic_value(self) -> None:
        """Forget the unconfirmed value."""
        self._optimistic_value = None
