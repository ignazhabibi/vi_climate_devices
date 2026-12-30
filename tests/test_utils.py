"""Tests for Viessmann Climate Devices utilities."""

import math

import pytest
from vi_api_client import Feature, FeatureConstraints, FeatureValue

from custom_components.vi_climate_devices.utils import (
    align_value_to_constraints,
    api_value_to_option_key,
    beautify_name,
    get_feature_bool_value,
    get_feature_number_value,
    get_feature_string_options,
    get_feature_string_value,
    get_suggested_precision,
    is_feature_boolean_like,
    is_sensor_status_companion,
    normalize_sensor_value,
)


def test_beautify_name():
    """Test name beautification."""

    # Act & Assert: Verify standard dot-separated conversion.
    assert beautify_name("heating.outside.temperature") == "Outside Temperature"

    # Act & Assert: Verify edge cases (None, Empty string).
    assert beautify_name(None) is None
    assert beautify_name("") == ""

    # Act & Assert: Verify single word input.
    assert beautify_name("simple") == "Simple"

    # Act & Assert: Verify extended cleaning logic (heating.heat, summary, Power).
    assert (
        beautify_name("heating.heat.production.summary.dhw.currentDay")
        == "Production Dhw Current Day"
    )
    assert (
        beautify_name("device.power.consumption.limitation") == "Consumption Limitation"
    )
    assert (
        beautify_name("heating.boiler.sensors.temperature.commonSupply")
        == "Boiler Sensors Temperature Common Supply"
    )
    assert (
        beautify_name("heating.bufferCylinder.sensors.temperature.main")
        == "Buffer Cylinder Sensors Temperature Main"
    )
    assert (
        beautify_name("heating.solar.power.production.day")
        == "Solar Power Production Day"
    )
    assert (
        beautify_name("heating.heatingRod.power.consumption.summary.dhw.currentDay")
        == "Heating Rod Consumption Dhw Current Day"
    )
    assert (
        beautify_name("heating.power.consumption.summary.cooling.currentDay")
        == "Consumption Cooling Current Day"
    )
    assert (
        beautify_name("heating.configuration.pressure.total.maximumPressure")
        == "Total Maximum Pressure"
    )
    assert (
        beautify_name("heating.circuits.0.configuration.summerEco.absolute.threshold")
        == "Circuits 0 Summer Eco Absolute Threshold"
    )


def test_is_feature_boolean_like():
    """Test boolean detection logic."""

    # Act & Assert: Verify Python Booleans.
    assert is_feature_boolean_like(True) is True
    assert is_feature_boolean_like(False) is True

    # Act & Assert: Verify String representations (Case Insensitive).
    # These should all identify as boolean-like.
    assert is_feature_boolean_like("on") is True
    assert is_feature_boolean_like("On") is True
    assert is_feature_boolean_like("ON") is True
    assert is_feature_boolean_like("off") is True
    assert is_feature_boolean_like("OFF") is True
    assert is_feature_boolean_like("true") is True
    assert is_feature_boolean_like("false") is True
    assert is_feature_boolean_like("active") is True
    assert is_feature_boolean_like("inactive") is True
    assert is_feature_boolean_like("1") is True
    assert is_feature_boolean_like("0") is True
    assert is_feature_boolean_like("enabled") is True
    assert is_feature_boolean_like("disabled") is True

    # Act & Assert: Verify Non-Boolean values.
    # These should NOT identify as boolean-like.
    assert is_feature_boolean_like("standby") is False
    assert is_feature_boolean_like("error") is False
    assert is_feature_boolean_like("some_random_string") is False
    assert is_feature_boolean_like(123) is False
    assert is_feature_boolean_like(0) is False
    assert is_feature_boolean_like(1.5) is False
    assert is_feature_boolean_like(None) is False


def test_get_feature_bool_value():
    """Test boolean interpretation logic."""

    # Act & Assert: Verification of various truthy values.
    assert get_feature_bool_value(True) is True
    assert get_feature_bool_value("on") is True
    assert get_feature_bool_value("active") is True
    assert get_feature_bool_value("1") is True
    assert get_feature_bool_value("enabled") is True
    assert get_feature_bool_value(1) is True
    assert get_feature_bool_value(1.0) is True

    # Act & Assert: Verification of various falsy values.
    assert get_feature_bool_value(False) is False
    assert get_feature_bool_value("off") is False
    assert get_feature_bool_value("inactive") is False
    assert get_feature_bool_value("0") is False
    assert get_feature_bool_value("disabled") is False
    assert get_feature_bool_value(0) is False
    assert get_feature_bool_value(0.0) is False

    # Act & Assert: Edge cases.
    assert get_feature_bool_value(None) is None
    assert get_feature_bool_value("standby") is None
    assert get_feature_bool_value("some_random_string") is None


def test_get_feature_number_value_rejects_boolean_and_non_numeric_values():
    """Test numeric feature values preserve numbers without accepting booleans."""
    # Act and Assert: Real JSON numbers remain available to numeric entities.
    assert get_feature_number_value(12) == 12
    assert get_feature_number_value(12.5) == 12.5

    # Act and Assert: Booleans and non-numeric JSON values are not numbers.
    assert get_feature_number_value(True) is None
    assert get_feature_number_value(False) is None
    assert get_feature_number_value("12") is None
    assert get_feature_number_value([12]) is None
    assert get_feature_number_value({"value": 12}) is None


def test_get_feature_string_value_returns_only_plain_strings():
    """Test string feature values without stringifying arbitrary JSON shapes."""
    # Act and Assert: Plain strings pass through unchanged.
    assert get_feature_string_value("heating") == "heating"
    assert get_feature_string_value("") == ""

    # Act and Assert: Non-string shapes never become mode or program names.
    assert get_feature_string_value(None) is None
    assert get_feature_string_value(5) is None
    assert get_feature_string_value(True) is None
    assert get_feature_string_value(["heating"]) is None
    assert get_feature_string_value({"mode": "heating"}) is None


def test_get_feature_string_options_keeps_only_string_entries():
    """Test control options are built from strings without string conversion."""
    # Act and Assert: Missing options yield an empty list.
    assert get_feature_string_options(None) == []

    # Act and Assert: Only plain strings become options, in their original order.
    assert get_feature_string_options((5, "off", True, ["eco"], {"value": "eco"})) == [
        "off"
    ]
    assert get_feature_string_options(("off", "eco")) == ["off", "eco"]


def test_normalize_sensor_value_preserves_scalars_and_rejects_structured_values():
    """Test generic sensor values become valid states with inspectable raw data."""
    # Act and Assert: Scalar API values remain truthful Home Assistant states.
    assert normalize_sensor_value("heating") == "heating"
    assert normalize_sensor_value(12) == 12
    assert normalize_sensor_value(12.5) == 12.5
    assert normalize_sensor_value(None) is None

    # Act and Assert: Boolean and disconnected values are unavailable sensor states.
    assert normalize_sensor_value(True) is None
    assert normalize_sensor_value("Not Connected") is None

    # Act and Assert: Structured API values cannot become fabricated states.
    assert normalize_sensor_value(["a", "b"]) is None
    assert normalize_sensor_value({"state": "heating"}) is None


def test_get_suggested_precision():
    """Test precision detection logic based on step."""

    # Act & Assert: Verify Whole Numbers.
    assert get_suggested_precision(1.0) == 0
    assert get_suggested_precision(1) == 0
    assert get_suggested_precision(2.0) == 0
    assert get_suggested_precision(5.0) == 0

    # Act & Assert: Verify Decimals.
    assert get_suggested_precision(0.5) == 1
    assert get_suggested_precision(0.1) == 1
    assert get_suggested_precision(0.01) == 2
    assert get_suggested_precision(0.25) == 2

    # Act & Assert: Verify Scientific/Edge cases.
    assert get_suggested_precision(0.0001) == 4
    assert get_suggested_precision(1e-06) == 6
    assert get_suggested_precision(1e-07) == 7
    assert get_suggested_precision(2.5e-07) == 8

    # Act & Assert: Edge cases.
    assert get_suggested_precision(None) is None
    assert get_suggested_precision(0.0) == 0
    assert get_suggested_precision(float("nan")) == 0
    assert get_suggested_precision(float("inf")) == 0


@pytest.mark.parametrize(
    ("value", "constraints", "expected"),
    [
        pytest.param(
            54.44444444444444,
            FeatureConstraints(min=10.0, max=60.0, step=0.5),
            54.5,
            id="fahrenheit-to-half-degree-step",
        ),
        pytest.param(
            21.11111111111111,
            FeatureConstraints(min=3.0, max=37.0, step=1.0),
            21.0,
            id="fahrenheit-to-whole-degree-step",
        ),
        pytest.param(
            0.7000000000000001,
            FeatureConstraints(min=0.2, max=3.5, step=0.1),
            0.7,
            id="float-noise-snaps-cleanly",
        ),
        pytest.param(
            4.7,
            FeatureConstraints(min=None, max=10.0, step=0.5),
            4.5,
            id="half-step-grid-without-min",
        ),
        pytest.param(
            1.28,
            FeatureConstraints(min=0.0, max=1.3, step=0.5),
            1.0,
            id="in-range-value-does-not-round-past-max",
        ),
        pytest.param(
            100.0,
            FeatureConstraints(min=10.0, max=60.0, step=1.0),
            100.0,
            id="out-of-range-value-remains-out-of-range",
        ),
        pytest.param(
            1.2e-07,
            FeatureConstraints(min=0.0, max=1.0, step=1e-07),
            1e-07,
            id="sub-micro-step",
        ),
        pytest.param(
            45.3,
            FeatureConstraints(min=10.0, max=60.0, step=None),
            45.3,
            id="no-step-constraint",
        ),
        pytest.param(45.3, None, 45.3, id="no-constraints"),
        pytest.param(
            45.3,
            FeatureConstraints(min=10.0, max=60.0, step=0.0),
            45.3,
            id="non-positive-step",
        ),
    ],
)
def test_align_value_to_constraints(
    value: float, constraints: FeatureConstraints | None, expected: float
) -> None:
    """Snap numeric writes to the feature step grid without hiding range errors."""
    assert align_value_to_constraints(value, constraints) == expected


def test_align_value_to_constraints_ignores_non_finite_values() -> None:
    """Return non-finite values unchanged instead of failing decimal conversion."""
    constraints = FeatureConstraints(min=0.0, max=10.0, step=0.5)
    result = align_value_to_constraints(float("nan"), constraints)
    assert math.isnan(result)


@pytest.mark.parametrize(
    ("api_value", "expected_key"),
    [
        ("domesticHotWater", "domestic_hot_water"),
        ("climatCircuitTwoDefrost", "climat_circuit_two_defrost"),
        ("normalCoolingEnergySaving", "normal_cooling_energy_saving"),
        ("holidayAtHome", "holiday_at_home"),
        ("frostprotection", "frostprotection"),
        ("standby", "standby"),
    ],
)
def test_api_value_to_option_key(api_value: str, expected_key: str):
    """Convert camelCase API values to lowercase translation keys."""
    assert api_value_to_option_key(api_value) == expected_key


@pytest.mark.parametrize(
    ("feature_name", "value", "feature_names", "expected"),
    [
        pytest.param(
            "ventilation.sensors.humidity.supply.status",
            "connected",
            {"ventilation.sensors.humidity.supply"},
            True,
            id="status-next-to-reading",
        ),
        pytest.param(
            "ventilation.airQuality.co2.status",
            "error",
            set(),
            True,
            id="failed-sensor-without-reading",
        ),
        pytest.param(
            "ventilation.fan.supply.status",
            "shortCircuit",
            {"ventilation.fan.supply.status", "ventilation.fan.supply"},
            True,
            id="unknown-status-next-to-reading",
        ),
        pytest.param("heating.dhw.status", "on", set(), False, id="real-state"),
        pytest.param(
            "photovoltaic.status.status", "ready", set(), False, id="device-state"
        ),
        pytest.param(
            "heating.sensors.temperature.outside",
            "connected",
            set(),
            False,
            id="no-status-feature",
        ),
    ],
)
def test_is_sensor_status_companion(
    feature_name: str, value: FeatureValue, feature_names: set[str], expected: bool
) -> None:
    """Recognize sensor connection statuses but keep real device states."""
    # Arrange: Build the feature with the given value.
    feature = Feature(
        name=feature_name, value=value, unit=None, is_enabled=True, is_ready=True
    )

    # Act and assert: Only connection statuses of sensors are recognized.
    assert is_sensor_status_companion(feature, feature_names) is expected
