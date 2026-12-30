"""Select platform for Viessmann Climate Devices."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from vi_api_client import Feature

from . import ViClimateDevicesConfigEntry
from .const import IGNORED_FEATURES, TESTED_DEVICES
from .coordinator import ViClimateDataUpdateCoordinator
from .entity import (
    ViClimateFeatureEntity,
    async_setup_dynamic_entities,
)
from .exceptions import (
    ExceptionTranslationKey,
    home_assistant_error,
)
from .utils import (
    api_value_to_option_key,
    beautify_name,
    is_feature_boolean_like,
    is_feature_ignored,
)

PARALLEL_UPDATES = 0

# Defined selects translate their options: the option keys are the lowercase
# keys of the API values (see api_value_to_option_key).
SELECT_TYPES: dict[str, SelectEntityDescription] = {
    # Whether the system controls the battery itself ("nothing") or follows
    # power or grid connection point setpoints of an external energy manager.
    "ess.battery.control.mode.active": SelectEntityDescription(
        key="ess.battery.control.mode.active",
        translation_key="battery_control_mode",
        entity_category=EntityCategory.CONFIG,
    ),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViClimateDevicesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viessmann Climate Devices select based on a config entry."""
    coordinator = entry.runtime_data
    async_setup_dynamic_entities(
        hass,
        entry,
        coordinator,
        async_add_entities,
        lambda: _discover_selects(coordinator),
    )


def _extract_select_options(feature: Feature | None) -> list[str]:
    """Return normalized string API options from a feature's constraints."""
    if not feature or not feature.constraints or not feature.constraints.options:
        return []

    # Options can be Dict[value, label] or List[value]; normalize to strings.
    normalized_opts: list[str] = []
    for opt in feature.constraints.options:
        if isinstance(opt, dict):
            option_value = opt.get("value")
            if isinstance(option_value, str):
                normalized_opts.append(option_value)
        elif isinstance(opt, str):
            normalized_opts.append(opt)
    return normalized_opts


def _discover_selects(
    coordinator: ViClimateDataUpdateCoordinator,
) -> list[ViClimateSelect]:
    """Discover select entities from the current coordinator data."""
    entities: list[ViClimateSelect] = []

    if coordinator.data:
        for map_key, device in coordinator.data.items():
            for feature in device.features:
                # Skip ignored features early
                if is_feature_ignored(feature.name, IGNORED_FEATURES):
                    continue

                if not feature.is_writable:
                    continue

                if feature.name in SELECT_TYPES:
                    entities.append(
                        ViClimateSelect(
                            coordinator,
                            map_key,
                            feature.name,
                            SELECT_TYPES[feature.name],
                        )
                    )
                    continue

                # Automatic Discovery. Heating circuit and DHW modes are set
                # through the climate and water heater entities only, and
                # boolean-like controls belong to the switch platform.
                if not is_feature_boolean_like(
                    feature.value
                ) and _extract_select_options(feature):
                    description = SelectEntityDescription(
                        key=feature.name,
                        name=beautify_name(feature.name),
                        entity_category=EntityCategory.CONFIG,
                    )
                    # Only disable entities by default for thoroughly tested devices
                    is_tested = device.model_id in TESTED_DEVICES
                    entities.append(
                        ViClimateSelect(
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
class ViClimateSelect(ViClimateFeatureEntity, SelectEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Representation of a Viessmann Climate Devices Select Entity."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        coordinator: ViClimateDataUpdateCoordinator,
        map_key: str,
        feature_name: str,
        description: SelectEntityDescription,
        translation_placeholders: dict[str, str] | None = None,
        enabled_default: bool = True,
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
        self._optimistic_option: str | None = None

    def _to_option(self, api_value: str) -> str:
        """Return the option for an API value; only defined selects translate."""
        if self.entity_description.translation_key is None:
            return api_value
        return api_value_to_option_key(api_value)

    def _get_api_values_by_option(self) -> dict[str, str]:
        """Return the current mapping from HA options to raw API values."""
        return {
            self._to_option(api_value): api_value
            for api_value in _extract_select_options(self.feature_data)
        }

    @property
    def options(self) -> list[str]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the available options from current feature constraints."""
        return list(self._get_api_values_by_option())

    @property
    def current_option(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the current value."""
        # Return optimistic option if set
        if self._optimistic_option is not None:
            return self._optimistic_option

        feat = self.feature_data
        if not feat:
            return None

        # Check if value is valid option
        if isinstance(feat.value, str):
            option = self._to_option(feat.value)
            if option in self.options:
                return option

        return None

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        feat = self.feature_data
        if not feat:
            raise home_assistant_error(ExceptionTranslationKey.FEATURE_UNAVAILABLE)

        api_value = self._get_api_values_by_option().get(option, option)
        self._optimistic_option = option
        self.async_write_ha_state()
        await self._async_write_feature(
            feat.name,
            api_value,
            ExceptionTranslationKey.SELECTION_FAILED,
            self._clear_optimistic_option,
        )

    def _clear_optimistic_option(self) -> None:
        """Forget the unconfirmed option."""
        self._optimistic_option = None
