"""Tests basic connectivity functionality. Does require a running Venus OS instance to connect to."""

import ast
import inspect
import json
import logging
import re
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import victron_mqtt._victron_enums as victron_enums
import victron_mqtt._victron_formulas as formulas
from victron_mqtt import __all__ as victron_all
from victron_mqtt._victron_enums import DeviceType, GenericOnOff, VolumeUnit
from victron_mqtt._victron_topics import topics
from victron_mqtt.constants import MetricKind, MetricNature, MetricType, ValueType, VictronEnum
from victron_mqtt.data_classes import ParsedTopic, TopicDescriptor, topic_to_device_type
from victron_mqtt.device import Device
from victron_mqtt.utils.dump_victron_mqtt import METADATA, enum_to_dict, topic_dict_with_enum_name
from victron_mqtt.writable_metric import WritableMetric


def test_attribute_topics_have_device_property_support(caplog: pytest.LogCaptureFixture):
    errors = []
    parsed_topic = ParsedTopic.from_topic("N/test/battery/0/Soc")
    assert parsed_topic is not None
    with caplog.at_level(logging.WARNING, logger="victron_mqtt.device"):
        for descriptor in topics:
            if descriptor.message_type == MetricKind.ATTRIBUTE:
                device = Device(unique_id="test_device", parsed_topic=parsed_topic, descriptor=descriptor)
                caplog.clear()
                value = next(iter(descriptor.enum)).code if descriptor.enum is not None else 1
                device._set_device_property_from_topic(descriptor, json.dumps({"value": value}))
                if "Unhandled device property" in caplog.text:
                    errors.append(
                        f"ATTRIBUTE topic '{descriptor.topic}' uses unsupported short_id '{descriptor.short_id}'"
                    )
    if errors:
        pytest.fail(
            "\n".join(errors) + "\nATTRIBUTE topics do not create metrics. Reuse a supported device-property short_id "
            "or add handling in Device._set_device_property_from_topic. "
            "Use MetricKind.SENSOR for a standalone metric."
        )


def test_no_duplicate_short_ids():
    short_ids = {}
    errors = []
    for descriptor in topics:
        if descriptor.message_type != MetricKind.ATTRIBUTE:
            short_id = descriptor.short_id
            if short_id in short_ids:
                errors.append(
                    f"Duplicate short_id '{short_id}' found in topics: '{descriptor.topic}' and '{short_ids[short_id]}'"
                )
            short_ids[short_id] = descriptor.topic
    if errors:
        pytest.fail("\n".join(errors))


def test_no_duplicate_device_type_and_name():
    names = {}
    errors = []
    for descriptor in topics:
        if descriptor.message_type != MetricKind.ATTRIBUTE:
            name = f"devicetype '{topic_to_device_type(descriptor.topic.split('/'))}' name '{descriptor.name}'"
            if name in names:
                errors.append(f"Duplicate {name} found in topics: '{descriptor.topic}' and '{names[name]}'")
            names[name] = descriptor.topic
    if errors:
        pytest.fail("\n".join(errors))


def test_naming_unit_consistency():
    errors = []
    for descriptor in topics:
        if descriptor.name and descriptor.unit_of_measurement:
            if descriptor.unit_of_measurement == "VA" and "frequency" in descriptor.name.lower():
                errors.append(
                    f"Unit mismatch: topic '{descriptor.topic}' has unit 'VA' but name suggests frequency: '{descriptor.name}'"
                )
            if descriptor.unit_of_measurement == "%" and descriptor.metric_type not in [
                MetricType.PERCENTAGE,
                MetricType.HUMIDITY,
                MetricType.ELECTRIC_STORAGE_PERCENTAGE,
            ]:
                errors.append(
                    f"Unit/type mismatch: topic '{descriptor.topic}' has unit '%' but metric_type is {descriptor.metric_type}"
                )
    if errors:
        pytest.fail("\n".join(errors))


def test_required_fields_for_sensor():
    errors = []
    for descriptor in topics:
        if descriptor.message_type == MetricKind.SENSOR:
            if descriptor.name is None:
                errors.append(f"SENSOR topic '{descriptor.topic}' missing required 'name' field")
            if descriptor.value_type is None:
                errors.append(f"SENSOR topic '{descriptor.topic}' missing required 'value_type' field")
        if (
            descriptor.value_type in [ValueType.STRING, ValueType.JSON, ValueType.ENUM, ValueType.BITMASK]
            and descriptor.precision is not None
        ):
            errors.append(
                f"Topic '{descriptor.topic}' has value_type {descriptor.value_type} but also has precision={descriptor.precision} (should be None)"
            )
        if descriptor.value_type == ValueType.ENUM and descriptor.enum is None:
            errors.append(f"Topic '{descriptor.topic}' has value_type ENUM but missing 'enum' field")
        if descriptor.value_type == ValueType.ENUM and descriptor.metric_nature != MetricNature.NONE:
            errors.append(
                f"Topic '{descriptor.topic}' has value_type ENUM but metric_nature is {descriptor.metric_nature} (should be NONE)"
            )
        if descriptor.value_type == ValueType.BITMASK and descriptor.enum is None:
            errors.append(f"Topic '{descriptor.topic}' has value_type BITMASK but missing 'enum' field")
        if descriptor.value_type == ValueType.BITMASK and descriptor.metric_nature != MetricNature.NONE:
            errors.append(
                f"Topic '{descriptor.topic}' has value_type BITMASK but metric_nature is {descriptor.metric_nature} (should be NONE)"
            )
        if descriptor.value_type not in [ValueType.ENUM, ValueType.BITMASK] and descriptor.enum is not None:
            errors.append(f"Topic '{descriptor.topic}' has 'enum' field but value_type is not ENUM")
    if errors:
        pytest.fail("\n".join(errors))


def test_all_topics_have_descriptions():
    missing = [descriptor.topic for descriptor in topics if not descriptor.description]
    if missing:
        pytest.fail(f"Found {len(missing)} topics without descriptions:\n" + "\n".join(missing))


def test_topic_descriptions_do_not_contain_placeholders():
    offenders = [
        descriptor.topic
        for descriptor in topics
        if descriptor.description is not None and ("{" in descriptor.description or "}" in descriptor.description)
    ]
    if offenders:
        pytest.fail("Topic descriptions must be static text without placeholders:\n" + "\n".join(offenders))


def test_enum_topic_descriptions_do_not_list_values():
    value_mapping = re.compile(r"(?:^|[.;]\s+)-?\d+\s*(?:=|:)")
    offenders = [
        descriptor.topic
        for descriptor in topics
        if descriptor.enum is not None
        and descriptor.description is not None
        and value_mapping.search(descriptor.description)
    ]
    if offenders:
        pytest.fail("Enum topic descriptions must not list possible values:\n" + "\n".join(offenders))


def test_all_enum_values_have_meaningful_descriptions():
    missing = [
        f"{enum_cls.__name__}.{member.name}"
        for enum_cls in (getattr(victron_enums, name) for name in dir(victron_enums))
        if isinstance(enum_cls, type) and issubclass(enum_cls, VictronEnum) and enum_cls is not VictronEnum
        for member in enum_cls
        if not member.description
        or member.description.casefold().rstrip(".") == member.string.casefold().rstrip(".")
        or len(member.description.split()) < 4
    ]
    if missing:
        pytest.fail(f"Found {len(missing)} enum values without meaningful descriptions:\n" + "\n".join(missing))


def test_dump_schema_includes_descriptions():
    assert METADATA["SchemaVersion"] == "1.1.0"
    topic_dump = topic_dict_with_enum_name(topics[11])
    assert topic_dump["description"] == topics[11].description

    enum_dump = enum_to_dict(GenericOnOff)
    assert all(option["description"] for option in enum_dump["EnumValues"])


@pytest.mark.parametrize(
    ("message_type", "adjustable_suffix"),
    [(MetricKind.SENSOR, None), (MetricKind.TEXT, "IsAdjustable"), (MetricKind.DYNAMIC, None)],
)
def test_translation_generation_skips_json_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, message_type: MetricKind, adjustable_suffix: str | None
) -> None:
    """JSON metrics are omitted, including existing entries and platform expansions."""
    descriptor = next(topic for topic in topics if topic.short_id == "platform_network_services")
    json_topic = topic_dict_with_enum_name(descriptor)
    json_topic.update(message_type=message_type, is_adjustable_suffix=adjustable_suffix)
    string_topic = TopicDescriptor(
        topic="N/{installation_id}/platform/{device_id}/Reading",
        message_type=MetricKind.SENSOR,
        short_id="plain_reading",
        name="Plain reading",
        value_type=ValueType.STRING,
    )
    topics_path = tmp_path / "topics.json"
    topics_path.write_text(
        json.dumps({"topics": [json_topic, topic_dict_with_enum_name(string_topic)]}, default=str), encoding="utf-8"
    )
    strings_path = tmp_path / "strings.json"
    strings_path.write_text(
        json.dumps({"title": "Victron GX", "entity": {"sensor": {descriptor.short_id: {"name": "Old services"}}}}),
        encoding="utf-8",
    )
    common_path = tmp_path / "common.json"
    common_path.write_text("{}", encoding="utf-8")
    script = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "merge_topics.py"
    monkeypatch.setattr(
        sys,
        "argv",
        [str(script), "--topics", str(topics_path), "--strings", str(strings_path), "--common", str(common_path)],
    )

    runpy.run_path(str(script), run_name="__main__")

    result = json.loads(strings_path.read_text(encoding="utf-8"))
    assert result == {"title": "Victron GX", "entity": {"sensor": {"plain_reading": {"name": "Plain reading"}}}}


def test_metric_viewer_includes_descriptions():
    viewer = (Path(__file__).resolve().parent.parent / "victron_mqtt" / "utils" / "view_metrics.py").read_text(
        encoding="utf-8"
    )
    assert 'self.metric_tree.heading("description"' in viewer
    assert "member.description" in viewer


# def test_unit_of_measurement_is_not_none():
#     topics = get_topics()
#     ValueType = get_value_type()
#     missing_unit_topics = [
#         descriptor.topic
#         for descriptor in topics
#         if descriptor.unit_of_measurement is None
#         and descriptor.value_type not in [ValueType.ENUM, ValueType.STRING, ValueType.EPOCH, ValueType.BITMASK]
#     ]

#     if missing_unit_topics:
#         preview = "\n".join(missing_unit_topics[:20])
#         pytest.fail(
#             f"Found {len(missing_unit_topics)} TopicDescriptor entries with unit_of_measurement=None. "
#             f"First 20:\n{preview}"
#         )


def test_name_starts_with_capital_letter():
    errors = []

    for descriptor in topics:
        if not descriptor.name:
            continue
        stripped_name = descriptor.name.lstrip()
        # Dynamic template-based names can start with placeholders; skip them.
        if stripped_name.startswith("{"):
            continue
        first_letter = next((char for char in stripped_name if char.isalpha()), None)
        if first_letter and not first_letter.isupper():
            errors.append(
                f"Topic '{descriptor.topic}' has name '{descriptor.name}' where first letter '{first_letter}' is not capitalized"
            )

    if errors:
        pytest.fail("\n".join(errors))


def test_enum_message_type():
    errors = []
    for descriptor in topics:
        if descriptor.enum is not None:
            if descriptor.enum == GenericOnOff and descriptor.message_type == MetricKind.BINARY_SENSOR:
                continue
            if descriptor.message_type not in [
                MetricKind.ATTRIBUTE,
                MetricKind.SELECT,
                MetricKind.SENSOR,
                MetricKind.SWITCH,
                MetricKind.BUTTON,
                MetricKind.DYNAMIC,
            ]:
                errors.append(
                    f"Topic '{descriptor.topic}' has 'enum' but message_type is {descriptor.message_type} (should be ATTRIBUTE, SELECT, SENSOR, SWITCH, BUTTON, DYNAMIC, or BINARY_SENSOR for GenericOnOff)"
                )
    if errors:
        pytest.fail("\n".join(errors))


def test_short_id_format():
    short_id_pattern = re.compile(r"^[a-z0-9_-]+(?:\{[a-z_]+\}[a-z0-9_-]*)*$")
    errors = []
    for descriptor in topics:
        short_id = descriptor.short_id
        if short_id:
            if not short_id_pattern.match(short_id):
                errors.append(
                    f"Topic '{descriptor.topic}' has invalid short_id '{short_id}' (must contain only lowercase letters, numbers, hyphens, underscores, and {{placeholders}})"
                )
            if short_id.startswith("_"):
                errors.append(
                    f"Topic '{descriptor.topic}' has short_id '{short_id}' that starts with underscore (not allowed)"
                )
            if short_id.endswith("_"):
                errors.append(
                    f"Topic '{descriptor.topic}' has short_id '{short_id}' that ends with underscore (not allowed)"
                )
    if errors:
        pytest.fail("\n".join(errors))


def test_metric_type_vs_unit():
    errors = []
    for descriptor in topics:
        if descriptor.unit_of_measurement == "°C" and descriptor.metric_type != MetricType.TEMPERATURE:
            errors.append(
                f"Topic '{descriptor.topic}' has temperature unit '°C' but metric_type is {descriptor.metric_type}"
            )
        if descriptor.unit_of_measurement == "V" and descriptor.metric_type != MetricType.VOLTAGE:
            errors.append(
                f"Topic '{descriptor.topic}' has voltage unit 'V' but metric_type is {descriptor.metric_type}"
            )
        if descriptor.unit_of_measurement == "A" and descriptor.metric_type != MetricType.CURRENT:
            errors.append(
                f"Topic '{descriptor.topic}' has current unit 'A' but metric_type is {descriptor.metric_type}"
            )
        if descriptor.unit_of_measurement == "W" and descriptor.metric_type != MetricType.POWER:
            errors.append(f"Topic '{descriptor.topic}' has power unit 'W' but metric_type is {descriptor.metric_type}")
        if descriptor.unit_of_measurement == "Hz" and descriptor.metric_type != MetricType.FREQUENCY:
            errors.append(
                f"Topic '{descriptor.topic}' has frequency unit 'Hz' but metric_type is {descriptor.metric_type}"
            )
        if descriptor.unit_of_measurement == "kWh" and descriptor.metric_type != MetricType.ENERGY:
            errors.append(
                f"Topic '{descriptor.topic}' has energy unit 'kWh' but metric_type is {descriptor.metric_type}"
            )
        if descriptor.unit_of_measurement in ["s", "min", "h"] and descriptor.metric_type not in {
            MetricType.TIME,
            MetricType.DURATION,
        }:
            errors.append(
                f"Topic '{descriptor.topic}' has time unit '{descriptor.unit_of_measurement}' but metric_type is {descriptor.metric_type}"
            )
    if errors:
        pytest.fail("\n".join(errors))


def test_metric_nature_for_energy_and_power():
    errors = []
    for descriptor in topics:
        if descriptor.metric_type == MetricType.ENERGY and descriptor.metric_nature not in (
            MetricNature.NONE,
            MetricNature.MEASUREMENT,
            MetricNature.TOTAL,
            MetricNature.TOTAL_INCREASING,
        ):
            errors.append(
                f"Topic '{descriptor.topic}' has metric_type ENERGY but metric_nature is {descriptor.metric_nature} (should be NONE, MEASUREMENT, TOTAL, or TOTAL_INCREASING)"
            )
        if descriptor.metric_type == MetricType.POWER and descriptor.metric_nature not in [
            MetricNature.MEASUREMENT,
            MetricNature.NONE,
        ]:
            errors.append(
                f"Topic '{descriptor.topic}' has metric_type POWER but metric_nature is {descriptor.metric_nature} (should be MEASUREMENT)"
            )
    if errors:
        pytest.fail("\n".join(errors))


def test_all_descriptors_expose_concrete_metric_nature():
    errors = [
        f"Topic '{descriptor.topic}' exposes metric_nature=None"
        for descriptor in topics
        if descriptor.metric_nature is None
    ]

    if errors:
        pytest.fail("\n".join(errors))


def test_topic_pattern_structure():
    errors = []
    for descriptor in topics:
        topic = descriptor.topic
        # Skip formula topics which have special structure
        if topic.startswith("$$func"):
            topic_parts = topic.split("/")
            if len(topic_parts) < 3:
                errors.append(f"Topic '{topic}' has invalid structure (too few parts)")
            continue
        topic_parts = topic.split("/")
        if len(topic_parts) < 3:
            errors.append(f"Topic '{topic}' has invalid structure (too few parts)")
        if descriptor.message_type not in {MetricKind.SERVICE, MetricKind.BUTTON} and not topic.startswith(
            "N/{installation_id}/"
        ):
            errors.append(f"Topic '{topic}' must start with 'N{{installation_id}}/'")
        elif descriptor.message_type == MetricKind.SERVICE and not topic.startswith("W/{installation_id}/"):
            errors.append(f"Service topic '{topic}' must start with 'W{{installation_id}}/'")
        if topic.find("N/{device_id}/") != -1 and len(topic_parts) > 3:
            errors.append(f"Topic '{topic}' must include 'N{{device_id}}/'")
    if errors:
        pytest.fail("\n".join(errors))


def test_phase_placeholder_for_plus_topics():
    errors = []
    for descriptor in topics:
        topic = descriptor.topic
        plus_count = topic.count("+")
        if plus_count == 3 and descriptor.message_type != MetricKind.ATTRIBUTE:
            if descriptor.short_id and "{phase}" not in descriptor.short_id:
                errors.append(
                    f"Topic '{topic}' has {plus_count} plus signs but short_id '{descriptor.short_id}' missing {{phase}} placeholder"
                )
            if descriptor.name and "{phase}" not in descriptor.name:
                errors.append(
                    f"Topic '{topic}' has {plus_count} plus signs but name '{descriptor.name}' missing {{phase}} placeholder"
                )
    if errors:
        pytest.fail("\n".join(errors))


def test_no_literal_phase_identifiers():
    errors = []
    for descriptor in topics:
        topic = descriptor.topic
        topic_parts = topic.split("/")
        errors.extend(
            f"Topic '{topic}' contains literal phase identifier '{part}' - use '+' placeholder instead"
            for part in topic_parts
            if part in ["L1", "L2", "L3"]
        )
    if errors:
        pytest.fail("\n".join(errors))


def test_problem_and_connectivity_have_on_off_enum():
    """Ensure PROBLEM and CONNECTIVITY topics have an enum with exactly two states: id='on' and id='off'."""
    errors = []
    for descriptor in topics:
        if descriptor.metric_type not in (MetricType.PROBLEM, MetricType.CONNECTIVITY):
            continue
        if descriptor.enum is None:
            errors.append(f"Topic '{descriptor.topic}' has metric_type {descriptor.metric_type} but no enum defined")
            continue
        members = list(descriptor.enum)
        member_ids = {m.id for m in members}
        if len(members) != 2:
            errors.append(
                f"Topic '{descriptor.topic}' enum {descriptor.enum.__name__} has {len(members)} members (expected 2)"
            )
        if "on" not in member_ids:
            errors.append(f"Topic '{descriptor.topic}' enum {descriptor.enum.__name__} missing member with id='on'")
        if "off" not in member_ids:
            errors.append(f"Topic '{descriptor.topic}' enum {descriptor.enum.__name__} missing member with id='off'")
    if errors:
        pytest.fail("\n".join(errors))


def test_no_invalid_double_slash():
    errors = []
    errors.extend(
        f"Topic '{descriptor.topic}' contains invalid '//' sequence"
        for descriptor in topics
        if "//" in descriptor.topic
    )
    if errors:
        pytest.fail("\n".join(errors))


def test_valid_device_type_in_topic():
    valid_device_types = {member.code for member in DeviceType}
    valid_device_types.add("Generator{gen_id(0-1)}")
    errors = []
    for descriptor in topics:
        if descriptor.message_type == MetricKind.ATTRIBUTE:
            continue
        topic_parts = descriptor.topic.split("/")
        if len(topic_parts) <= 2:
            errors.append(f"Topic '{descriptor.topic}' has invalid structure (too few parts)")
            continue
        if topic_parts[0] == "$$func":
            actual_device_type = topic_parts[1]
            if actual_device_type not in valid_device_types:
                errors.append(
                    f"Formula topic '{descriptor.topic}' has invalid actual_device_type '{actual_device_type}' not defined in DeviceType"
                )
            continue
        if len(topic_parts) == 3:  # root topic without device_type
            continue
        device_type = topic_parts[2]
        if device_type != "settings" and device_type not in valid_device_types:
            errors.append(
                f"Topic '{descriptor.topic}' has invalid device_type '{device_type}' not defined in DeviceType"
            )
        if len(topic_parts) > 5 and topic_parts[2] == "settings":
            actual_device_type = topic_parts[5]
            if actual_device_type not in valid_device_types:
                errors.append(
                    f"Settings topic '{descriptor.topic}' has invalid actual_device_type '{actual_device_type}' not defined in DeviceType"
                )
    if errors:
        pytest.fail("\n".join(errors))


def test_no_installation_id_or_device_id_in_short_id_or_name():
    errors = []
    for descriptor in topics:
        if descriptor.short_id and ("{installation_id}" in descriptor.short_id or "{device_id}" in descriptor.short_id):
            errors.append(
                f"Topic '{descriptor.topic}' has short_id '{descriptor.short_id}' containing forbidden placeholder '{{installation_id}}' or '{{device_id}}'"
            )
        if descriptor.name and ("{installation_id}" in descriptor.name or "{device_id}" in descriptor.name):
            errors.append(
                f"Topic '{descriptor.topic}' has name '{descriptor.name}' containing forbidden placeholder '{{installation_id}}' or '{{device_id}}'"
            )
    if errors:
        pytest.fail("\n".join(errors))


def test_switch_topics_are_binary_enums():
    """Ensure SWITCH topics use ENUM value_type with exactly two members: id='on' and id='off'."""
    errors = []
    for descriptor in topics:
        if descriptor.message_type != MetricKind.SWITCH:
            continue
        if descriptor.value_type != ValueType.ENUM:
            errors.append(f"SWITCH topic '{descriptor.topic}' has value_type {descriptor.value_type} (expected ENUM)")
            continue
        if descriptor.enum is None:
            errors.append(f"SWITCH topic '{descriptor.topic}' has no enum defined")
            continue
        members = list(descriptor.enum)
        member_ids = {m.id for m in members}
        if len(members) != 2:
            errors.append(
                f"SWITCH topic '{descriptor.topic}' enum {descriptor.enum.__name__} has {len(members)} members (expected 2)"
            )
        if "on" not in member_ids:
            errors.append(
                f"SWITCH topic '{descriptor.topic}' enum {descriptor.enum.__name__} missing member with id='on'"
            )
        if "off" not in member_ids:
            errors.append(
                f"SWITCH topic '{descriptor.topic}' enum {descriptor.enum.__name__} missing member with id='off'"
            )
    if errors:
        pytest.fail("\n".join(errors))


def test_victron_enum_in_init():
    """Ensure all VictronEnum-derived enums are included in __init__.py's __all__."""
    # Collect all subclasses of VictronEnum
    victron_enum_classes = [cls.__name__ for cls in VictronEnum.__subclasses__()]

    # Check if all subclasses are in __all__
    missing_enums = [enum for enum in victron_enum_classes if enum not in victron_all]

    assert not missing_enums, (
        f"The following VictronEnum-derived enums are missing in __init__.py's __all__: {missing_enums}"
    )


def test_topics_are_sorted_alphabetically():
    """Ensure TopicDescriptor entries are sorted alphabetically by topic field."""

    # Separate attributes from other topics
    attributes = [topic for topic in topics if topic.message_type == MetricKind.ATTRIBUTE]
    other_topics = [
        topic
        for topic in topics
        if topic.message_type != MetricKind.ATTRIBUTE and not topic.topic.startswith("$$func/")
    ]

    errors = []

    # Check that attributes are sorted alphabetically
    if len(attributes) > 1:
        for i in range(1, len(attributes)):
            current_topic = attributes[i].topic
            previous_topic = attributes[i - 1].topic
            if current_topic < previous_topic:
                errors.append(
                    f"Attribute topics not in alphabetical order: '{previous_topic}' should come after '{current_topic}'"
                )

    # Check that all other topics are sorted alphabetically
    if len(other_topics) > 1:
        for i in range(1, len(other_topics)):
            current_topic = other_topics[i].topic
            previous_topic = other_topics[i - 1].topic
            if current_topic < previous_topic:
                errors.append(
                    f"Topics not in alphabetical order: '{previous_topic}' should come after '{current_topic}'"
                )

    if errors:
        pytest.fail("\n".join(errors))


def test_name_references_exist():
    """Test that when a topic name contains a reference like {key:short_id}, the referenced short_id exists."""
    errors = []

    # First collect all short_ids
    short_ids = {descriptor.short_id for descriptor in topics}

    # Check each topic's name for references
    for descriptor in topics:
        if descriptor.name:
            # Look for patterns like {key:short_id}
            references = re.findall(r"\{(?P<moniker>[^:]+:(?:[^{}]|{[^{}]*})+)\}", descriptor.name)
            for ref_short_id in references:
                ref = ref_short_id.split(":", 1)[1]
                if ref not in short_ids:
                    errors.append(
                        f"Topic '{descriptor.topic}' name references non-existent short_id '{ref_short_id}' in name '{descriptor.name}'"
                    )

    if errors:
        pytest.fail("\n".join(errors))


def test_no_more_than_one_main_topic_per_device_type():
    """Ensure each device type has at most one topic with main_topic=True."""
    main_topics: dict[str, str] = {}
    errors = []
    for descriptor in topics:
        if not descriptor.main_topic:
            continue
        device_type = topic_to_device_type(descriptor.topic.split("/"))
        key = str(device_type)
        if key in main_topics:
            errors.append(
                f"Device type '{key}' has multiple main_topic entries: '{main_topics[key]}' and '{descriptor.topic}'"
            )
        main_topics[key] = descriptor.topic
    if errors:
        pytest.fail("\n".join(errors))


def test_min_max_values_aligned_with_range_type():
    """Test that min/max/step values are properly formatted for range resolution logic.

    Validates that _resolve_range_value can successfully parse all min/max/step values.
    Range values can be:
    - Numeric (int or float) - static values
    - String in format "metric_id:default_value" - dynamic references to other metrics
    """
    errors = []

    # Create a mock WritableMetric instance to access _resolve_range_value
    mock_metric = WritableMetric.__new__(WritableMetric)
    mock_metric._key_values = {}
    mock_descriptor = TopicDescriptor(topic="mock", message_type=MetricKind.SENSOR, short_id="mock", name="mock")
    mock_metric._descriptor = mock_descriptor
    mock_metric._device = SimpleNamespace(product_id=None)  # type: ignore[assignment]

    for descriptor in topics:
        # Test min value
        if descriptor.min is not None:
            try:
                mock_metric._resolve_range_value(descriptor.min, "test_device", {})
            except Exception as e:
                errors.append(f"Topic '{descriptor.topic}' has invalid min={descriptor.min}: {e}")

        # Test max value
        if descriptor.max is not None:
            try:
                mock_metric._resolve_range_value(descriptor.max, "test_device", {})
            except Exception as e:
                errors.append(f"Topic '{descriptor.topic}' has invalid max={descriptor.max}: {e}")

        # Test step value
        if descriptor.step is not None:
            try:
                mock_metric._resolve_range_value(descriptor.step, "test_device", {})
            except Exception as e:
                errors.append(f"Topic '{descriptor.topic}' has invalid step={descriptor.step}: {e}")

    if errors:
        pytest.fail("\n".join(errors))


# Words/abbreviations that are allowed to be capitalized mid-sentence.
# Includes acronyms, product names, and technical terms.
_ALLOWED_CAPITALIZED = frozenset(
    {
        "AC",
        "DC",
        "ESS",
        "DESS",
        "MPPT",
        "VE",
        "BMS",
        "SoC",
        "VRM",
        "RFID",
        "CO2",
        "CP",
        "LPG",
        "LNG",
        "RS",
        "PV",
        "EV",
        "GPS",
        "IP",
        "NTP",
        "USB",
        "LED",
        "DVCC",
        "AES",
        "CCL",
        "DCL",
        "CVL",
        "TTG",
        "MOB",
        "GX",
        "LOM",
        "BatteryLife",
        "Bluetooth",
        "Ethernet",
        "Wi-Fi",
        "Node-RED",
        "Hub4",
        "Multi/Quattro",
        "Quattro",
        "Multi",
        "Eco",
        "PowerAssist",
        "Assist",  # "Power Assist" is a product name
        "Safe",  # "Battery Safe" is a product name
        "GridLost",
        "Venus",
        "Victron",
        "Cerbo",
        "Orion",
        "Fronius",
        "Ah",
        "pH",
        "Nb",
        "Ok",
        "No",
        "VE.Bus",
        "VE.Can",
        "AC1",
        "AC2",
        # Day names are proper nouns
        "Sunday",
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Weekdays",
        "Weekends",
        "Every",
    }
)


def _check_sentence_case(text: str) -> str | None:
    """Return the offending word if text violates sentence case, else None.

    Rules:
    - First letter of the text must be uppercase.
    - Subsequent words must be lowercase unless they are in _ALLOWED_CAPITALIZED,
      are all-uppercase acronyms (<=5 chars), start with an allowed prefix (e.g. AC-),
      are proper nouns (day names), or follow sentence-ending punctuation.
    - Words inside {placeholders} are skipped.
    """
    # Split on ". " to handle multiple sentences; check each independently
    sentences = text.split(". ")
    for sentence in sentences:
        words = sentence.split()
        for i, word in enumerate(words):
            if "{" in word or "}" in word:
                continue
            bare = word.strip("()/,.-:'\"")
            if not bare or not bare[0].isalpha():
                continue
            # First word of each sentence should be capitalized
            if i == 0:
                if bare[0].islower():
                    return word
                continue
            if bare in _ALLOWED_CAPITALIZED:
                continue
            if bare.isupper() and len(bare) <= 5:
                continue
            # Allow compound terms starting with an allowed prefix (e.g. AC-out, AC-in-1)
            prefix = bare.split("-")[0] if "-" in bare else None
            if prefix and (prefix in _ALLOWED_CAPITALIZED or (prefix.isupper() and len(prefix) <= 5)):
                continue
            if bare[0].isupper():
                return word
    return None


def test_topic_names_are_sentence_case():
    """Ensure TopicDescriptor name fields use sentence case (only first word capitalized)."""
    errors = []
    for descriptor in topics:
        if not descriptor.name:
            continue
        offender = _check_sentence_case(descriptor.name)
        if offender:
            errors.append(
                f"Topic '{descriptor.topic}' name '{descriptor.name}' has incorrectly capitalized word '{offender}'"
            )
    if errors:
        pytest.fail(f"Found {len(errors)} topic names violating sentence case:\n" + "\n".join(errors))


def test_enum_strings_are_sentence_case():
    """Ensure all VictronEnum display strings use sentence case."""
    errors = []
    for enum_cls in VictronEnum.__subclasses__():
        if enum_cls is VolumeUnit:  # Strings are case-sensitive unit symbols.
            continue
        for member in enum_cls:
            text = member.string
            if not text or text == "-":
                continue
            offender = _check_sentence_case(text)
            if offender:
                errors.append(
                    f"{enum_cls.__name__}.{member.name} string '{text}' has incorrectly capitalized word '{offender}'"
                )
    if errors:
        pytest.fail(f"Found {len(errors)} enum strings violating sentence case:\n" + "\n".join(errors))


def test_formula_functions_reference_valid_dependencies():
    """Ensure formula functions only reference generic_short_ids that exist in their depends_on list.

    This catches bugs where a topic's short_id is renamed in the descriptor but
    the formula function still looks up the old name via generic_short_id.
    """
    # Build a set of all known short_ids (dependency targets)
    all_short_ids = {t.short_id for t in topics}

    errors = []

    for topic in topics:
        if not topic.is_formula:
            continue

        # Extract the read function name from the topic
        # Format: "$$func/{device_type}/{func_name}" or "$$func/{device_type}/{func_name}:{set_func}"
        func_path = topic.topic.split("/")[-1]
        func_names = func_path.split(":")

        # Resolve depends_on short_ids (stripping TopicDependency wrappers)
        dep_short_ids = set()
        for dep in topic.depends_on:
            dep_id = str(dep) if isinstance(dep, str) else dep.short_id
            dep_short_ids.add(dep_id)

        for func_name in func_names:
            func = getattr(formulas, func_name, None)
            if func is None:
                continue

            # Parse the function source to find generic_short_id comparisons
            source = inspect.getsource(func)
            tree = ast.parse(source)
            referenced_ids = set()
            for node in ast.walk(tree):
                # Match: metric.generic_short_id == "some_id"
                if (
                    isinstance(node, ast.Compare)
                    and len(node.ops) == 1
                    and isinstance(node.ops[0], ast.Eq)
                    and isinstance(node.left, ast.Attribute)
                    and node.left.attr == "generic_short_id"
                    and len(node.comparators) == 1
                    and isinstance(node.comparators[0], ast.Constant)
                    and isinstance(node.comparators[0].value, str)
                ):
                    referenced_ids.add(node.comparators[0].value)

            for ref_id in referenced_ids:
                if ref_id not in dep_short_ids:
                    errors.append(
                        f"Formula '{func_name}' (topic short_id='{topic.short_id}') references "
                        f"generic_short_id '{ref_id}' which is not in depends_on {sorted(dep_short_ids)}"
                    )
                if ref_id not in all_short_ids:
                    errors.append(
                        f"Formula '{func_name}' (topic short_id='{topic.short_id}') references "
                        f"generic_short_id '{ref_id}' which does not exist as any topic's short_id"
                    )

    if errors:
        pytest.fail(f"Found {len(errors)} formula dependency mismatches:\n" + "\n".join(errors))


def _simplify_placeholder_constraints(value: str) -> str:
    """Convert constrained placeholders like {gen_id(0-1)} to {gen_id}."""
    return re.sub(r"\{([a-z_][a-z0-9_]*)(?:\([^{}]+\))?\}", r"{\1}", value)


def _normalize_dependency_shape(value: str) -> str:
    """Normalize placeholders so equivalent dependency templates compare equal."""
    simplified = _simplify_placeholder_constraints(value)
    return re.sub(r"\{[a-z_][a-z0-9_]*\}", "{}", simplified)


def _regular_metric_unique_id_template(descriptor) -> str | None:
    """Build the generic unique-id template for a regular topic descriptor."""
    if descriptor.topic.startswith("$$func"):
        return None

    topic_parts = descriptor.topic.split("/")
    if len(topic_parts) == 3 and topic_parts[2] == "heartbeat":
        return f"system_0_{descriptor.short_id}"

    if len(topic_parts) < 4:
        return None

    device_type = topic_to_device_type(topic_parts)
    if device_type is None:
        return None

    device_id_template = topic_parts[3]
    return f"{device_type.code}_{_simplify_placeholder_constraints(device_id_template)}_{descriptor.short_id}"


def test_regular_depends_on_reference_valid_metric_templates():
    """Ensure regular-topic depends_on entries target a valid metric unique-id template shape."""
    valid_templates = {
        _normalize_dependency_shape(template)
        for descriptor in topics
        if descriptor.message_type != MetricKind.ATTRIBUTE
        for template in [_regular_metric_unique_id_template(descriptor)]
        if template is not None
    }

    errors = []
    for descriptor in topics:
        if descriptor.is_formula or not descriptor.depends_on:
            continue

        for dep in descriptor.depends_on:
            dep_id = str(dep) if isinstance(dep, str) else dep.short_id
            # A dependency may name a fixed device instance, such as the system settings at device 0.
            template_dep_id = re.sub(r"^([a-z0-9]+)_\d+_", r"\1_{device_id}_", dep_id)
            normalized_dep = _normalize_dependency_shape(template_dep_id)
            if normalized_dep not in valid_templates:
                errors.append(
                    f"Regular topic '{descriptor.topic}' has depends_on '{dep_id}' which does not match any "
                    f"valid metric unique-id template"
                )

    if errors:
        pytest.fail(f"Found {len(errors)} invalid regular depends_on entries:\n" + "\n".join(errors))


def test_no_absolute_self_imports():
    """Ensure the library only uses relative imports and never references itself absolutely.

    Absolute self-imports (e.g. `from victron_mqtt import ...` or `import victron_mqtt`)
    inside the package break vendored deployments where the package is embedded under a
    different parent path.
    """
    pkg_dir = Path(__file__).resolve().parent.parent / "victron_mqtt"
    errors: list[str] = []

    for py_file in sorted(pkg_dir.rglob("*.py")):
        rel_path = py_file.relative_to(pkg_dir.parent)
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(rel_path))
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                if node.module == "victron_mqtt" or node.module.startswith("victron_mqtt."):
                    errors.append(
                        f"{rel_path}:{node.lineno}: `from {node.module} import ...` — use a relative import instead"
                    )
            elif isinstance(node, ast.Import):
                errors.extend(
                    f"{rel_path}:{node.lineno}: `import {alias.name}` — use a relative import instead"
                    for alias in node.names
                    if alias.name == "victron_mqtt" or alias.name.startswith("victron_mqtt.")
                )

    if errors:
        pytest.fail(
            f"Found {len(errors)} absolute self-import(s) in the library "
            f"(these break vendored deployments):\n" + "\n".join(errors)
        )


def test_no_duplicate_mqtt_topics():
    """Verify that no two non-formula descriptors share the same MQTT topic.

    When multiple TopicDescriptors have the same MQTT topic string,
    match_from_list returns only the first match, making all subsequent
    descriptors unreachable dead code that never produces a metric.
    Formula topics ($$func/...) are excluded since they don't subscribe
    to MQTT and are resolved separately.
    """
    seen: dict[str, str] = {}  # topic -> short_id of first occurrence
    duplicates: list[str] = []
    for descriptor in topics:
        if descriptor.topic.startswith("$$func"):
            continue
        if descriptor.topic in seen:
            duplicates.append(
                f"Topic '{descriptor.topic}' is used by both '{seen[descriptor.topic]}' and '{descriptor.short_id}'"
            )
        else:
            seen[descriptor.topic] = descriptor.short_id
    assert not duplicates, "Duplicate MQTT topics found (only the first descriptor will ever match):\n" + "\n".join(
        duplicates
    )
