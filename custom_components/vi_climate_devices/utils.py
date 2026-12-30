"""Shared utility functions for the Viessmann Climate Devices integration."""

import re
from collections.abc import Sequence, Set
from decimal import ROUND_HALF_UP, Decimal

from homeassistant.helpers.typing import StateType
from vi_api_client import Feature, FeatureConstraints, FeatureValue, JsonValue


def beautify_name(name: str | None) -> str | None:
    """Convert a dot-separated name to a Title Cased string.

    Removes leading 'heating.' if present.
    Example: 'heating.outside.temperature' -> 'Outside Temperature'
    """
    if not name:
        return name

    # Strip specific cleaning prefixes (order matters)
    for prefix in (
        "heating.configuration.pressure.",
        "heating.heat.",
        "heating.",
        "Power.",
        "device.power.",
        "device.",
    ):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break

    # Collapse specific phrases
    name = name.replace("power.consumption", "consumption")

    # Robust segment cleaning: split, filter, join
    # This handles start, middle, and end occurrences cleanly.
    segments = name.split(".")
    filtered_segments = [
        segment
        for segment in segments
        if segment not in ("summary", "Power", "configuration")
    ]
    name = ".".join(filtered_segments)

    # Replace dots with spaces
    name = name.replace(".", " ")

    # Split camelCase: insert space before uppercase letters
    # that follow lowercase letters
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)

    return name.title()


def is_feature_boolean_like(value: FeatureValue) -> bool:
    """Check if a value is effectively boolean (bool or 'on'/'off' string).

    Used to determine if a generic feature should be a Binary Sensor
    instead of a Sensor.
    """
    return get_feature_bool_value(value, strict=True) is not None


def get_feature_bool_value(value: FeatureValue, strict: bool = False) -> bool | None:
    """Interpret a feature value as a boolean if possible.

    If strict is True, only explicit boolean-like values (bool, specific strings)
    are returned. Numeric fallback is skipped.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value

    result = None
    if isinstance(value, str):
        val_lower = value.lower()
        if val_lower in {"on", "active", "true", "1", "enabled"}:
            result = True
        elif val_lower in {"off", "inactive", "false", "0", "disabled"}:
            result = False

    if result is not None:
        return result

    if not strict and isinstance(value, (int, float)):
        # Fallback for numeric 1/0 values.
        return bool(value)

    return None


def get_feature_number_value(value: FeatureValue) -> int | float | None:
    """Return a real numeric feature value without treating booleans as numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def get_feature_string_value(value: FeatureValue) -> str | None:
    """Return a feature value only when it is a plain string.

    Arbitrary JSON shapes are never stringified into mode or program names.
    """
    if isinstance(value, str):
        return value
    return None


# Values with which a sensor reports its own connection instead of a reading.
SENSOR_CONNECTION_STATES = frozenset({"connected", "error", "notConnected"})


def is_sensor_status_companion(feature: Feature, feature_names: Set[str]) -> bool:
    """Return whether a feature only reports the connection of a sensor.

    The API reports such a status next to a reading, for example
    ``ventilation.sensors.humidity.supply.status`` next to
    ``ventilation.sensors.humidity.supply``. Real states such as
    ``heating.dhw.status`` report on or off and have no reading beside them.
    """
    if not feature.name.endswith(".status"):
        return False
    reading_name = feature.name.removesuffix(".status")
    return (
        reading_name in feature_names
        or get_feature_string_value(feature.value) in SENSOR_CONNECTION_STATES
    )


def get_feature_string_options(options: Sequence[JsonValue] | None) -> list[str]:
    """Return the string entries of a feature's control options.

    Lists, objects, and other JSON shapes never become options by string
    conversion.
    """
    if options is None:
        return []
    return [option for option in options if isinstance(option, str)]


def get_feature_select_options(feature: Feature | None) -> list[str]:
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


def has_non_boolean_select_options(feature: Feature | None) -> bool:
    """Return whether a feature advertises enum options beyond boolean states."""
    options = get_feature_select_options(feature)
    return bool(options) and any(not is_feature_boolean_like(opt) for opt in options)


def get_feature_status_entries(
    value: FeatureValue,
) -> list[dict[str, JsonValue]] | None:
    """Return the object entries of a `device.messages.*.raw` feature value.

    The flattened feature keeps the raw `entries` property, whose `value` is
    the list of messages. Any other shape returns None; non-object entries are
    skipped.
    """
    if not isinstance(value, dict):
        return None
    entries_property = value.get("entries")
    if not isinstance(entries_property, dict):
        return None
    entries = entries_property.get("value")
    if not isinstance(entries, list):
        return None
    return [entry for entry in entries if isinstance(entry, dict)]


def api_value_to_option_key(value: str) -> str:
    """Return the lowercase translation key for a camelCase API value.

    Home Assistant state translation keys must match `[a-z0-9-_]+`, so enum
    states use snake_case keys such as `domestic_hot_water` instead of the raw
    API value `domesticHotWater`.
    """
    return re.sub(r"(?<!^)(?=[A-Z])", "_", value).lower()


def normalize_sensor_value(value: FeatureValue) -> StateType:
    """Return a Home Assistant-compatible state for a generic feature value."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        if "notconnected" in value.lower().replace(" ", ""):
            return None
        return value
    if isinstance(value, (list, dict)):
        return None
    return value


def is_feature_ignored(
    feature_name: str,
    ignored_features: Sequence[str | re.Pattern[str]],
) -> bool:
    """Check if a feature should be ignored based on list of patterns."""
    for pattern in ignored_features:
        if isinstance(pattern, str) and feature_name == pattern:
            return True
        if isinstance(pattern, re.Pattern) and pattern.match(feature_name):
            return True
    return False


def align_value_to_constraints(
    value: float, constraints: FeatureConstraints | None
) -> float:
    """Snap a numeric write value to the nearest valid step grid point.

    Values converted from non-metric Home Assistant display units (for example
    Fahrenheit to Celsius) or carrying floating-point noise can miss the API's
    strict step check. Out-of-range values remain out of range so the client
    still rejects them, while an in-range value that rounds past ``max`` steps
    back onto the highest valid grid point.
    """
    if constraints is None or constraints.step is None or constraints.step <= 0:
        return value

    target = Decimal(str(value))
    step = Decimal(str(constraints.step))
    if not target.is_finite() or not step.is_finite():
        return value

    min_value = Decimal(str(constraints.min)) if constraints.min is not None else None
    max_value = Decimal(str(constraints.max)) if constraints.max is not None else None
    base = min_value if min_value is not None else Decimal(0)
    steps = ((target - base) / step).to_integral_value(rounding=ROUND_HALF_UP)
    aligned = base + steps * step

    if max_value is not None and target <= max_value and aligned > max_value:
        candidate = aligned - step
        if min_value is None or candidate >= min_value:
            aligned = candidate

    return float(aligned)


def get_suggested_precision(step: float | None) -> int | None:
    """Determine decimal precision for display based on step size."""
    if step is None:
        return None

    exponent = Decimal(str(step)).normalize().as_tuple().exponent
    if not isinstance(exponent, int):
        return 0

    return max(0, -exponent)
