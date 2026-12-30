"""Sensor platform for Viessmann Climate Devices."""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Callable
from datetime import tzinfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    REVOLUTIONS_PER_MINUTE,
    EntityCategory,
    Platform,
    UnitOfDensity,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfPressure,
    UnitOfRatio,
    UnitOfReactivePower,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util
from vi_api_client import Device, Feature, JsonValue

from . import ViClimateDevicesConfigEntry
from .const import IGNORED_FEATURES, TESTED_DEVICES
from .coordinator import ViClimateDataUpdateCoordinator
from .entity import (
    EntityTemplate,
    ViClimateFeatureEntity,
    async_remove_successor_entries,
    async_setup_dynamic_entities,
    get_entity_feature_name,
    get_template_translation,
)
from .status_messages import (
    HEAT_PUMP_STATE_OPTIONS,
    HEATING_ROD_STAGE_OPTIONS,
    STATUS_MESSAGES_FEATURE,
    StatusMessage,
    get_active_heating_rod_stages,
    get_heat_pump_state,
    get_heat_pump_state_message,
    get_heating_rod_state,
    is_heat_pump,
    parse_status_messages,
)
from .utils import (
    api_value_to_option_key,
    beautify_name,
    get_feature_number_value,
    get_feature_string_value,
    is_feature_boolean_like,
    is_feature_ignored,
    is_sensor_status_companion,
    normalize_sensor_value,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

# Enum states are lowercase keys of the API values (see api_value_to_option_key).
# Sort the values alphabetically.
ACTIVE_PROGRAM_OPTIONS = [
    "comfort",
    "comfort_cooling",
    "comfort_cooling_energy_saving",
    "comfort_energy_saving",
    "comfort_heating",
    "eco",
    "fixed",
    "forced_last_from_schedule",
    "frostprotection",
    "holiday",
    "holiday_at_home",
    "normal",
    "normal_cooling",
    "normal_cooling_energy_saving",
    "normal_energy_saving",
    "normal_heating",
    "reduced",
    "reduced_cooling",
    "reduced_cooling_energy_saving",
    "reduced_energy_saving",
    "reduced_heating",
    "standby",
    "summer_eco",
]

# Sort the values alphabetically.
NOISE_REDUCTION_OPTIONS = [
    "max_reduced",
    "not_reduced",
    "slightly_reduced",
]

# The valve switches between heating/cooling, the integrated bypass/defrost
# buffer, and domestic hot water; "climatCircuitTwoDefrost" is the buffer port,
# not a second heating circuit. The API spells some positions "climat..."
# without the trailing "e".
# Sort the values alphabetically.
VALVE_POSITION_OPTIONS = [
    "climat_circuit_one_and_two",
    "climat_circuit_two_defrost",
    "climate_circuit_one",
    "domestic_hot_water",
]

# Battery states of energy storage systems such as the Vitocharge. The API
# reports camelCase values such as "safetyCheck" and "shutDown".
# Sort the values alphabetically.
BATTERY_OPERATION_STATE_OPTIONS = [
    "charge",
    "discharge",
    "initialization",
    "off",
    "precharge",
    "ready",
    "safety_check",
    "shut_down",
    "standby",
]

# Sort the values alphabetically.
PV_STATUS_OPTIONS = [
    "production",
    "ready",
]

# Why the ventilation runs at its current level. The API reports camelCase
# values such as "sensorOverride" and "forcedLevelFour".
# Sort the values alphabetically.
VENTILATION_REASON_OPTIONS = [
    "forced_level_four",
    "permanent",
    "schedule",
    "sensor_driven",
    "sensor_override",
    "silent",
    "standby",
]

# Bypass modes of ventilation units; the device reports a flag per mode.
# Sort the values alphabetically.
BYPASS_MODE_OPTIONS = [
    "automatic",
    "open",
]

# Fixed ventilation levels, slowest first.
VENTILATION_LEVEL_OPTIONS = [
    "level_one",
    "level_two",
    "level_three",
    "level_four",
]

# Placeholders the API reports instead of a state; they show as unknown.
ENUM_PLACEHOLDER_VALUES = frozenset({"nothing", "unknown"})


@dataclasses.dataclass(frozen=True, kw_only=True)
class ViClimateStatusSensorEntityDescription(SensorEntityDescription):
    """Describe a sensor derived from the active status messages."""

    value_fn: Callable[[list[StatusMessage]], str | None]
    attributes_fn: Callable[[list[StatusMessage], tzinfo], dict[str, JsonValue]]


def _heat_pump_state_attributes(
    messages: list[StatusMessage], time_zone: tzinfo
) -> dict[str, JsonValue]:
    """Return the code behind the state and every active status message.

    The active messages include unmapped codes.
    """
    state_message = get_heat_pump_state_message(messages)
    return {
        "state_code": state_message.code if state_message else None,
        "active_codes": [message.as_attribute(time_zone) for message in messages],
    }


def _active_stages_attributes(
    messages: list[StatusMessage], _time_zone: tzinfo
) -> dict[str, JsonValue]:
    """Return the running heating rod stages to expose non-cumulative switching."""
    active_stages: list[JsonValue] = [*get_active_heating_rod_stages(messages)]
    return {"active_stages": active_stages}


# Heat pump sensors derived from the active status messages. Their keys extend
# the feature name because several entities share one feature.
STATUS_SENSOR_TYPES: tuple[ViClimateStatusSensorEntityDescription, ...] = (
    ViClimateStatusSensorEntityDescription(
        key=f"{STATUS_MESSAGES_FEATURE}.heatPumpState",
        translation_key="heat_pump_state",
        device_class=SensorDeviceClass.ENUM,
        options=HEAT_PUMP_STATE_OPTIONS,
        value_fn=get_heat_pump_state,
        attributes_fn=_heat_pump_state_attributes,
    ),
    ViClimateStatusSensorEntityDescription(
        key=f"{STATUS_MESSAGES_FEATURE}.heatingRodStage",
        translation_key="heating_rod_stage",
        device_class=SensorDeviceClass.ENUM,
        options=HEATING_ROD_STAGE_OPTIONS,
        value_fn=get_heating_rod_state,
        attributes_fn=_active_stages_attributes,
    ),
)

# The API reports clock times of these features in hours and minutes; they
# are a time of day, not a duration.
AUTO_DISCOVERED_CLOCK_TIME_FEATURES = frozenset(
    {
        "heating.dhw.hygiene.trigger.startHour",
        "heating.dhw.hygiene.trigger.startMinute",
    }
)

# Home Assistant device class, unit, and whether the value is a measurement,
# by API unit. Energy and gas values are counters, not measurements.
AUTO_DISCOVERED_UNITS: dict[str, tuple[SensorDeviceClass | None, str, bool]] = {
    "ampere": (SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE, True),
    "bar": (SensorDeviceClass.PRESSURE, UnitOfPressure.BAR, True),
    "celsius": (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, True),
    "cubicMeter": (SensorDeviceClass.GAS, UnitOfVolume.CUBIC_METERS, False),
    "cubicMeter/hour": (
        SensorDeviceClass.VOLUME_FLOW_RATE,
        UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        True,
    ),
    "day": (SensorDeviceClass.DURATION, UnitOfTime.DAYS, True),
    "hour": (SensorDeviceClass.DURATION, UnitOfTime.HOURS, True),
    "hours": (SensorDeviceClass.DURATION, UnitOfTime.HOURS, True),
    # A temperature difference: the temperature device class would convert it
    # as an absolute temperature.
    "kelvin": (None, UnitOfTemperature.KELVIN, True),
    "kilowatt": (SensorDeviceClass.POWER, UnitOfPower.KILO_WATT, True),
    "kilowattHour": (SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR, False),
    "liter/hour": (
        SensorDeviceClass.VOLUME_FLOW_RATE,
        UnitOfVolumeFlowRate.LITERS_PER_HOUR,
        True,
    ),
    "meter": (SensorDeviceClass.DISTANCE, UnitOfLength.METERS, True),
    "milliAmpere": (
        SensorDeviceClass.CURRENT,
        UnitOfElectricCurrent.MILLIAMPERE,
        True,
    ),
    "minute": (SensorDeviceClass.DURATION, UnitOfTime.MINUTES, True),
    "minutes": (SensorDeviceClass.DURATION, UnitOfTime.MINUTES, True),
    "percent": (None, UnitOfRatio.PERCENTAGE, True),
    "rotationPerMinute": (None, REVOLUTIONS_PER_MINUTE, True),
    "second": (SensorDeviceClass.DURATION, UnitOfTime.SECONDS, True),
    "seconds": (SensorDeviceClass.DURATION, UnitOfTime.SECONDS, True),
    "volt": (SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT, True),
    "volumetricFlow": (
        SensorDeviceClass.VOLUME_FLOW_RATE,
        UnitOfVolumeFlowRate.LITERS_PER_HOUR,
        True,
    ),
    "watt": (SensorDeviceClass.POWER, UnitOfPower.WATT, True),
    "wattHour": (SensorDeviceClass.ENERGY, UnitOfEnergy.WATT_HOUR, False),
}

# Particulate matter device classes by the size suffix of the feature name.
AUTO_DISCOVERED_PARTICULATE_MATTER_CLASSES = {
    "pm1": SensorDeviceClass.PM1,
    "pm2d5": SensorDeviceClass.PM25,
    "pm4": SensorDeviceClass.PM4,
    "pm10": SensorDeviceClass.PM10,
}

# Device classes that stay diagnostic: they describe the device, not the
# heating or ventilation process.
AUTO_DISCOVERED_DIAGNOSTIC_DEVICE_CLASSES = frozenset(
    {SensorDeviceClass.DISTANCE, SensorDeviceClass.DURATION}
)

# Templates with regex patterns for dynamic feature names
SENSOR_TEMPLATES: tuple[EntityTemplate[SensorEntityDescription], ...] = (
    # Heating Circuits Active Program
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.operating\.programs\.active$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="heating_circuit_active_program",
            device_class=SensorDeviceClass.ENUM,
            options=ACTIVE_PROGRAM_OPTIONS,
        ),
    ),
    # Heating Circuits Supply Temperature
    EntityTemplate(
        pattern=re.compile(r"^heating\.circuits\.(\d+)\.sensors\.temperature\.supply$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="heating_circuit_supply_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
        ),
    ),
    # Burners Modulation
    EntityTemplate(
        pattern=re.compile(r"^heating\.burners\.(\d+)\.modulation$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="burner_modulation",
            native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
        ),
    ),
    # Burners Statistics
    EntityTemplate(
        pattern=re.compile(r"^heating\.burners\.(\d+)\.statistics\.starts$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="burner_starts",
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(r"^heating\.burners\.(\d+)\.statistics\.hours$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="burner_hours",
            native_unit_of_measurement="h",
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressors Statistics
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.statistics\.hours$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours",  # Generic key
            native_unit_of_measurement="h",
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.statistics\.starts$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_starts",  # Generic key
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Phase
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.phase$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_phase",
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Pressure Inlet
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.sensors\.pressure\.inlet$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_inlet_pressure",
            native_unit_of_measurement=UnitOfPressure.BAR,
            device_class=SensorDeviceClass.PRESSURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Temperature - Inlet
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.sensors\.temperature\.inlet$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_inlet_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Temperature - Motor Chamber
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.sensors\.temperature\.motorChamber$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_motor_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Temperature - Oil
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.sensors\.temperature\.oil$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_oil_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Temperature - Outlet
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.sensors\.temperature\.outlet$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_outlet_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Speed - Current
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.speed\.current$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_speed_current",
            native_unit_of_measurement="rps",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor Speed - Setpoint
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.speed\.setpoint$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_speed_setpoint",
            native_unit_of_measurement="rps",
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor modulation: share of its maximum power, like the burner
    # modulation
    EntityTemplate(
        pattern=re.compile(r"^heating\.compressors\.(\d+)\.sensors\.power$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_modulation",
            native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
        ),
    ),
    # Compressor Overheat Temperature
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.sensors\.temperature\.overheat$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_overheat_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Compressor operating hours per load class, from lowest to highest load
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.statistics\.load\.hoursLoadClassOne$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours_load_class_1",
            native_unit_of_measurement=UnitOfTime.HOURS,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.statistics\.load\.hoursLoadClassTwo$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours_load_class_2",
            native_unit_of_measurement=UnitOfTime.HOURS,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.statistics\.load\.hoursLoadClassThree$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours_load_class_3",
            native_unit_of_measurement=UnitOfTime.HOURS,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.statistics\.load\.hoursLoadClassFour$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours_load_class_4",
            native_unit_of_measurement=UnitOfTime.HOURS,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.compressors\.(\d+)\.statistics\.load\.hoursLoadClassFive$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="compressor_hours_load_class_5",
            native_unit_of_measurement=UnitOfTime.HOURS,
            device_class=SensorDeviceClass.DURATION,
            state_class=SensorStateClass.TOTAL_INCREASING,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Fans (primary circuit)
    EntityTemplate(
        pattern=re.compile(r"^heating\.primaryCircuit\.fans\.(\d+)\.current$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="fan_speed",
            native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Economizer Temperature
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.economizers\.(\d+)\.sensors\.temperature\.liquid$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="economizer_liquid_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Evaporator Temperatures
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.evaporators\.(\d+)\.sensors\.temperature\.liquid$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="evaporator_liquid_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.evaporators\.(\d+)\.sensors\.temperature\.overheat$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="evaporator_overheat_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Condensor Liquid Temperature
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.condensors\.(\d+)\.sensors\.temperature\.liquid$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="condensor_liquid_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Electronic expansion valve opening; the API reports the target opening,
    # which the Viessmann display shows as the opening width.
    EntityTemplate(
        pattern=re.compile(r"^heating\.sensors\.valve\.(\d+)\.expansion\.target$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="expansion_valve_opening",
            native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Inverter Power Output
    EntityTemplate(
        pattern=re.compile(r"^heating\.inverters\.(\d+)\.sensors\.power\.output$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="inverter_power",
            native_unit_of_measurement=UnitOfPower.WATT,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Inverter Current
    EntityTemplate(
        pattern=re.compile(r"^heating\.inverters\.(\d+)\.sensors\.power\.current$"),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="inverter_current",
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            device_class=SensorDeviceClass.CURRENT,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
    # Inverter Power Module Temperature
    EntityTemplate(
        pattern=re.compile(
            r"^heating\.inverters\.(\d+)\.sensors\.temperature\.powerModule$"
        ),
        description=SensorEntityDescription(
            key="placeholder",
            translation_key="inverter_temperature",
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
    ),
)


SENSOR_TYPES: dict[str, SensorEntityDescription] = {
    # Energy storage systems such as the Vitocharge: battery, grid, and PV.
    "ess.stateOfCharge": SensorEntityDescription(
        key="ess.stateOfCharge",
        translation_key="battery_state_of_charge",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ess.power": SensorEntityDescription(
        key="ess.power",
        translation_key="battery_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ess.sensors.temperature.ambient": SensorEntityDescription(
        key="ess.sensors.temperature.ambient",
        translation_key="battery_ambient_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ess.transfer.charge.cumulated.lifeCycle": SensorEntityDescription(
        key="ess.transfer.charge.cumulated.lifeCycle",
        translation_key="battery_charge_total",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "ess.transfer.discharge.cumulated.lifeCycle": SensorEntityDescription(
        key="ess.transfer.discharge.cumulated.lifeCycle",
        translation_key="battery_discharge_total",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "pcc.transfer.consumption.total": SensorEntityDescription(
        key="pcc.transfer.consumption.total",
        translation_key="grid_import_total",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "pcc.transfer.feedIn.total": SensorEntityDescription(
        key="pcc.transfer.feedIn.total",
        translation_key="grid_export_total",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "pcc.transfer.power.exchange": SensorEntityDescription(
        key="pcc.transfer.power.exchange",
        translation_key="grid_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Usable battery capacity the system reports as its average.
    "ess.battery.usedAverage.averageUsableSystemEnergy": SensorEntityDescription(
        key="ess.battery.usedAverage.averageUsableSystemEnergy",
        translation_key="battery_usable_energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ess.inverter.ac.power.activePower": SensorEntityDescription(
        key="ess.inverter.ac.power.activePower",
        translation_key="ess_inverter_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # The API reports reactive power in watts; its unit is volt-ampere reactive.
    "ess.inverter.ac.power.reactivePower": SensorEntityDescription(
        key="ess.inverter.ac.power.reactivePower",
        translation_key="ess_inverter_reactive_power",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ess.operationState": SensorEntityDescription(
        key="ess.operationState",
        translation_key="battery_operation_state",
        device_class=SensorDeviceClass.ENUM,
        options=BATTERY_OPERATION_STATE_OPTIONS,
    ),
    # Battery and PV energy of the current day and year. They reset, so they
    # count up like the gas consumption of the same periods.
    "ess.transfer.charge.cumulated.currentDay": SensorEntityDescription(
        key="ess.transfer.charge.cumulated.currentDay",
        translation_key="battery_charge_current_day",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "ess.transfer.charge.cumulated.currentYear": SensorEntityDescription(
        key="ess.transfer.charge.cumulated.currentYear",
        translation_key="battery_charge_current_year",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "ess.transfer.discharge.cumulated.currentDay": SensorEntityDescription(
        key="ess.transfer.discharge.cumulated.currentDay",
        translation_key="battery_discharge_current_day",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "ess.transfer.discharge.cumulated.currentYear": SensorEntityDescription(
        key="ess.transfer.discharge.cumulated.currentYear",
        translation_key="battery_discharge_current_year",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "photovoltaic.production.cumulated.currentDay": SensorEntityDescription(
        key="photovoltaic.production.cumulated.currentDay",
        translation_key="pv_production_current_day",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "photovoltaic.production.cumulated.currentYear": SensorEntityDescription(
        key="photovoltaic.production.cumulated.currentYear",
        translation_key="pv_production_current_year",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Grid connection point per phase
    "pcc.ac.active.current.total": SensorEntityDescription(
        key="pcc.ac.active.current.total",
        translation_key="grid_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.current.phaseOne": SensorEntityDescription(
        key="pcc.ac.active.current.phaseOne",
        translation_key="grid_current_phase_1",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.current.phaseTwo": SensorEntityDescription(
        key="pcc.ac.active.current.phaseTwo",
        translation_key="grid_current_phase_2",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.current.phaseThree": SensorEntityDescription(
        key="pcc.ac.active.current.phaseThree",
        translation_key="grid_current_phase_3",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.power.phaseOne": SensorEntityDescription(
        key="pcc.ac.active.power.phaseOne",
        translation_key="grid_power_phase_1",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.power.phaseTwo": SensorEntityDescription(
        key="pcc.ac.active.power.phaseTwo",
        translation_key="grid_power_phase_2",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.active.power.phaseThree": SensorEntityDescription(
        key="pcc.ac.active.power.phaseThree",
        translation_key="grid_power_phase_3",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.reactive.power.phaseOne": SensorEntityDescription(
        key="pcc.ac.reactive.power.phaseOne",
        translation_key="grid_reactive_power_phase_1",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.reactive.power.phaseTwo": SensorEntityDescription(
        key="pcc.ac.reactive.power.phaseTwo",
        translation_key="grid_reactive_power_phase_2",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "pcc.ac.reactive.power.phaseThree": SensorEntityDescription(
        key="pcc.ac.reactive.power.phaseThree",
        translation_key="grid_reactive_power_phase_3",
        native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
        device_class=SensorDeviceClass.REACTIVE_POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Whether the PV system produces; its value is a state, not a sensor
    # connection.
    "photovoltaic.status.status": SensorEntityDescription(
        key="photovoltaic.status.status",
        translation_key="pv_status",
        device_class=SensorDeviceClass.ENUM,
        options=PV_STATUS_OPTIONS,
    ),
    "photovoltaic.production.cumulated.lifeCycle": SensorEntityDescription(
        key="photovoltaic.production.cumulated.lifeCycle",
        translation_key="pv_production_total",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "photovoltaic.production.current": SensorEntityDescription(
        key="photovoltaic.production.current",
        translation_key="pv_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Boiler Common Supply Temperature
    "heating.boiler.sensors.temperature.commonSupply": SensorEntityDescription(
        key="heating.boiler.sensors.temperature.commonSupply",
        translation_key="common_supply_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Boiler Target Temperature, the setpoint the burner heats the boiler to
    "heating.boiler.temperature": SensorEntityDescription(
        key="heating.boiler.temperature",
        translation_key="boiler_target_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Boiler Main Temperature
    "heating.boiler.sensors.temperature.main": SensorEntityDescription(
        key="heating.boiler.sensors.temperature.main",
        translation_key="boiler_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Temperature - Bottom
    "heating.bufferCylinder.sensors.temperature.bottom": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.bottom",
        translation_key="buffer_bottom_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Main Temperature
    "heating.bufferCylinder.sensors.temperature.main": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.main",
        translation_key="buffer_cylinder_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Temperature - Mid Bottom
    "heating.bufferCylinder.sensors.temperature.midBottom": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.midBottom",
        translation_key="buffer_mid_bottom_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Temperature - Middle
    "heating.bufferCylinder.sensors.temperature.middle": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.middle",
        translation_key="buffer_middle_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Temperature - Mid Top
    "heating.bufferCylinder.sensors.temperature.midTop": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.midTop",
        translation_key="buffer_mid_top_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Buffer Cylinder Temperature - Top
    "heating.bufferCylinder.sensors.temperature.top": SensorEntityDescription(
        key="heating.bufferCylinder.sensors.temperature.top",
        translation_key="buffer_top_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # DHW Charging (Today)
    "heating.dhw.sensors.temperature.hotWaterStorage": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorage",
        translation_key="dhw_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # DHW Storage Temperature - Bottom
    "heating.dhw.sensors.temperature.hotWaterStorageBottom": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorageBottom",
        translation_key="dhw_storage_bottom_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # DHW Storage Temperature - Top
    "heating.dhw.sensors.temperature.hotWaterStorageTop": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorageTop",
        translation_key="dhw_storage_top_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # DHW cylinder layers; they read the dhwCylinder successors.
    "heating.dhw.sensors.temperature.hotWaterStorage.top": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorage.top",
        translation_key="dhw_storage_top_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "heating.dhw.sensors.temperature.hotWaterStorage.middle": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorage.middle",
        translation_key="dhw_storage_middle_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "heating.dhw.sensors.temperature.hotWaterStorage.bottom": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.hotWaterStorage.bottom",
        translation_key="dhw_storage_bottom_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Anode current of the DHW cylinder's corrosion protection.
    "heating.dhw.sensors.dhwCylinder.rustSurveillance.anode": SensorEntityDescription(
        key="heating.dhw.sensors.dhwCylinder.rustSurveillance.anode",
        translation_key="dhw_anode_current",
        native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Minimum comfort temperature of domestic hot water; reads the successor.
    "heating.configuration.dhw.temperature.minimumComfort": SensorEntityDescription(
        key="heating.configuration.dhw.temperature.minimumComfort",
        translation_key="dhw_minimum_comfort_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # DHW Outlet Temperature
    "heating.dhw.sensors.temperature.outlet": SensorEntityDescription(
        key="heating.dhw.sensors.temperature.outlet",
        translation_key="dhw_outlet_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Current Heat Production
    "heating.heat.production.current": SensorEntityDescription(
        key="heating.heat.production.current",
        translation_key="heat_production_current",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Production Summary DHW (Current Day).
    "heating.heat.production.summary.dhw.currentDay": SensorEntityDescription(
        key="heating.heat.production.summary.dhw.currentDay",
        translation_key="production_dhw_current_day",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Production Summary DHW (Current Year).
    "heating.heat.production.summary.dhw.currentYear": SensorEntityDescription(
        key="heating.heat.production.summary.dhw.currentYear",
        translation_key="production_dhw_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Production Summary Heating (Current Day).
    "heating.heat.production.summary.heating.currentDay": SensorEntityDescription(
        key="heating.heat.production.summary.heating.currentDay",
        translation_key="production_heating_current_day",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Production Summary Heating (Current Year).
    "heating.heat.production.summary.heating.currentYear": SensorEntityDescription(
        key="heating.heat.production.summary.heating.currentYear",
        translation_key="production_heating_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Production Summary Cooling (Current Day).
    "heating.heat.production.summary.cooling.currentDay": SensorEntityDescription(
        key="heating.heat.production.summary.cooling.currentDay",
        translation_key="production_cooling_current_day",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Production Summary Cooling (Current Year).
    "heating.heat.production.summary.cooling.currentYear": SensorEntityDescription(
        key="heating.heat.production.summary.cooling.currentYear",
        translation_key="production_cooling_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Current Power Consumption
    "heating.power.consumption.current": SensorEntityDescription(
        key="heating.power.consumption.current",
        translation_key="power_consumption_current",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Realtime Consumption DHW (Current Day).
    "heating.power.consumption.dhw.currentDay": SensorEntityDescription(
        key="heating.power.consumption.dhw.currentDay",
        translation_key="consumption_dhw_current_day",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Realtime Consumption DHW (Current Year).
    "heating.power.consumption.dhw.currentYear": SensorEntityDescription(
        key="heating.power.consumption.dhw.currentYear",
        translation_key="consumption_dhw_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Gas consumption of boilers, reset each day or year.
    "heating.gas.consumption.summary.heating.currentDay": SensorEntityDescription(
        key="heating.gas.consumption.summary.heating.currentDay",
        translation_key="gas_consumption_heating_current_day",
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "heating.gas.consumption.summary.heating.currentYear": SensorEntityDescription(
        key="heating.gas.consumption.summary.heating.currentYear",
        translation_key="gas_consumption_heating_current_year",
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "heating.gas.consumption.summary.dhw.currentDay": SensorEntityDescription(
        key="heating.gas.consumption.summary.dhw.currentDay",
        translation_key="gas_consumption_dhw_current_day",
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    "heating.gas.consumption.summary.dhw.currentYear": SensorEntityDescription(
        key="heating.gas.consumption.summary.dhw.currentYear",
        translation_key="gas_consumption_dhw_current_year",
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        device_class=SensorDeviceClass.GAS,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Realtime Consumption Heating (Current Day).
    "heating.power.consumption.heating.currentDay": SensorEntityDescription(
        key="heating.power.consumption.heating.currentDay",
        translation_key="consumption_heating_current_day",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Realtime Consumption Heating (Current Year).
    "heating.power.consumption.heating.currentYear": SensorEntityDescription(
        key="heating.power.consumption.heating.currentYear",
        translation_key="consumption_heating_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Realtime Consumption Total (Current Year).
    "heating.power.consumption.total.currentYear": SensorEntityDescription(
        key="heating.power.consumption.total.currentYear",
        translation_key="consumption_total_current_year",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Heating Rod Consumption DHW (Current Year).
    "heating.heatingRod.power.consumption.summary.dhw.currentYear": (
        SensorEntityDescription(
            key="heating.heatingRod.power.consumption.summary.dhw.currentYear",
            translation_key="heating_rod_consumption_dhw_current_year",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
        )
    ),
    # Heating Rod Consumption Heating (Current Year).
    "heating.heatingRod.power.consumption.summary.heating.currentYear": (
        SensorEntityDescription(
            key="heating.heatingRod.power.consumption.summary.heating.currentYear",
            translation_key="heating_rod_consumption_heating_current_year",
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            device_class=SensorDeviceClass.ENERGY,
            state_class=SensorStateClass.TOTAL_INCREASING,
        )
    ),
    # Heating Rod (Diagnostic) - Hours
    # Runtime of the main control unit
    "heating.device.mainECU.runtime": SensorEntityDescription(
        key="heating.device.mainECU.runtime",
        translation_key="main_ecu_runtime",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Heating rod runtime per power level
    "heating.heatingRod.runtime.levelOne": SensorEntityDescription(
        key="heating.heatingRod.runtime.levelOne",
        translation_key="heating_rod_runtime_level_1",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "heating.heatingRod.runtime.levelTwo": SensorEntityDescription(
        key="heating.heatingRod.runtime.levelTwo",
        translation_key="heating_rod_runtime_level_2",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "heating.heatingRod.statistics.hours": SensorEntityDescription(
        key="heating.heatingRod.statistics.hours",
        translation_key="heating_rod_hours",
        native_unit_of_measurement="h",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Heating Rod (Diagnostic) - Starts
    "heating.heatingRod.statistics.starts": SensorEntityDescription(
        key="heating.heatingRod.statistics.starts",
        translation_key="heating_rod_starts",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Primary Circuit Return Temperature
    "heating.primaryCircuit.sensors.temperature.return": SensorEntityDescription(
        key="heating.primaryCircuit.sensors.temperature.return",
        translation_key="primary_return_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Primary Circuit Supply Temperature
    "heating.primaryCircuit.sensors.temperature.supply": SensorEntityDescription(
        key="heating.primaryCircuit.sensors.temperature.supply",
        translation_key="primary_supply_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # SCOP DHW
    "heating.scop.dhw": SensorEntityDescription(
        key="heating.scop.dhw",
        translation_key="scop_dhw",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # SCOP Heating
    "heating.scop.heating": SensorEntityDescription(
        key="heating.scop.heating",
        translation_key="scop_heating",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # SCOP Total
    "heating.scop.total": SensorEntityDescription(
        key="heating.scop.total",
        translation_key="scop_total",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Coefficients of performance of legacy heat pumps such as the CU401B.
    "heating.cop.cooling": SensorEntityDescription(
        key="heating.cop.cooling",
        translation_key="cop_cooling",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "heating.cop.dhw": SensorEntityDescription(
        key="heating.cop.dhw",
        translation_key="cop_dhw",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "heating.cop.heating": SensorEntityDescription(
        key="heating.cop.heating",
        translation_key="cop_heating",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "heating.cop.total": SensorEntityDescription(
        key="heating.cop.total",
        translation_key="cop_total",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Discharge pressure of the refrigerant circuit of legacy heat pumps.
    "heating.sensors.pressure.hotGas": SensorEntityDescription(
        key="heating.sensors.pressure.hotGas",
        translation_key="compressor_outlet_pressure",
        native_unit_of_measurement=UnitOfPressure.BAR,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Secondary Circuit Return Temperature
    "heating.secondaryCircuit.sensors.temperature.return": SensorEntityDescription(
        key="heating.secondaryCircuit.sensors.temperature.return",
        translation_key="secondary_return_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Secondary Circuit Supply Temperature
    "heating.secondaryCircuit.sensors.temperature.supply": SensorEntityDescription(
        key="heating.secondaryCircuit.sensors.temperature.supply",
        translation_key="secondary_supply_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Outside Humidity
    "heating.sensors.humidity.outside": SensorEntityDescription(
        key="heating.sensors.humidity.outside",
        translation_key="outside_humidity",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Supply Pressure
    "heating.sensors.pressure.supply": SensorEntityDescription(
        key="heating.sensors.pressure.supply",
        translation_key="supply_pressure",
        native_unit_of_measurement=UnitOfPressure.BAR,
        device_class=SensorDeviceClass.PRESSURE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Outside Temperature
    "heating.sensors.temperature.outside": SensorEntityDescription(
        key="heating.sensors.temperature.outside",
        translation_key="outside_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Outside temperature of system controllers such as the Vitocal 200-A,
    # which do not report heating.sensors.temperature.outside.
    "system.temperature.outside": SensorEntityDescription(
        key="system.temperature.outside",
        translation_key="outside_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Hydraulic separator temperature of boilers.
    "heating.sensors.temperature.hydraulicSeparator": SensorEntityDescription(
        key="heating.sensors.temperature.hydraulicSeparator",
        translation_key="hydraulic_separator_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Return Temperature (Generic)
    "heating.sensors.temperature.return": SensorEntityDescription(
        key="heating.sensors.temperature.return",
        translation_key="return_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Volumetric Flow (Allengra)
    "heating.sensors.volumetricFlow.allengra": SensorEntityDescription(
        key="heating.sensors.volumetricFlow.allengra",
        translation_key="volumetric_flow",
        native_unit_of_measurement=UnitOfVolumeFlowRate.LITERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Solar Collector Temperature
    "heating.solar.sensors.temperature.collector": SensorEntityDescription(
        key="heating.solar.sensors.temperature.collector",
        translation_key="solar_collector_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Solar DHW Temperature
    "heating.solar.sensors.temperature.dhw": SensorEntityDescription(
        key="heating.solar.sensors.temperature.dhw",
        translation_key="solar_dhw_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Solar Power Production Today
    "heating.solar.power.production.day": SensorEntityDescription(
        key="heating.solar.power.production.day",
        translation_key="solar_production_today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Internal Pump (current speed)
    "heating.boiler.pumps.internal.current": SensorEntityDescription(
        key="heating.boiler.pumps.internal.current",
        translation_key="internal_pump",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Outside Temperature Damping Factor (time constant)
    "heating.configuration.temperature.outside.DampingFactor": (
        SensorEntityDescription(
            key="heating.configuration.temperature.outside.DampingFactor",
            translation_key="outside_temperature_damping_factor",
            native_unit_of_measurement=UnitOfTime.MINUTES,
            device_class=SensorDeviceClass.DURATION,
            entity_category=EntityCategory.DIAGNOSTIC,
        )
    ),
    # Noise Reduction (active program)
    "heating.noise.reduction.operating.programs.active": SensorEntityDescription(
        key="heating.noise.reduction.operating.programs.active",
        translation_key="noise_reduction_program",
        device_class=SensorDeviceClass.ENUM,
        options=NOISE_REDUCTION_OPTIONS,
    ),
    # Valves
    "heating.valves.fourThreeWay.position": SensorEntityDescription(
        key="heating.valves.fourThreeWay.position",
        translation_key="valve_position",
        device_class=SensorDeviceClass.ENUM,
        options=VALVE_POSITION_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Primary circuit pump speed of brine heat pumps
    "heating.primaryCircuit.sensors.rotation": SensorEntityDescription(
        key="heating.primaryCircuit.sensors.rotation",
        translation_key="primary_pump_speed",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Ventilation supply fan
    "ventilation.fan.supply.current": SensorEntityDescription(
        key="ventilation.fan.supply.current",
        translation_key="supply_fan_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.fan.supply.runtime": SensorEntityDescription(
        key="ventilation.fan.supply.runtime",
        translation_key="supply_fan_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.fan.supply.target": SensorEntityDescription(
        key="ventilation.fan.supply.target",
        translation_key="supply_fan_target_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Ventilation exhaust fan
    "ventilation.fan.exhaust.current": SensorEntityDescription(
        key="ventilation.fan.exhaust.current",
        translation_key="exhaust_fan_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.fan.exhaust.runtime": SensorEntityDescription(
        key="ventilation.fan.exhaust.runtime",
        translation_key="exhaust_fan_runtime",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.fan.exhaust.target": SensorEntityDescription(
        key="ventilation.fan.exhaust.target",
        translation_key="exhaust_fan_target_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Ventilation filter maintenance. The operating hours restart at zero after
    # a filter change.
    "ventilation.filter.pollution.blocked": SensorEntityDescription(
        key="ventilation.filter.pollution.blocked",
        translation_key="filter_pollution",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.filter.runtime.operatingHours": SensorEntityDescription(
        key="ventilation.filter.runtime.operatingHours",
        translation_key="filter_operating_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.filter.runtime.overdueHours": SensorEntityDescription(
        key="ventilation.filter.runtime.overdueHours",
        translation_key="filter_overdue_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "ventilation.filter.runtime.remainingHours": SensorEntityDescription(
        key="ventilation.filter.runtime.remainingHours",
        translation_key="filter_remaining_hours",
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Why the ventilation runs at its current level, such as a schedule or a
    # sensor.
    "ventilation.operating.state.reason": SensorEntityDescription(
        key="ventilation.operating.state.reason",
        translation_key="ventilation_reason",
        device_class=SensorDeviceClass.ENUM,
        options=VENTILATION_REASON_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # The level the ventilation runs at, also on devices without a fan entity.
    "ventilation.operating.state.level": SensorEntityDescription(
        key="ventilation.operating.state.level",
        translation_key="ventilation_level",
        device_class=SensorDeviceClass.ENUM,
        options=VENTILATION_LEVEL_OPTIONS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Ventilation air quality
    "ventilation.sensors.airBorneDust.pm1": SensorEntityDescription(
        key="ventilation.sensors.airBorneDust.pm1",
        translation_key="pm1",
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        device_class=SensorDeviceClass.PM1,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.airBorneDust.pm10": SensorEntityDescription(
        key="ventilation.sensors.airBorneDust.pm10",
        translation_key="pm10",
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        device_class=SensorDeviceClass.PM10,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.airBorneDust.pm2d5": SensorEntityDescription(
        key="ventilation.sensors.airBorneDust.pm2d5",
        translation_key="pm25",
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        device_class=SensorDeviceClass.PM25,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.airBorneDust.pm4": SensorEntityDescription(
        key="ventilation.sensors.airBorneDust.pm4",
        translation_key="pm4",
        native_unit_of_measurement=UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
        device_class=SensorDeviceClass.PM4,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Unitless indices of the device itself, not a standardized air quality
    # index or a VOC concentration, so they carry no device class.
    "ventilation.sensors.airQuality": SensorEntityDescription(
        key="ventilation.sensors.airQuality",
        translation_key="air_quality_index",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.volatileOrganicCompounds": SensorEntityDescription(
        key="ventilation.sensors.volatileOrganicCompounds",
        translation_key="voc_index",
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Air streams of ventilation units with heat recovery: outdoor air comes
    # in, supply air goes to the rooms, extract air leaves them, and exhaust air
    # goes out.
    "ventilation.sensors.humidity.exhaust": SensorEntityDescription(
        key="ventilation.sensors.humidity.exhaust",
        translation_key="exhaust_air_humidity",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.humidity.extract": SensorEntityDescription(
        key="ventilation.sensors.humidity.extract",
        translation_key="extract_air_humidity",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.humidity.outdoor": SensorEntityDescription(
        key="ventilation.sensors.humidity.outdoor",
        translation_key="outdoor_air_humidity",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.humidity.supply": SensorEntityDescription(
        key="ventilation.sensors.humidity.supply",
        translation_key="supply_air_humidity",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.temperature.exhaust": SensorEntityDescription(
        key="ventilation.sensors.temperature.exhaust",
        translation_key="exhaust_air_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.temperature.extract": SensorEntityDescription(
        key="ventilation.sensors.temperature.extract",
        translation_key="extract_air_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.temperature.outside": SensorEntityDescription(
        key="ventilation.sensors.temperature.outside",
        translation_key="outdoor_air_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.sensors.temperature.supply": SensorEntityDescription(
        key="ventilation.sensors.temperature.supply",
        translation_key="supply_air_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # Heat recovery, bypass, and air volume flows of ventilation units
    "ventilation.heating.recovery": SensorEntityDescription(
        key="ventilation.heating.recovery",
        translation_key="heat_recovery",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.bypass.position": SensorEntityDescription(
        key="ventilation.bypass.position",
        translation_key="bypass_position",
        native_unit_of_measurement=UnitOfRatio.PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.bypass.operating.modes.active": SensorEntityDescription(
        key="ventilation.bypass.operating.modes.active",
        translation_key="bypass_mode",
        device_class=SensorDeviceClass.ENUM,
        options=BYPASS_MODE_OPTIONS,
    ),
    "ventilation.volumeFlow.current.input": SensorEntityDescription(
        key="ventilation.volumeFlow.current.input",
        translation_key="supply_air_volume_flow",
        native_unit_of_measurement=UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "ventilation.volumeFlow.current.output": SensorEntityDescription(
        key="ventilation.volumeFlow.current.output",
        translation_key="extract_air_volume_flow",
        native_unit_of_measurement=UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR,
        device_class=SensorDeviceClass.VOLUME_FLOW_RATE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
}

# Features that other platforms control where the device allows writing. Only
# a device that reports them read-only, such as the CU401B, gets a sensor.
READ_ONLY_SENSOR_TYPES: dict[str, SensorEntityDescription] = {
    "heating.dhw.temperature.hysteresis.switchOffValue": SensorEntityDescription(
        key="heating.dhw.temperature.hysteresis.switchOffValue",
        translation_key="dhw_hysteresis_off",
        native_unit_of_measurement=UnitOfTemperature.KELVIN,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
}

# Read-only features that create no fallback sensor. A writable one is still a
# number. The read-only eco temperature mirrors the normal program
# temperature, which the climate entity and its number already show.
READ_ONLY_FALLBACK_EXCLUSIONS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^heating\.circuits\.\d+\.operating\.programs\.eco\.temperature$"),
)


# PV string readings, named after the string name the device reports.
PV_STRING_PATTERN = re.compile(
    r"^photovoltaic\.string\.(\d+)\.(electricity|power|voltage)$"
)
PV_STRING_DESCRIPTIONS: dict[str, SensorEntityDescription] = {
    "electricity": SensorEntityDescription(
        key="placeholder",
        translation_key="pv_string_current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    "power": SensorEntityDescription(
        key="placeholder",
        translation_key="pv_string_power",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    "voltage": SensorEntityDescription(
        key="placeholder",
        translation_key="pv_string_voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
}


def _get_pv_string_description(
    feature_name: str, device: Device
) -> tuple[SensorEntityDescription, dict[str, str]] | None:
    """Return the description and string name of a PV string reading.

    The device names its strings, for example "A" and "B", and their indices
    can have gaps. Without a reported name, the 1-based index names the string.
    """
    match = PV_STRING_PATTERN.match(feature_name)
    if match is None:
        return None
    index, reading = match.groups()
    name_feature = device.get_feature(f"photovoltaic.string.{index}.name")
    name = get_feature_string_value(name_feature.value) if name_feature else None
    description = dataclasses.replace(PV_STRING_DESCRIPTIONS[reading], key=feature_name)
    return description, {"name": name or str(int(index) + 1)}


def _get_sensor_entity_description(
    feature_name: str, device: Device
) -> tuple[SensorEntityDescription, dict[str, str]] | None:
    """Find a matching entity description for a dynamic feature name.

    Returns:
        tuple: (description, translation_placeholders) or None
    """
    if pv_string := _get_pv_string_description(feature_name, device):
        return pv_string
    for template in SENSOR_TEMPLATES:
        match = template.pattern.match(feature_name)
        if match:
            base_desc = template.description
            translation_key, placeholders = get_template_translation(
                match, str(base_desc.translation_key), device
            )
            new_desc = dataclasses.replace(
                base_desc,
                key=feature_name,
                translation_key=translation_key,
            )
            return new_desc, placeholders
    return None


def _get_auto_discovery_unit(
    feature: Feature,
) -> tuple[SensorDeviceClass | None, str | None, SensorStateClass | None]:
    """Return the device class, unit, and state class for a feature's API unit."""
    if feature.unit is None or feature.name in AUTO_DISCOVERED_CLOCK_TIME_FEATURES:
        return None, None, None
    if feature.unit == "microgrammsPerCubicMeter":
        return (
            AUTO_DISCOVERED_PARTICULATE_MATTER_CLASSES.get(
                feature.name.rsplit(".", 1)[-1]
            ),
            UnitOfDensity.MICROGRAMS_PER_CUBIC_METER,
            SensorStateClass.MEASUREMENT,
        )
    if (mapping := AUTO_DISCOVERED_UNITS.get(feature.unit)) is None:
        return None, None, None
    device_class, native_unit, is_measurement = mapping
    return (
        device_class,
        native_unit,
        SensorStateClass.MEASUREMENT if is_measurement else None,
    )


def _get_auto_discovery_description(feature: Feature) -> SensorEntityDescription:
    """Create a sensor description based on feature unit/type."""
    device_class, native_unit, state_class = _get_auto_discovery_unit(feature)

    # Fallback for generic numbers
    if (
        device_class is None
        and state_class is None
        and get_feature_number_value(feature.value) is not None
    ):
        state_class = SensorStateClass.MEASUREMENT

    return SensorEntityDescription(
        key=feature.name,
        name=beautify_name(feature.name),
        native_unit_of_measurement=native_unit,
        device_class=device_class,
        state_class=state_class,
        entity_category=(
            EntityCategory.DIAGNOSTIC
            if device_class is None
            or device_class in AUTO_DISCOVERED_DIAGNOSTIC_DEVICE_CLASSES
            else None
        ),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ViClimateDevicesConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Viessmann Climate Devices sensor based on a config entry."""
    coordinator = entry.runtime_data
    async_remove_successor_entries(hass, entry, coordinator, Platform.SENSOR)
    async_setup_dynamic_entities(
        hass,
        entry,
        coordinator,
        async_add_entities,
        lambda: _discover_realtime_sensors(coordinator),
        superseded_domains=(Platform.NUMBER,),
    )


def _discover_realtime_sensors(
    coordinator: ViClimateDataUpdateCoordinator,
) -> list[ViClimateSensor | ViClimateStatusSensor]:
    """Discover and return realtime sensor entities."""
    entities: list[ViClimateSensor | ViClimateStatusSensor] = []
    for map_key, device in coordinator.data.items():
        feature_names = {feature.name for feature in device.features}
        # Iterate over FLATTENED features
        for feature in device.features:
            # Skip ignored features early
            if is_feature_ignored(feature.name, IGNORED_FEATURES):
                continue

            if feature.name == STATUS_MESSAGES_FEATURE:
                if is_heat_pump(device):
                    entities.extend(
                        ViClimateStatusSensor(
                            coordinator, map_key, feature.name, description
                        )
                        for description in STATUS_SENSOR_TYPES
                    )
                continue

            entity_feature_name = get_entity_feature_name(device, feature.name)
            if entity_feature_name is None:
                continue

            # 1. Defined Entities (High Quality)
            if entity_feature_name in SENSOR_TYPES:
                description = SENSOR_TYPES[entity_feature_name]
                entities.append(
                    ViClimateSensor(
                        coordinator, map_key, entity_feature_name, description
                    )
                )
                continue

            if match_result := _get_sensor_entity_description(feature.name, device):
                description, placeholders = match_result
                entities.append(
                    ViClimateSensor(
                        coordinator,
                        map_key,
                        feature.name,
                        description,
                        translation_placeholders=placeholders,
                    )
                )
                continue

            if not feature.is_writable and (
                read_only_description := READ_ONLY_SENSOR_TYPES.get(feature.name)
            ):
                entities.append(
                    ViClimateSensor(
                        coordinator, map_key, feature.name, read_only_description
                    )
                )
                continue

            # 2. Automatic Discovery (Fallback)
            if is_sensor_status_companion(feature, feature_names):
                continue
            # If not writable (Sensors) and not boolean-like
            # (Binary Sensor platform handles all boolean-like values)
            if (
                not feature.is_writable
                and not is_feature_boolean_like(feature.value)
                and not is_feature_ignored(feature.name, READ_ONLY_FALLBACK_EXCLUSIONS)
            ):
                description = _get_auto_discovery_description(feature)
                # Only disable entities by default for thoroughly tested devices
                is_tested = device.model_id in TESTED_DEVICES
                entities.append(
                    ViClimateSensor(
                        coordinator,
                        map_key,
                        feature.name,
                        description,
                        enabled_default=not is_tested,
                    )
                )
    return entities


class ViClimateSensor(ViClimateFeatureEntity, SensorEntity):
    """Representation of a generic Viessmann Climate Devices Sensor."""

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        coordinator: ViClimateDataUpdateCoordinator,
        map_key: str,
        feature_name: str,
        description: SensorEntityDescription,
        translation_placeholders: dict[str, str] | None = None,
        enabled_default: bool = True,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(
            coordinator,
            map_key,
            feature_name,
            description,
            translation_placeholders,
            enabled_default,
        )
        self.entity_description = description
        self._unknown_enum_values: set[str] = set()

    def _expects_numeric_value(self) -> bool:
        """Return whether Home Assistant expects a numeric state for this sensor."""
        desc = self.entity_description
        if desc.device_class in (
            SensorDeviceClass.DATE,
            SensorDeviceClass.ENUM,
            SensorDeviceClass.TIMESTAMP,
        ):
            return False
        return (
            desc.device_class is not None
            or desc.state_class is not None
            or desc.native_unit_of_measurement is not None
        )

    @property
    def native_value(self) -> StateType:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the state of the sensor."""
        feat = self.feature_data
        if not feat:
            return None
        if self.entity_description.device_class is SensorDeviceClass.ENUM:
            return self._get_enum_state(feat)
        if self._expects_numeric_value():
            return get_feature_number_value(feat.value)
        return normalize_sensor_value(feat.value)

    def _get_enum_state(self, feature: Feature) -> str | None:
        """Return the option key for an enum feature, or None if it is unknown.

        Home Assistant rejects enum states outside the declared options, and
        the reported values differ between device generations and firmware.
        An unknown value therefore becomes an unknown state and is logged once
        so the options can be extended.
        """
        api_value = get_feature_string_value(feature.value)
        if api_value is None or api_value in ENUM_PLACEHOLDER_VALUES:
            return None
        option = api_value_to_option_key(api_value)
        if option in (self.entity_description.options or ()):
            return option
        if api_value not in self._unknown_enum_values:
            self._unknown_enum_values.add(api_value)
            _LOGGER.warning(
                "Unknown value %s for %s; reporting the state as unknown",
                api_value,
                feature.name,
            )
        return None

    @property
    def extra_state_attributes(self) -> dict[str, JsonValue]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the name of the feature read and its raw structured value."""
        feat = self.feature_data
        attrs: dict[str, JsonValue] = {
            "viessmann_feature_name": feat.name if feat else self._feature_name
        }
        if feat and isinstance(feat.value, (dict, list)):
            attrs["raw_value"] = feat.value
        return attrs

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return True if entity is available."""
        feat = self.feature_data
        return super().available and feat is not None and feat.is_enabled


class ViClimateStatusSensor(ViClimateFeatureEntity, SensorEntity):
    """Sensor whose state is derived from the active status messages."""

    # The full message list is current-state detail; recording it on every
    # change would bloat the history without adding value.
    _unrecorded_attributes = frozenset({"active_codes"})

    def __init__(
        self,
        coordinator: ViClimateDataUpdateCoordinator,
        map_key: str,
        feature_name: str,
        description: ViClimateStatusSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, map_key, feature_name, description)
        self.entity_description = description
        self._status_description = description

    def _get_messages(self) -> list[StatusMessage] | None:
        """Return the active status messages, or None if they are unreadable."""
        feat = self.feature_data
        if not feat:
            return None
        return parse_status_messages(feat.value)

    @property
    def native_value(self) -> StateType:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the state derived from the active status messages."""
        messages = self._get_messages()
        if messages is None:
            return None
        return self._status_description.value_fn(messages)

    @property
    def extra_state_attributes(self) -> dict[str, JsonValue]:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return the feature name and the status details behind the state."""
        attrs: dict[str, JsonValue] = {"viessmann_feature_name": self._feature_name}
        messages = self._get_messages()
        if messages is not None:
            attrs.update(
                self._status_description.attributes_fn(
                    messages, dt_util.get_default_time_zone()
                )
            )
        return attrs

    @property
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Return True if entity is available."""
        feat = self.feature_data
        return super().available and feat is not None and feat.is_enabled
