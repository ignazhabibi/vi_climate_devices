"""Tests for translation keys in the Viessmann Climate Devices integration."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.vi_climate_devices.binary_sensor import (
    BINARY_SENSOR_TEMPLATES,
    BINARY_SENSOR_TYPES,
    STATUS_BINARY_SENSOR_TYPES,
)
from custom_components.vi_climate_devices.climate import ViClimate
from custom_components.vi_climate_devices.exceptions import ExceptionTranslationKey
from custom_components.vi_climate_devices.fan import ViClimateFan
from custom_components.vi_climate_devices.number import NUMBER_TEMPLATES, NUMBER_TYPES
from custom_components.vi_climate_devices.select import SELECT_TYPES
from custom_components.vi_climate_devices.sensor import (
    ACTIVE_PROGRAM_OPTIONS,
    BATTERY_OPERATION_STATE_OPTIONS,
    BYPASS_MODE_OPTIONS,
    NOISE_REDUCTION_OPTIONS,
    PV_STATUS_OPTIONS,
    SENSOR_TEMPLATES,
    SENSOR_TYPES,
    STATUS_SENSOR_TYPES,
    VALVE_POSITION_OPTIONS,
    VENTILATION_LEVEL_OPTIONS,
    VENTILATION_REASON_OPTIONS,
)
from custom_components.vi_climate_devices.status_messages import (
    HEAT_PUMP_STATE_OPTIONS,
    HEATING_ROD_STAGE_OPTIONS,
)
from custom_components.vi_climate_devices.switch import SWITCH_TYPES
from custom_components.vi_climate_devices.water_heater import (
    DEVICE_FAMILY_MODE_MAPPINGS,
    VIESSMANN_TO_HA_MODE,
    ViClimateWaterHeater,
)


def load_json(path: Path):
    """Load JSON data from a file."""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def get_entity_definitions(platform):
    """Returns a list of EntityDescription objects for the platform."""
    descriptions = []

    if platform == "sensor":
        # Static sensor definitions.
        descriptions.extend(SENSOR_TYPES.values())
        # Templates.
        for t in SENSOR_TEMPLATES:
            descriptions.append(t.description)
        descriptions.extend(STATUS_SENSOR_TYPES)

    elif platform == "binary_sensor":
        descriptions.extend(BINARY_SENSOR_TYPES.values())
        for t in BINARY_SENSOR_TEMPLATES:
            descriptions.append(t.description)
        descriptions.extend(STATUS_BINARY_SENSOR_TYPES)

    elif platform == "number":
        descriptions.extend(NUMBER_TYPES.values())
        for t in NUMBER_TEMPLATES:
            descriptions.append(t.description)

    elif platform == "switch":
        descriptions.extend(SWITCH_TYPES.values())

    elif platform == "select":
        descriptions.extend(SELECT_TYPES.values())

    elif platform == "fan":
        mock_coordinator = MagicMock()
        mock_coordinator.data = {"test_key": MagicMock()}
        entity = ViClimateFan(mock_coordinator, "test_key")
        descriptions.append(SimpleNamespace(translation_key=entity.translation_key))

    elif platform == "climate":
        mock_coordinator = MagicMock()
        mock_coordinator.data = {"test_key": MagicMock(features=[])}
        entity = ViClimate(mock_coordinator, "test_key", "0")
        descriptions.append(SimpleNamespace(translation_key=entity.translation_key))

    elif platform == "water_heater":
        # Arrange: Instantiate entity with mocks to read the REAL translation_key property
        mock_coordinator = MagicMock()
        mock_coordinator.data = {"test_key": MagicMock()}  # Device mock
        mock_feature = MagicMock(name="heating.dhw.temperature.main")

        entity = ViClimateWaterHeater(mock_coordinator, "test_key", mock_feature)

        # Now we get the actual key defined in the code ("dhw_water_heater")
        descriptions.append(SimpleNamespace(translation_key=entity.translation_key))

    return descriptions


MIGRATED_ENTITY_ICONS = {
    "number": {
        "dhw_hysteresis": "mdi:thermometer-lines",
        "dhw_hysteresis_on": "mdi:thermometer-plus",
        "dhw_hysteresis_off": "mdi:thermometer-minus",
        "dhw_target_temperature": "mdi:thermometer",
        "heating_curve_slope": "mdi:slope-uphill",
        "heating_curve_shift": "mdi:arrow-up-down",
        "heating_circuit_program_temperature": "mdi:thermometer",
        "heating_circuit_temperature_limit_min": "mdi:thermometer-low",
        "heating_circuit_temperature_limit_max": "mdi:thermometer-high",
    },
    "sensor": {
        "heating_rod_hours": "mdi:counter",
        "heating_rod_starts": "mdi:counter",
        "scop_dhw": "mdi:chart-line",
        "scop_heating": "mdi:chart-line",
        "scop_total": "mdi:chart-line",
        "supply_pressure": "mdi:gauge",
        "volumetric_flow": "mdi:gauge",
        "valve_position": "mdi:valve",
        "burner_modulation": "mdi:fire",
        "burner_starts": "mdi:counter",
        "burner_hours": "mdi:counter",
        "compressor_hours": "mdi:counter",
        "compressor_starts": "mdi:counter",
        "compressor_phase": "mdi:state-machine",
        "compressor_inlet_pressure": "mdi:gauge",
        "compressor_speed_current": "mdi:fan",
        "compressor_speed_setpoint": "mdi:fan",
        "fan_speed": "mdi:fan",
        "evaporator_overheat_temperature": "mdi:thermometer",
        "condensor_liquid_temperature": "mdi:thermometer",
    },
    "switch": {
        "dhw_one_time_charge": "mdi:water-boiler",
        "dhw_hygiene": "mdi:shield-check",
    },
}


@pytest.fixture
def translations():
    """Load all translation files."""
    base_dir = Path(__file__).resolve().parent.parent
    component_dir = base_dir / "custom_components" / "vi_climate_devices"

    return {
        "icons": load_json(component_dir / "icons.json"),
        "strings": load_json(component_dir / "strings.json"),
        "en": load_json(component_dir / "translations" / "en.json"),
        "de": load_json(component_dir / "translations" / "de.json"),
    }


@pytest.mark.parametrize(
    "platform",
    [
        "sensor",
        "binary_sensor",
        "number",
        "switch",
        "select",
        "fan",
        "climate",
        "water_heater",
    ],
)
def test_entity_has_translation_key(platform):
    """Verify that every entity description has a translation_key set."""
    # Arrange: Load definitions for the specific platform.
    descriptions = get_entity_definitions(platform)

    # Act & Assert: Iterate through all descriptions and verify existence of translation_key.
    for i, desc in enumerate(descriptions):
        key_name = getattr(desc, "key", "UNKNOWN")
        translation_key = getattr(desc, "translation_key", None)
        assert translation_key, (
            f"EntityDescription at index {i} in {platform} is missing a translation_key. Key: {key_name}"
        )


@pytest.mark.parametrize(
    "platform",
    [
        "sensor",
        "binary_sensor",
        "number",
        "switch",
        "select",
        "fan",
        "climate",
        "water_heater",
    ],
)
def test_translation_keys_exist(platform, translations):
    """Verify that all used translation keys exist in translation files."""
    # Arrange: Get unique translation keys used by the platform.
    descriptions = get_entity_definitions(platform)
    used_keys = {desc.translation_key for desc in descriptions}

    # Act: Check against loaded translation files.
    missing_strings = []
    missing_en = []
    missing_de = []

    for key in used_keys:
        # Check strings.json (Developer Strings)
        if key not in translations["strings"].get("entity", {}).get(platform, {}):
            missing_strings.append(key)

        # Check en.json (English)
        if key not in translations["en"].get("entity", {}).get(platform, {}):
            missing_en.append(key)

        # Check de.json (German)
        if key not in translations["de"].get("entity", {}).get(platform, {}):
            missing_de.append(key)

    # Assert: Report any missing keys.
    error_msg = []
    if missing_strings:
        error_msg.append(f"Missing in strings.json: {missing_strings}")
    if missing_en:
        error_msg.append(f"Missing in en.json: {missing_en}")
    if missing_de:
        error_msg.append(f"Missing in de.json: {missing_de}")

    assert not error_msg, (
        f"Missing translations for platform '{platform}':\n" + "\n".join(error_msg)
    )


def test_migrated_entity_icons_are_translated_without_direct_descriptions(
    translations,
) -> None:
    """Keep curated icons in icons.json and out of entity metadata and locales."""
    # Arrange: The migration contract preserves the exact former icon values.
    for platform, expected_icons in MIGRATED_ENTITY_ICONS.items():
        descriptions = get_entity_definitions(platform)
        descriptions_by_key = {
            description.translation_key: description for description in descriptions
        }

        # Act and assert: icons.json provides each former icon by translation key.
        for translation_key, expected_icon in expected_icons.items():
            assert translations["icons"]["entity"][platform][translation_key] == {
                "default": expected_icon
            }
            assert descriptions_by_key[translation_key].icon is None

        # Assert: Names remain translated, and locale files contain no icon metadata.
        for source_name in ("strings", "en", "de"):
            source = translations[source_name]
            translated_entities = source["entity"][platform]
            for translation_key in expected_icons:
                translation = translated_entities[translation_key]
                assert "name" in translation, (
                    f"{source_name} {platform}.{translation_key} has an orphaned icon"
                )
                assert "icon" not in translation


def test_water_heater_state_translations_cover_only_exposed_states(translations):
    """Translate only HA operation states the water heater can expose."""
    # Arrange: The entity maps every API mode to an HA standard state.
    exposed_states = set(VIESSMANN_TO_HA_MODE.values())
    for family_modes in DEVICE_FAMILY_MODE_MAPPINGS.values():
        exposed_states.update(family_modes.values())

    # Act & Assert: Raw API modes never appear as state translation keys.
    for source_name in ("strings", "en", "de"):
        entity = translations[source_name]["entity"]["water_heater"]
        states = entity["dhw_water_heater"]["state"]
        assert set(states) <= exposed_states, source_name


def test_exception_translation_keys_exist_in_all_maintained_translations(
    translations,
) -> None:
    """Keep every user-facing integration exception translatable."""
    # Arrange: The semantic exception taxonomy is the source of every raised key.
    exception_keys = {key.value for key in ExceptionTranslationKey}

    # Act and assert: Each maintained source must define every exception message.
    for source_name in ("strings", "en", "de"):
        source = translations[source_name]
        translated_keys = set(source.get("exceptions", {}))
        assert exception_keys <= translated_keys, (
            f"Missing exception translations in {source_name}: "
            f"{sorted(exception_keys - translated_keys)}"
        )
        for key in exception_keys:
            translation = source["exceptions"][key]
            assert isinstance(translation, dict), (
                f"{source_name} exceptions.{key} must be a mapping with a message"
            )
            assert translation.get("message")


def test_config_flow_abort_reasons_exist_in_all_maintained_translations(
    translations,
) -> None:
    """Keep every config flow abort reason translatable."""
    # Arrange: Collect the explicit abort reasons from the config flow source.
    config_flow_source = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "vi_climate_devices"
        / "config_flow.py"
    ).read_text(encoding="utf-8")
    abort_reasons = set(
        re.findall(r'async_abort\(\s*reason="([^"]+)"', config_flow_source)
    )
    assert abort_reasons

    # Act and assert: Each maintained source must define every abort reason.
    for source_name in ("strings", "en", "de"):
        translated_reasons = set(
            translations[source_name].get("config", {}).get("abort", {})
        )
        assert abort_reasons <= translated_reasons, (
            f"Missing abort translations in {source_name}: "
            f"{sorted(abort_reasons - translated_reasons)}"
        )


@pytest.mark.parametrize(
    ("translation_key", "options"),
    [
        ("heating_circuit_active_program", ACTIVE_PROGRAM_OPTIONS),
        ("noise_reduction_program", NOISE_REDUCTION_OPTIONS),
        ("valve_position", VALVE_POSITION_OPTIONS),
        ("heat_pump_state", HEAT_PUMP_STATE_OPTIONS),
        ("heating_rod_stage", HEATING_ROD_STAGE_OPTIONS),
        ("battery_operation_state", BATTERY_OPERATION_STATE_OPTIONS),
        ("pv_status", PV_STATUS_OPTIONS),
        ("ventilation_reason", VENTILATION_REASON_OPTIONS),
        ("bypass_mode", BYPASS_MODE_OPTIONS),
        ("ventilation_level", VENTILATION_LEVEL_OPTIONS),
    ],
)
def test_enum_sensor_states_are_translated(translations, translation_key, options):
    """Every enum option is a valid state key with a translation in all locales."""
    for option in options:
        assert re.fullmatch(r"[a-z0-9_]+", option), option
    for source_name in ("strings", "en", "de"):
        states = translations[source_name]["entity"]["sensor"][translation_key]["state"]
        assert sorted(states) == sorted(options), source_name


def test_numbered_names_have_a_plain_variant(translations):
    """Every numbered entity has a plain and a numbered name in all locales."""
    numbered_keys = {("climate", "heating_circuit")} | {
        (platform, template.description.translation_key)
        for platform, templates in (
            ("sensor", SENSOR_TEMPLATES),
            ("binary_sensor", BINARY_SENSOR_TEMPLATES),
            ("number", NUMBER_TEMPLATES),
        )
        for template in templates
    }
    for source_name in ("strings", "en", "de"):
        entities = translations[source_name]["entity"]
        for platform, key in numbered_keys:
            assert f"{key}_numbered" in entities[platform], (source_name, key)
        for platform, platform_entities in entities.items():
            for key, translation in platform_entities.items():
                name = translation.get("name", "")
                assert "{index}" not in name, (source_name, platform, key)
                if key.endswith("_numbered"):
                    assert "{number}" in name, (source_name, platform, key)
                    assert key.removesuffix("_numbered") in platform_entities
                else:
                    assert "{number}" not in name, (source_name, platform, key)


def test_english_translation_matches_strings(translations):
    """Keep translations/en.json identical to the strings.json source."""
    assert translations["en"] == translations["strings"]


def test_program_temperature_numbers_have_icons_and_translations(translations) -> None:
    """Every concrete heating circuit program temperature number has an icon."""
    programs = (
        "comfort",
        "comfort_cooling",
        "comfort_heating",
        "normal",
        "normal_cooling",
        "normal_heating",
        "reduced",
        "reduced_cooling",
        "reduced_heating",
        "eco",
        "eco_cooling",
        "eco_heating",
    )
    number_icons = translations["icons"]["entity"]["number"]
    for program in programs:
        for suffix in ("", "_numbered"):
            key = f"heating_circuit_program_{program}_temperature{suffix}"
            assert number_icons.get(key) == {"default": "mdi:thermometer"}, key
            for source_name in ("strings", "en", "de"):
                assert key in translations[source_name]["entity"]["number"], (
                    source_name,
                    key,
                )
