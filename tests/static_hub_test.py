"""Unit tests for the Victron MQTT Hub functionality."""
# pyright: reportPrivateUsage=none

import asyncio
import datetime
import json
import logging
import ssl
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from paho.mqtt.client import Client, ConnectFlags, DisconnectFlags, MQTTMessageInfo, PayloadType, error_string
from paho.mqtt.enums import MQTTErrorCode
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

import victron_mqtt
from victron_mqtt import NotConnectedError, PublishError
from victron_mqtt import _checkpoint as checkpoint_module
from victron_mqtt import _exceptions as exceptions_module
from victron_mqtt import hub as hub_module
from victron_mqtt._victron_enums import ChargeSchedule, DeviceType, DVCCMode, GenericOnOff
from victron_mqtt._victron_formulas import (
    left_riemann_sum,
    schedule_charge_enabled,
    schedule_charge_enabled_set,
)
from victron_mqtt._victron_topics import topics
from victron_mqtt.constants import (
    AUTO_UPDATE_INTERVAL_DEFAULT,
    AUTO_UPDATE_INTERVALS,
    UNTHROTTLED_METRIC_TYPES,
    MetricKind,
    MetricNature,
    MetricType,
    OperationMode,
    ValueType,
)
from victron_mqtt.data_classes import GpsLocation, MetricValue, ParsedTopic, TopicDescriptor
from victron_mqtt.device import Device, FallbackPlaceholder
from victron_mqtt.formula_common import LRSLastReading
from victron_mqtt.formula_metric import FormulaMetric
from victron_mqtt.hub import (
    CONNECT_MAX_FAILED_ATTEMPTS,
    FULL_REPUBLISH_STALENESS_INTERVAL_CYCLES,
    MINIMUM_FULLY_SUPPORTED_VERSION,
    STALE_METRIC_TIMEOUT_SECONDS,
    AuthenticationError,
    CannotConnectError,
    Hub,
    TopicNotFoundError,
    _parse_firmware_version,
)
from victron_mqtt.metric import Metric
from victron_mqtt.testing import (
    create_mocked_hub,
    finalize_injection,
    hub_disconnect,
    inject_message,
    sleep_short,
)
from victron_mqtt.writable_formula_metric import WritableFormulaMetric
from victron_mqtt.writable_metric import WritableMetric

# Configure logging for the test
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)


@pytest.mark.parametrize(
    "name",
    [
        "AuthenticationError",
        "CannotConnectError",
        "InvalidInstallationIdError",
        "NotConnectedError",
        "PublishError",
        "TopicNotFoundError",
    ],
)
def test_hub_exception_import_compatibility(name: str) -> None:
    exception_type = getattr(exceptions_module, name)

    assert getattr(victron_mqtt, name) is exception_type
    assert getattr(hub_module, name) is exception_type
    assert name in victron_mqtt.__all__
    assert issubclass(exception_type, Exception)
    if name in {"AuthenticationError", "InvalidInstallationIdError"}:
        assert issubclass(exception_type, CannotConnectError)


@pytest.mark.asyncio
async def test_hub_initialization():
    """Test that the Hub initializes correctly."""
    hub: Hub = await create_mocked_hub()
    assert hub._client is not None, "MQTT client should be initialized"


@pytest.mark.asyncio
async def test_authentication_failure():
    """Test that authentication failures are properly raised."""
    with patch("victron_mqtt.hub.mqtt.Client") as mock_client:
        hub = Hub(
            host="localhost",
            port=1883,
            username="testuser",
            password="wrongpassword",
            use_ssl=False,
        )

        mocked_client = MagicMock()
        mock_client.return_value = mocked_client
        hub._client = mocked_client

        # Mock connect_async to trigger authentication failure
        def mock_connect_async_auth_fail(*_args: object, **_kwargs: object) -> None:
            # Simulate authentication failure with ConnackCode.CONNACK_REFUSED_BAD_USERNAME_PASSWORD (value 4)
            hub._on_connect(
                hub._client,
                None,
                ConnectFlags(False),
                ReasonCode(PacketTypes.CONNACK, identifier=134),  # 134 corresponds to "Bad user name or password"
                None,
            )

        mocked_client.connect_async = MagicMock(name="connect_async", side_effect=mock_connect_async_auth_fail)
        mocked_client.loop_start = MagicMock(name="loop_start")

        # Attempt to connect and expect AuthenticationError
        with pytest.raises(AuthenticationError) as exc_info:
            await hub.connect()

        assert "Authentication failed" in str(exc_info.value)


@pytest.mark.asyncio
async def test_connect_cancellation_runs_cleanup() -> None:
    """Cancelling connection setup cleans up the started Paho client."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    hub._client = mocked_client

    async def set_installation_id(*, expected_id: str | None) -> None:
        hub._installation_id = expected_id

    disconnect = AsyncMock()
    with (
        patch.object(hub, "_wait_for_connect", new=AsyncMock()),
        patch.object(hub, "_wait_for_installation_id", side_effect=set_installation_id),
        patch.object(hub, "_setup_subscriptions", new=AsyncMock(side_effect=asyncio.CancelledError)),
        patch.object(hub, "disconnect", new=disconnect),
        pytest.raises(asyncio.CancelledError),
    ):
        await hub.connect()

    mocked_client.loop_start.assert_called_once_with()
    disconnect.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_connect_cleanup_error_preserves_cancellation(caplog: pytest.LogCaptureFixture) -> None:
    """A cleanup failure does not replace the original cancellation."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    hub._client = mocked_client

    async def set_installation_id(*, expected_id: str | None) -> None:
        hub._installation_id = expected_id

    disconnect = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    with (
        patch.object(hub, "_wait_for_connect", new=AsyncMock()),
        patch.object(hub, "_wait_for_installation_id", side_effect=set_installation_id),
        patch.object(hub, "_setup_subscriptions", new=AsyncMock(side_effect=asyncio.CancelledError)),
        patch.object(hub, "disconnect", new=disconnect),
        caplog.at_level(logging.WARNING),
        pytest.raises(asyncio.CancelledError),
    ):
        await hub.connect()

    disconnect.assert_awaited_once_with()
    assert "cleanup failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup_exception", "expected_type", "expected_message"),
    [
        (CannotConnectError("broker unavailable"), CannotConnectError, "broker unavailable"),
        (AuthenticationError("bad credentials"), AuthenticationError, "bad credentials"),
        (ValueError("invalid setup"), CannotConnectError, "Failed to connect"),
    ],
)
async def test_connect_cleanup_preserves_exception_contract(
    setup_exception: Exception,
    expected_type: type[Exception],
    expected_message: str,
) -> None:
    """Normal setup failures retain the public exception contract after cleanup."""
    hub = Hub("localhost", 1883, None, None, False)
    mocked_client: MagicMock = MagicMock(spec=Client)
    hub._client = mocked_client
    disconnect = AsyncMock()

    with (
        patch.object(hub, "_wait_for_connect", new=AsyncMock(side_effect=setup_exception)),
        patch.object(hub, "disconnect", new=disconnect),
        pytest.raises(expected_type, match=expected_message),
    ):
        await hub.connect()

    mocked_client.loop_start.assert_called_once_with()
    disconnect.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_hub_message_handling():
    """Test that the Hub processes incoming MQTT messages correctly."""
    hub: Hub = await create_mocked_hub()

    # Inject a message
    await inject_message(hub, "N/device/123/metric/456", '{"value": 42}')

    # Validate the Hub's state
    assert len(hub.devices) == 0, "No devices should be created"

    await finalize_injection(hub)


@pytest.mark.asyncio
async def test_phase_message():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    assert device.device_type == DeviceType.GRID, f"Expected metric type to be 'grid', got {device.device_type}"
    assert device.unique_id == "grid_30", f"Expected device unique_id to be 'grid_30', got {device.unique_id}"
    assert device.model is None, f"Expected device model to be None, got {device.model}"
    assert device.manufacturer is None, f"Expected device manufacturer to be None, got {device.manufacturer}"
    assert device.name == "Grid (ID: 30)", f"Expected device name to be 'Grid (ID: 30)', got {device.name}"
    metric = device.get_metric("grid_energy_forward_l1")
    metric2 = hub.get_metric("grid_30_grid_energy_forward_l1")
    assert metric == metric2, "Metrics should be equal"
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 42, f"Expected metric value to be 42, got {metric.value}"
    assert metric.short_id == "grid_energy_forward_l1", (
        f"Expected metric short_id to be 'grid_energy_forward_l1', got {metric.short_id}"
    )
    assert metric.generic_short_id == "grid_energy_forward_{phase}", (
        f"Expected metric generic_short_id to be 'grid_energy_forward_{{phase}}', got {metric.generic_short_id}"
    )
    assert metric.unique_id == "grid_30_grid_energy_forward_l1", (
        f"Expected metric unique_id to be 'grid_30_grid_energy_forward_L1', got {metric.unique_id}"
    )
    assert metric.name == "Grid consumption on L1", (
        f"Expected metric name to be 'Grid consumption on l1', got {metric.name}"
    )
    assert metric.generic_name == "Grid consumption on {phase}", (
        f"Expected metric generic_name to be 'Grid consumption on {{phase}}', got {metric.generic_name}"
    )
    assert metric.unit_of_measurement == "kWh", (
        f"Expected metric unit_of_measurement to be 'kWh', got {metric.unit_of_measurement}"
    )
    assert metric.key_values["phase"] == "L1"


@pytest.mark.asyncio
async def test_placeholder_message():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/system/0/Relay/0/State", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["system_0"]
    assert device.unique_id == "system_0", f"Expected system_0. Got {device.unique_id}"
    metric = device.get_metric("system_relay_0")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be GenericOnOff.ON, got {metric.value}"
    assert metric.name == "Relay 0 state", f"Expected metric name to be 'Relay 0 state', got {metric.name}"
    assert metric.generic_name == "Relay {relay} state", (
        f"Expected metric generic_name to be 'Relay {{relay}} state', got {metric.generic_name}"
    )


@pytest.mark.asyncio
async def test_dynamic_min_max_message():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(
        hub, "N/123/settings/0/Settings/CGwacs/AcPowerSetPoint", '{"max": 1000000, "min": -1000000, "value": 50}'
    )
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = next(iter(hub.devices.values()))
    writable_metric = device.get_metric("system_ac_power_set_point")
    assert writable_metric is not None, "WritableMetric should exist in the device"
    assert isinstance(writable_metric, WritableMetric), (
        f"Expected writable_metric to be of type WritableMetric, got {type(writable_metric)}"
    )
    assert writable_metric.value == 50, f"Expected writable_metric value to be 50, got {writable_metric.value}"
    assert writable_metric.min_value == -1000000, (
        f"Expected writable_metric min to be -1000000, got {writable_metric.min_value}"
    )
    assert writable_metric.max_value == 1000000, (
        f"Expected writable_metric max to be 1000000, got {writable_metric.max_value}"
    )


@pytest.mark.asyncio
async def test_number_message():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/evcharger/170/SetCurrent", '{"value": 100}')

    await finalize_injection(hub, False)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["evcharger_170"]
    writable_metric = device.get_metric("evcharger_set_current")
    assert isinstance(writable_metric, WritableMetric), (
        f"Expected writable_metric to be of type WritableMetric, got {type(writable_metric)}"
    )
    assert writable_metric.value == 100, f"Expected writable_metric value to be 100, got {writable_metric.value}"

    # Patch the publish method to track calls
    published = {}

    def mock__publish(topic: str, value: PayloadType) -> None:
        published["topic"] = topic
        published["value"] = value
        # Call the original publish if needed
        if hasattr(hub._publish, "__wrapped__"):
            return hub._publish.__wrapped__(topic, value)  # type: ignore[union-attr]
        return None

    orig__publish = hub._publish
    hub._publish = mock__publish

    # Set the value, which should trigger a publish
    writable_metric.value = 16

    # Validate that publish was called with the correct topic and value
    assert published, "Expected publish to be called after setting value"
    assert published["topic"] == "W/123/evcharger/170/SetCurrent", (
        f"Expected topic 'W/123/evcharger/170/SetCurrent', got {published['topic']}"
    )
    assert published["value"] == '{"value": 16}', (
        f"Expected published value to be {'{value: 16}'}, got {published['value']}"
    )

    # Values outside the metric's min/max range must be rejected without publishing
    published.clear()
    with pytest.raises(ValueError, match="above the maximum"):
        writable_metric.set(42)  # default max for evcharger_set_current is 32
    with pytest.raises(ValueError, match="below the minimum"):
        writable_metric.set(-1)  # default min is 0
    assert not published, "Expected no publish for out-of-range values"

    # Restore the original publish method
    hub._publish = orig__publish

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_placeholder_adjustable_on():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimit", '{"value": 100}')
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimitIsAdjustable", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["vebus_170"]
    assert len(device._metrics) == 1, f"Expected 1 metrics, got {len(device._metrics)}"
    writable_metric = device.get_metric("vebus_inverter_current_limit")
    assert isinstance(writable_metric, WritableMetric), (
        f"Expected writable_metric to be of type WritableMetric, got {type(writable_metric)}"
    )
    assert writable_metric is not None, "WritableMetric should exist in the device"
    assert writable_metric.value == 100, f"Expected writable_metric value to be 100, got {writable_metric.value}"
    # Ensure cleanup happens even if the test fails


@pytest.mark.asyncio
async def test_placeholder_adjustable_off():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimit", '{"value": 100}')
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimitIsAdjustable", '{"value": 0}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["vebus_170"]
    assert len(device._metrics) == 1, f"Expected 1 metrics, got {len(device._metrics)}"
    metric = device.get_metric("vebus_inverter_current_limit")
    assert not isinstance(metric, WritableMetric), f"Expected metric to be of type Metric, got {type(metric)}"
    assert metric is not None, "metric should exist in the device"
    assert metric.value == 100, f"Expected metric value to be 100, got {metric.value}"
    # Ensure cleanup happens even if the test fails


@pytest.mark.asyncio
async def test_placeholder_adjustable_on_reverse():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimitIsAdjustable", '{"value": 1}')
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimit", '{"value": 100}')
    await finalize_injection(hub)

    # Validate that the device has the metric we published
    device = hub.devices["vebus_170"]
    assert len(device._metrics) == 1, f"Expected 1 metrics, got {len(device._metrics)}"
    writable_metric = device.get_metric("vebus_inverter_current_limit")
    assert isinstance(writable_metric, WritableMetric), (
        f"Expected writable_metric to be of type WritableMetric, got {type(writable_metric)}"
    )
    assert writable_metric is not None, "WritableMetric should exist in the device"
    assert writable_metric.value == 100, f"Expected writable_metric value to be 100, got {writable_metric.value}"
    # Ensure cleanup happens even if the test fails


@pytest.mark.asyncio
async def test_placeholder_adjustable_off_reverse():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimitIsAdjustable", '{"value": 0}')
    await inject_message(hub, "N/123/vebus/170/Ac/ActiveIn/CurrentLimit", '{"value": 100}')
    await finalize_injection(hub)

    # Validate that the device has the metric we published
    device = hub.devices["vebus_170"]
    assert len(device._metrics) == 1, f"Expected 1 metrics, got {len(device._metrics)}"
    writable_metric = device.get_metric("vebus_inverter_current_limit")
    assert not isinstance(writable_metric, WritableMetric), (
        f"Expected writable_metric to be of type WritableMetric, got {type(writable_metric)}"
    )
    assert writable_metric is not None, "WritableMetric should exist in the device"
    assert writable_metric.value == 100, f"Expected writable_metric value to be 100, got {writable_metric.value}"
    # Ensure cleanup happens even if the test fails


@pytest.mark.asyncio
async def test_today_message():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/solarcharger/290/History/Daily/0/MaxPower", '{"value": 1}')
    await inject_message(hub, "N/123/solarcharger/290/History/Daily/1/MaxPower", '{"value": 2}')
    await finalize_injection(hub)

    # Validate that the device has the metric we published
    device = hub.devices["solarcharger_290"]
    assert len(device._metrics) == 2, f"Expected 2 metrics, got {len(device._metrics)}"

    metric = device.get_metric("solarcharger_max_power_today")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 1, f"Expected metric value to be 1, got {metric.value}"

    metric = device.get_metric("solarcharger_max_power_yesterday")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 2, f"Expected metric value to be 2, got {metric.value}"


@pytest.mark.asyncio
async def test_parameterized_topic_with_shared_map_key():
    """Test that topics with a named placeholder (e.g. {mppt_id}) are matched correctly
    when they share a topic-map key with another descriptor (e.g. Daily/0 vs Daily/1).
    Previously match_from_list only did exact matching, so {mppt_id} never matched a
    concrete value like 0 and the message was silently dropped."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/multi/0/History/Daily/0/Pv/0/Yield", '{"value": 9.5}')
    await inject_message(hub, "N/123/multi/0/History/Daily/0/Pv/1/Yield", '{"value": 2.5}')
    await inject_message(hub, "N/123/multi/0/History/Daily/1/Pv/0/Yield", '{"value": 7.0}')
    await finalize_injection(hub)

    device = hub.devices["multi_0"]
    metric = device.get_metric("multi_mppt_0_yield_today")
    assert metric is not None, "multi_mppt_0_yield_today should be created"
    assert metric.value == 9.5

    metric = device.get_metric("multi_mppt_1_yield_today")
    assert metric is not None, "multi_mppt_1_yield_today should be created"
    assert metric.value == 2.5

    metric = device.get_metric("multi_mppt_0_yield_yesterday")
    assert metric is not None, "multi_mppt_0_yield_yesterday should be created"
    assert metric.value == 7.0


def test_expend_topics():
    """Test that the Hub correctly handles switch SwitchableOutput topic with wildcard placeholder."""
    descriptor = next(
        (t for t in topics if t.topic == "N/{installation_id}/switch/{device_id}/SwitchableOutput/{output}/State"), None
    )
    assert descriptor is not None, "TopicDescriptor with the specified topic not found"
    assert descriptor.sub_device_key == "output", "sub_device_key should be 'output'"

    # Wildcard {output} should NOT be expanded (no range pattern)
    expanded = Hub.expand_topic_list([descriptor])
    assert len(expanded) == 1, f"Expected 1 topic (no expansion for wildcard), got {len(expanded)}"
    assert expanded[0].topic == "N/{installation_id}/switch/{device_id}/SwitchableOutput/{output}/State"
    assert expanded[0].sub_device_key == "output", "sub_device_key should be preserved"


@pytest.mark.asyncio
async def test_expend_message():
    """Test that the Hub correctly creates sub-devices for switch SwitchableOutput topics."""
    hub: Hub = await create_mocked_hub()

    # Inject messages — real MQTT uses plain numbers for output IDs
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/State", '{"value": 1}')
    await finalize_injection(hub)

    # Validate that the sub-device has the metric we published
    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_state")
    assert metric is not None, "Metric should exist in the device"
    assert metric.generic_short_id == "switch_{output}_state"
    assert metric.key_values["output"] == "2"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be GenericOnOff.ON, got {metric.value}"
    assert device.parent_device is not None, "Sub-device should have a parent"
    assert device.parent_device.unique_id == "system_0", (
        f"Parent should be system_0 (skipping empty switch_170), got {device.parent_device.unique_id}"
    )


@pytest.mark.asyncio
async def test_expend_message_2():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/battery/170/Voltages/Cell3", '{"value": 3.331}')
    await finalize_injection(hub)

    # Validate that the device has the metric we published
    device = hub.devices["battery_170"]
    metric = device.get_metric("battery_cell_3_voltage")
    assert metric is not None, "Metric should exist in the device"
    assert metric.generic_short_id == "battery_cell_{cell_id}_voltage"
    assert metric.key_values["cell_id"] == "3"
    assert metric.value == 3.331, f"Expected metric value to be 3.331, got {metric.value}"
    assert metric.generic_name == "Cell {cell_id} voltage", (
        f"Expected metric generic_name to be 'Cell {{cell_id}} voltage', got {metric.generic_name}"
    )


@pytest.mark.asyncio
async def test_same_message_events_none():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}')
    await finalize_injection(hub, False)

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 42, f"Expected metric value to be 42, got {metric.value}"
    metric.on_update = MagicMock()

    # Inject the same message again
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}')
    assert metric.on_update.call_count == 1, "on_update should be called for the first time"
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}')
    assert metric.on_update.call_count == 2, "on_update should be called for the new value"
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}')
    assert metric.on_update.call_count == 2, "on_update should not be called for the same value"
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 44}')
    assert metric.on_update.call_count == 3, "on_update should be called for the latest value change"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_same_message_events_zero():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub(update_frequency_seconds=0)

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}')
    await finalize_injection(hub, False)

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 42, f"Expected metric value to be 42, got {metric.value}"
    metric.on_update = MagicMock()

    # Inject the same message again
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}')
    assert metric.on_update.call_count == 1, "on_update should be called for the same value"
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}')
    assert metric.on_update.call_count == 2, "on_update should be called for the new value"

    await hub_disconnect(hub)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_same_message_events_five(mock_time: MagicMock) -> None:
    """Test that the Hub correctly updates its internal state based on MQTT messages."""

    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds=5)

    mock_time.return_value = 10

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    await finalize_injection(hub, False, mock_time)

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 42, f"Expected metric value to be 42, got {metric.value}"
    metric.on_update = MagicMock()

    # Inject the same message again
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    assert metric.on_update.call_count == 1, (
        "on_update should be called for the same value as this is the first notification"
    )

    # Inject the same message again
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    assert metric.on_update.call_count == 1, (
        "on_update should not be called for the same value as the clock did not move"
    )

    mock_time.return_value = 20

    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    assert metric.on_update.call_count == 2, "on_update should be called after frequency elapsed"

    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}', mock_time)
    assert metric.on_update.call_count == 2, "on_update should not be called for the new value"

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_update_interval_override_per_metric(mock_time: MagicMock) -> None:
    """Test that a per-metric interval override takes effect without changing other metrics."""

    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds=30)

    mock_time.return_value = 10
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 1}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L2/Power", '{"value": 1}', mock_time)
    await finalize_injection(hub, False, mock_time)

    device = hub.devices["grid_30"]
    fast = device.get_metric("grid_power_l1")
    slow = device.get_metric("grid_power_l2")
    assert fast is not None
    assert slow is not None
    assert fast.update_interval_seconds == 30
    fast.update_interval_seconds = 1
    assert fast.update_interval_seconds == 1
    assert slow.update_interval_seconds == 30, "Other metrics keep the hub-wide interval"
    fast.on_update = MagicMock()
    slow.on_update = MagicMock()

    # First notification after registering the callback
    mock_time.return_value = 11
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 2}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L2/Power", '{"value": 2}', mock_time)
    fast_calls = fast.on_update.call_count
    slow_calls = slow.on_update.call_count

    # Within one second: the fast metric is throttled as well
    mock_time.return_value = 11.5
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 3}', mock_time)
    assert fast.on_update.call_count == fast_calls

    # After one second the fast metric notifies, the slow one still waits for 30 seconds
    mock_time.return_value = 12.5
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 4}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L2/Power", '{"value": 4}', mock_time)
    assert fast.on_update.call_count == fast_calls + 1
    assert slow.on_update.call_count == slow_calls

    for invalid in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="must be None or a finite number >= 0"):
            fast.update_interval_seconds = invalid  # type: ignore[assignment]
    assert fast.update_interval_seconds == 1, "Invalid values leave the override unchanged"

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_same_message_events_auto(mock_time: MagicMock) -> None:
    """Test per-metric-type update intervals when update_frequency_seconds is "auto"."""

    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds="auto")

    mock_time.return_value = 10

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 100}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}', mock_time)
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}', mock_time)
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}', mock_time)
    await finalize_injection(hub, False, mock_time)

    # Validate that the device has the metrics we published
    device = hub.devices["grid_30"]
    power_metric = device.get_metric("grid_power_l1")
    energy_metric = device.get_metric("grid_energy_forward_l1")
    location_metric = hub.devices["gps_5"].get_metric("gps_location")
    assert power_metric is not None, "Power metric should exist in the device"
    assert energy_metric is not None, "Energy metric should exist in the device"
    assert location_metric is not None, "Location metric should exist in the GPS device"
    assert power_metric.update_interval_seconds == 5, "Power metrics should use the fast auto interval"
    assert energy_metric.update_interval_seconds == 30, "Energy metrics should use the default auto interval"
    assert location_metric.update_interval_seconds == 5, "Device trackers should use the fast auto interval"
    power_metric.on_update = MagicMock()
    energy_metric.on_update = MagicMock()

    mock_time.return_value = 11
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 101}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}', mock_time)
    assert power_metric.on_update.call_count == 1, "on_update should be called for the first notification"
    assert energy_metric.on_update.call_count == 1, "on_update should be called for the first notification"

    mock_time.return_value = 13
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 102}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 44}', mock_time)
    assert power_metric.on_update.call_count == 1, "on_update should not be called before the power interval elapsed"
    assert energy_metric.on_update.call_count == 1, "on_update should not be called before the energy interval elapsed"

    mock_time.return_value = 17
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 103}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 45}', mock_time)
    assert power_metric.on_update.call_count == 2, "on_update should be called after the power interval elapsed"
    assert energy_metric.on_update.call_count == 1, "on_update should not be called before the energy interval elapsed"

    mock_time.return_value = 45
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 104}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 46}', mock_time)
    assert power_metric.on_update.call_count == 3, "on_update should be called after the power interval elapsed"
    assert energy_metric.on_update.call_count == 2, "on_update should be called after the energy interval elapsed"

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_writable_metrics_are_not_throttled_in_auto_mode(mock_time: MagicMock) -> None:
    """Writable settings should notify each new confirmation even inside the auto interval."""
    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds="auto")

    mock_time.return_value = 10
    await inject_message(
        hub,
        "N/123/settings/0/Settings/CGwacs/AcPowerSetPoint",
        '{"max": 1000000, "min": -1000000, "value": 1860}',
        mock_time,
    )
    await finalize_injection(hub, False, mock_time)

    metric = hub.devices["system_0"].get_metric("system_ac_power_set_point")
    assert isinstance(metric, WritableMetric)
    assert metric.update_interval_seconds is None
    metric.on_update = MagicMock()

    topic = "N/123/settings/0/Settings/CGwacs/AcPowerSetPoint"
    mock_time.return_value = 11
    await inject_message(hub, topic, '{"value": 1860}', mock_time)
    metric.on_update.assert_called_once_with(metric, 1860)
    mock_time.return_value = 11.2
    await inject_message(hub, topic, '{"value": 1880}', mock_time)
    assert metric.on_update.call_count == 2
    metric.on_update.assert_called_with(metric, 1880)

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_writable_metric_cannot_be_rethrottled_by_override(mock_time: MagicMock) -> None:
    """Writable settings stay unthrottled even if an interval override is applied."""
    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds=0)
    topic = "N/123/settings/0/Settings/CGwacs/AcPowerSetPoint"
    mock_time.return_value = 10
    await inject_message(hub, topic, '{"max": 1000000, "min": -1000000, "value": 100}', mock_time)
    await finalize_injection(hub, False, mock_time)

    metric = hub.devices["system_0"].get_metric("system_ac_power_set_point")
    assert isinstance(metric, WritableMetric)
    with pytest.raises(ValueError, match="delay write confirmations"):
        metric.update_interval_seconds = 5
    assert metric.update_interval_seconds == 0
    metric.on_update = MagicMock()

    mock_time.return_value = 11
    await inject_message(hub, topic, '{"value": 200}', mock_time)
    await inject_message(hub, topic, '{"value": 200}', mock_time)
    assert metric.on_update.call_count == 2
    metric.update_interval_seconds = None
    await inject_message(hub, topic, '{"value": 200}', mock_time)
    assert metric.on_update.call_count == 2
    await inject_message(hub, topic, '{"value": 300}', mock_time)
    assert metric.on_update.call_count == 3
    metric.on_update.assert_called_with(metric, 300)

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_same_message_events_auto_unthrottled(mock_time: MagicMock) -> None:
    """Test that "auto_unthrottled" removes the time limit for fast-changing metrics."""

    mock_time.return_value = 0.0
    hub: Hub = await create_mocked_hub(update_frequency_seconds="auto_unthrottled")

    mock_time.return_value = 10

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 100}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}', mock_time)
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}', mock_time)
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}', mock_time)
    await finalize_injection(hub, False, mock_time)

    # Validate that the device has the metrics we published
    device = hub.devices["grid_30"]
    power_metric = device.get_metric("grid_power_l1")
    energy_metric = device.get_metric("grid_energy_forward_l1")
    location_metric = hub.devices["gps_5"].get_metric("gps_location")
    assert power_metric is not None, "Power metric should exist in the device"
    assert energy_metric is not None, "Energy metric should exist in the device"
    assert location_metric is not None, "Location metric should exist in the GPS device"
    assert power_metric.update_interval_seconds is None, "Power metrics should have no time limit"
    assert energy_metric.update_interval_seconds == 30, "Energy metrics should use the default auto interval"
    assert location_metric.update_interval_seconds is None, "Device trackers should have no time limit"
    power_metric.on_update = MagicMock()
    energy_metric.on_update = MagicMock()

    mock_time.return_value = 11
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 101}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}', mock_time)
    assert power_metric.on_update.call_count == 1, "on_update should be called for the first notification"
    assert energy_metric.on_update.call_count == 1, "on_update should be called for the first notification"

    mock_time.return_value = 12
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 102}', mock_time)
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 44}', mock_time)
    assert power_metric.on_update.call_count == 2, "on_update should be called on every power value change"
    assert energy_metric.on_update.call_count == 1, "on_update should not be called before the energy interval elapsed"

    mock_time.return_value = 13
    await inject_message(hub, "N/123/grid/30/Ac/L1/Power", '{"value": 102}', mock_time)
    assert power_metric.on_update.call_count == 2, "on_update should not be called when the power value is unchanged"

    mock_time.return_value = 45
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 45}', mock_time)
    assert energy_metric.on_update.call_count == 2, "on_update should be called after the energy interval elapsed"

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
async def test_invalid_update_frequency():
    """Test that the Hub rejects invalid update_frequency_seconds values."""
    with pytest.raises(ValueError, match="update_frequency_seconds"):
        Hub(
            host="localhost",
            port=1883,
            username=None,
            password=None,
            use_ssl=False,
            update_frequency_seconds="fast",  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_metric_keepalive_update_frequency_5(mock_time: MagicMock) -> None:
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    mock_time.return_value = 0
    hub: Hub = await create_mocked_hub(update_frequency_seconds=5)

    mock_time.return_value = 10

    # Inject 1st message to generate the metric
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 10}', mock_time)
    await finalize_injection(hub, False, mock_time)

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 10, f"Expected metric value to be 10, got {metric.value}"

    def on_metric_update(metric: Metric, value: object) -> None:
        logger.debug("Update: Metric=%s, value=%s", repr(metric), value)

    magic_mock = MagicMock(side_effect=on_metric_update)
    metric.on_update = magic_mock

    # injecting first message which was suppose to trigger callback
    mock_time.return_value = 11
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 11}', mock_time)
    assert metric.on_update.call_count == 1, "on_update should be called for the 1st update"
    magic_mock.assert_called_with(metric, 11)

    # injecting 2nd message which suppose to trigger nothing as of the update frequency
    mock_time.return_value = 12
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 12}', mock_time)
    assert metric.on_update.call_count == 1, (
        "on_update should not be called again as the update frequency did not elapse"
    )

    # Invalidate all metrics by simulating mqtt disconnect
    mock_time.return_value = 13
    hub._on_connect_fail(hub._client, None)

    mock_time.return_value = 140  # We force invalidation after 2 minutes of disconnect
    hub._on_connect_fail(hub._client, None)

    await sleep_short(mock_time)
    assert metric.on_update.call_count == 2, "on_update should be called as metric becomes unavailable"
    magic_mock.assert_called_with(metric, 12)
    assert metric.available is False

    mock_time.return_value = 77
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 77}', mock_time)
    assert metric.on_update.call_count == 3, "on_update should be called as metric updates back to value"
    magic_mock.assert_called_with(metric, 77)

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_metric_keepalive_update_frequency_none(mock_time: MagicMock) -> None:
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    mock_time.return_value = 0
    hub: Hub = await create_mocked_hub()

    mock_time.return_value = 10

    # Inject 1st message to generate the metric
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 10}', mock_time)
    await finalize_injection(hub, False, mock_time)

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 10, f"Expected metric value to be 10, got {metric.value}"

    def on_metric_update(metric: Metric, value: object) -> None:
        logger.debug("Update: Metric=%s, value=%s", repr(metric), value)

    magic_mock = MagicMock(side_effect=on_metric_update)
    metric.on_update = magic_mock

    # injecting first message which was suppose to trigger callback
    mock_time.return_value = 11
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 11}', mock_time)
    assert metric.on_update.call_count == 1, "on_update should be called for the 1st update"
    magic_mock.assert_called_with(metric, 11)

    # injecting 2nd message which suppose to trigger nothing as of the update frequency
    mock_time.return_value = 12
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 12}', mock_time)
    assert metric.on_update.call_count == 2, "on_update should be called again as value changed"

    mock_time.return_value = 13
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 12}', mock_time)
    assert metric.on_update.call_count == 2, "on_update should not be called again as value didnt changed"

    # Invalidate all metrics by simulating mqtt disconnect
    mock_time.return_value = 13
    hub._on_connect_fail(hub._client, None)

    mock_time.return_value = 140  # We force invalidation after 2 minutes of disconnect
    hub._on_connect_fail(hub._client, None)

    await sleep_short(mock_time)
    assert metric.on_update.call_count == 3, "on_update should be called as metric becomes unavailable"
    magic_mock.assert_called_with(metric, 12)
    assert metric.available is False

    mock_time.return_value = 77
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 77}', mock_time)
    assert metric.on_update.call_count == 4, "on_update should be called as metric updates back to value"
    magic_mock.assert_called_with(metric, 77)

    await hub_disconnect(hub, mock_time)


@pytest.mark.parametrize(
    ("version", "expected_version"),
    [
        ("v3.90", (3, 90)),
        ("v3.90.1", (3, 90)),
        ("v3.90.1.2", (3, 90)),
        ("v3.90.custom", (3, 90)),
        ("v3.90-beta9", (3, 90)),
        ("v3.90.1-beta9", (3, 90)),
        ("v3.90-rc1", (3, 90)),
        ("v3.70~15", (3, 70)),
        ("v3.40-beta1", (3, 40)),
        ("v3.50-beta1", (3, 50)),
    ],
)
def test_parse_firmware_version(version: str, expected_version: tuple[int, int]) -> None:
    assert _parse_firmware_version(version) == expected_version


@pytest.mark.parametrize("version", ["", "invalid", "vnot-a-version", "3.90", "v3", "v3.", "v3..90", "v3.unknown"])
def test_parse_firmware_version_invalid(version: str) -> None:
    with pytest.raises(ValueError, match="Firmware version format not recognized"):
        _parse_firmware_version(version)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "expected_version"),
    [("v3.90-beta9", (3, 90)), ("v3.40-beta1", (3, 40))],
)
async def test_firmware_version_parsing(
    version: str, expected_version: tuple[int, ...], caplog: pytest.LogCaptureFixture
) -> None:
    """Firmware suffixes must not cause repeated detection errors on full publishes."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="123")
    hub._loop = asyncio.get_running_loop()
    caplog.set_level(logging.INFO, logger="victron_mqtt.hub")
    hub._handle_normal_message(
        "N/123/platform/0/Firmware/Installed/Version",
        json.dumps({"value": version}),
        logger.debug,
    )

    hub._handle_full_publish_message(skip_validation=True)
    assert hub._firmware_version == expected_version
    hub._handle_full_publish_message(json.dumps({"full-publish-completed-echo": hub._client_id}))
    assert hub._firmware_version == expected_version

    version_records = [
        record
        for record in caplog.records
        if record.name == "victron_mqtt.hub" and record.getMessage().startswith("Firmware version")
    ]
    assert len(version_records) == 1
    expected_level = logging.WARNING if expected_version < MINIMUM_FULLY_SUPPORTED_VERSION else logging.INFO
    assert version_records[0].levelno == expected_level
    assert version in version_records[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_version", [None, "invalid", "vnot-a-version"])
@pytest.mark.parametrize(
    ("resolved_version", "expected_version"),
    [("v3.81", (3, 81)), ("v3.70~15", (3, 70)), ("v3.40", (3, 40)), ("v3.90-beta9", (3, 90))],
)
async def test_firmware_version_retried_until_resolved(
    initial_version: str | None, resolved_version: str, expected_version: tuple[int, ...]
) -> None:
    """Issue #139: an early full publish must not permanently consume firmware detection."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="123")
    hub._loop = asyncio.get_running_loop()
    version_topic = "N/123/platform/0/Firmware/Installed/Version"
    if initial_version is not None:
        hub._handle_normal_message(version_topic, json.dumps({"value": initial_version}), logger.debug)

    hub._handle_full_publish_message(skip_validation=True)
    assert hub._first_full_publish is False
    assert hub._firmware_version == ()

    hub._handle_normal_message(version_topic, json.dumps({"value": resolved_version}), logger.debug)
    hub._handle_full_publish_message(json.dumps({"full-publish-completed-echo": hub._client_id}))
    assert hub._firmware_version == expected_version


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("firmware_version", "maintenance_enabled"),
    [
        (None, True),
        ("v3.40", False),
        ("v3.50", True),
        ("v3.81", True),
        ("v3.40-beta1", False),
        ("v3.90-beta9", True),
    ],
)
@pytest.mark.parametrize("refresh_on_republish", [False, True])
async def test_keepalive_loop_firmware_staleness_policy(
    firmware_version: str | None, maintenance_enabled: bool, refresh_on_republish: bool
) -> None:
    """Unknown firmware keeps the safety net active; only known old firmware disables it."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="123")
    hub._loop = asyncio.get_running_loop()
    metric_topic = "N/123/grid/30/Ac/L1/Energy/Forward"
    metric_payload = '{"value": 10}'

    with patch("victron_mqtt.hub.time.monotonic", return_value=100.0) as mock_time:
        hub._handle_normal_message(metric_topic, metric_payload, logger.debug)
        if firmware_version is not None:
            hub._handle_normal_message(
                "N/123/platform/0/Firmware/Installed/Version",
                json.dumps({"value": firmware_version}),
                logger.debug,
            )
        hub._handle_full_publish_message(skip_validation=True)
        metric = hub._all_metrics["grid_30_grid_energy_forward_l1"]
        assert metric.available is True
        if firmware_version is None:
            assert hub._firmware_version == ()
        else:
            assert bool(hub._firmware_version) is True

        ticks = 0
        total_ticks = (STALE_METRIC_TIMEOUT_SECONDS // 60 + 1) * 2

        async def advance_time(delay: float) -> None:
            nonlocal ticks
            assert delay == 30
            if ticks * 30 <= STALE_METRIC_TIMEOUT_SECONDS:
                assert metric.available is True
            if ticks == total_ticks:
                raise asyncio.CancelledError
            ticks += 1
            mock_time.return_value += delay

        def send_keepalive(force: bool = False) -> None:
            if force and refresh_on_republish:
                hub._handle_normal_message(metric_topic, metric_payload, logger.debug)

        with (
            patch.object(hub, "_keepalive", side_effect=send_keepalive) as keepalive,
            patch.object(hub, "_keepalive_metrics", wraps=hub._keepalive_metrics) as maintenance,
            patch("victron_mqtt.hub.asyncio.sleep", side_effect=advance_time),
            pytest.raises(asyncio.CancelledError),
        ):
            await hub._keepalive_loop()

        maintenance_calls = total_ticks // 2 if maintenance_enabled else 0
        assert maintenance.call_args_list == [call(stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)] * maintenance_calls
        forced_calls = total_ticks // FULL_REPUBLISH_STALENESS_INTERVAL_CYCLES if maintenance_enabled else 0
        assert keepalive.call_args_list.count(call(force=True)) == forced_calls
        assert metric.available is (not maintenance_enabled or refresh_on_republish)
        assert metric.value == 10


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_metric_goes_unavailable_when_source_stops_publishing(mock_time: MagicMock) -> None:
    """Issue #454: a metric that stops being published while the broker stays connected
    must become unavailable once it has been silent for longer than the stale timeout."""
    mock_time.return_value = 0
    hub: Hub = await create_mocked_hub()

    mock_time.return_value = 10
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 10}', mock_time)
    await finalize_injection(hub, disconnect=False, mock_time=mock_time)
    # Use a known supported version for this direct metric-maintenance test.
    hub._firmware_version = MINIMUM_FULLY_SUPPORTED_VERSION

    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 10, f"Expected metric value to be 10, got {metric.value}"

    magic_mock = MagicMock()
    metric.on_update = magic_mock

    # Well within the stale timeout -> metric stays available.
    mock_time.return_value = 100
    hub._keepalive_metrics(stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
    await sleep_short(mock_time)
    assert metric.value == 10, "Metric should remain available before the stale timeout elapses"

    # Beyond the stale timeout with no new data and no broker disconnect -> unavailable.
    mock_time.return_value = 10 + STALE_METRIC_TIMEOUT_SECONDS + 1
    hub._keepalive_metrics(stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
    await sleep_short(mock_time)
    assert metric.value == 10, "Metric should retain its last value when its source stops publishing"
    assert metric.available is False
    magic_mock.assert_called_with(metric, 10)

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.metric.time.monotonic")
async def test_metric_stays_available_when_source_keeps_publishing(mock_time: MagicMock) -> None:
    """A metric that keeps being refreshed within the stale timeout stays available."""
    mock_time.return_value = 0
    hub: Hub = await create_mocked_hub()

    mock_time.return_value = 10
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 10}', mock_time)
    await finalize_injection(hub, disconnect=False, mock_time=mock_time)
    hub._firmware_version = MINIMUM_FULLY_SUPPORTED_VERSION

    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"

    # Source republishes its value, refreshing last_seen.
    mock_time.return_value = 300
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 11}', mock_time)

    # A stale check just under the timeout since the last update -> metric stays available.
    mock_time.return_value = 300 + STALE_METRIC_TIMEOUT_SECONDS - 1
    hub._keepalive_metrics(stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
    await sleep_short(mock_time)
    assert metric.value == 11, "Metric should stay available while the source keeps publishing"

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
async def test_existing_installation_id():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub(installation_id="custom-id")

    # Inject messages after the event is set
    await inject_message(hub, "N/custom-id/switch/170/SwitchableOutput/2/State", '{"value": 1}')
    await finalize_injection(hub)

    assert hub.installation_id == "custom-id"
    # Validate that the sub-device has the metric we published
    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_state")
    assert metric is not None, "Metric should exist in the device"
    assert metric.generic_short_id == "switch_{output}_state"
    assert metric.key_values["output"] == "2"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be GenericOnOff.ON, got {metric.value}"


@pytest.mark.asyncio
async def test_multiple_hubs():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub1: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub1, "N/123/switch/170/SwitchableOutput/2/State", '{"value": 1}')
    await finalize_injection(hub1, disconnect=False)

    # Validate that the sub-device has the metric we published
    device1 = hub1.devices["switch_170_output_2"]
    metric1 = device1.get_metric("switch_2_state")
    assert metric1 is not None, "Metric should exist in the device"
    assert metric1.generic_short_id == "switch_{output}_state"
    assert metric1.key_values["output"] == "2"
    assert metric1.value == GenericOnOff.ON, f"Expected metric value to be GenericOnOff.ON, got {metric1.value}"

    hub2: Hub = await create_mocked_hub(installation_id="123")
    # Inject messages after the event is set
    await inject_message(hub2, "N/123/switch/170/SwitchableOutput/2/State", '{"value": 0}')
    await finalize_injection(hub2, disconnect=False)

    # Validate the Hub's state
    assert len(hub2.devices) == 1, f"Expected 1 device, got {len(hub2.devices)}"

    # Validate that the sub-device has the metric we published
    device2 = hub2.devices["switch_170_output_2"]
    metric2 = device2.get_metric("switch_2_state")
    assert metric2 is not None, "Metric should exist in the device"
    assert metric2.generic_short_id == "switch_{output}_state"
    assert metric2.key_values["output"] == "2"
    assert metric2.value == GenericOnOff.OFF, f"Expected metric value to be GenericOnOff.OFF, got {metric2.value}"

    await hub_disconnect(hub2)
    await hub_disconnect(hub1)


@pytest.mark.asyncio
async def test_float_precision():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 1.1234}')
    await finalize_injection(hub)

    # Validate that the device has the metric we published
    device = hub.devices["system_170"]
    metric = device.get_metric("system_dc_consumption")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 1.1, f"Expected metric value to be 1.1, got {metric.value}"


@pytest.mark.asyncio
async def test_float_precision_none():
    """Test that float metrics with precision=None preserve full precision."""
    hub: Hub = await create_mocked_hub()

    # gps_latitude has precision=None (hidden, but still stored internally)
    await inject_message(hub, "N/123/gps/170/Position/Latitude", '{"value": 1.0123456789}')
    await finalize_injection(hub)

    # Access via internal metrics since gps_latitude is hidden
    metric = hub._all_metrics.get("gps_170_gps_latitude")
    assert metric is not None, "Metric should exist internally"
    assert metric.value == 1.0123456789, f"Expected full precision, got {metric.value}"


@pytest.mark.asyncio
async def test_new_metric(caplog: pytest.LogCaptureFixture):
    """Test that the Hub correctly triggers the on_new_metric callback."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)
    discovered_snapshots: dict[str, tuple[MetricValue, bool]] = {}
    caplog.set_level(logging.DEBUG, logger="victron_mqtt.hub")

    # Mock the on_new_metric callback
    def on_new_metric_mock(hub: Hub, device: object, metric: Metric) -> None:
        logger.debug("New metric added: Hub=%s, Device=%s, Metric=%s", hub, device, repr(metric))
        discovered_snapshots[metric.unique_id] = (metric.value, metric.available)

    mock_on_new_metric = MagicMock(side_effect=on_new_metric_mock)
    hub.on_new_metric = mock_on_new_metric

    # Inject messages after the event is set
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 1.1234}')
    await inject_message(
        hub, "N/123/system/170/Dc/Battery/Power", '{"value": 120}'
    )  # Will generate also formula metrics.
    await inject_message(hub, "N/123/gps/170/NrOfSatellites", '{"value": 8}')
    await finalize_injection(hub, disconnect=False)

    # Validate that the on_new_metric callback was called
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_consumption")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_power")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["gps_170"], hub.devices["gps_170"].get_metric("gps_nrofsatellites")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_charge_energy")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_discharge_energy")
    )
    assert mock_on_new_metric.call_count == 5, (
        f"on_new_metric should be called exactly 5 times, got {mock_on_new_metric.call_count}"
    )

    # Check that we got the callback only once
    hub._keepalive()
    # Wait for the callback to be triggered
    await sleep_short()
    assert mock_on_new_metric.call_count == 5, "on_new_metric should be called exactly 5 times"

    # Validate that the device has the metric we published
    device = hub.devices["system_170"]
    metric = device.get_metric("system_dc_consumption")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 1.1, f"Expected metric value to be 1.1, got {metric.value}"
    assert discovered_snapshots[metric.unique_id] == (1.1, True)
    assert (
        "Scheduling on_new_metric callback for system_170_system_dc_consumption: value=1.1, available=True"
        in caplog.text
    )
    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_new_metric_system_callbacks_first():
    """System device callbacks should be triggered before other device callbacks."""
    hub: Hub = await create_mocked_hub()

    callback_device_ids: list[str] = []

    def on_new_metric_mock(_hub: Hub, device: Device, _metric: Metric) -> None:
        callback_device_ids.append(str(device.unique_id))

    hub.on_new_metric = MagicMock(side_effect=on_new_metric_mock)

    # Inject a non-system metric first, then a system metric.
    await inject_message(hub, "N/123/gps/170/NrOfSatellites", '{"value": 8}')
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 1.1234}')
    await finalize_injection(hub, disconnect=False)

    assert callback_device_ids == ["system_170", "gps_170"], "System metrics should be dispatched first"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_new_metric_duplicate_messages():
    """Test that the Hub correctly triggers the on_new_metric callback."""
    hub: Hub = await create_mocked_hub()

    # Mock the on_new_metric callback
    def on_new_metric_mock(hub: Hub, device: object, metric: Metric) -> None:
        logger.debug("New metric added: Hub=%s, Device=%s, Metric=%s", hub, device, repr(metric))

    mock_on_new_metric = MagicMock(side_effect=on_new_metric_mock)
    hub.on_new_metric = mock_on_new_metric

    # Inject 2 same messages, we expect to get only one metric out of it
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 1}')
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 2}')
    await finalize_injection(hub, disconnect=False)

    # Validate that the on_new_metric callback was called
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_consumption")
    )
    assert mock_on_new_metric.call_count == 1, "on_new_metric should be called exactly 1 time"

    # Check that we got the callback only once
    hub._keepalive()
    # Wait for the callback to be triggered
    await sleep_short()
    assert mock_on_new_metric.call_count == 1, "on_new_metric should be called exactly 1 time"

    # Validate that the device has the metric we published
    device = hub.devices["system_170"]
    assert len(device.metrics) == 1, "Device should have exactly 1 metric"
    metric = device.get_metric("system_dc_consumption")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 2, f"Expected metric value to be 2, got {metric.value}"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_new_metric_duplicate_formula_messages():
    """Test that the Hub correctly triggers the on_new_metric callback."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Mock the on_new_metric callback
    def on_new_metric_mock(hub: Hub, device: object, metric: Metric) -> None:
        logger.debug("New metric added: Hub=%s, Device=%s, Metric=%s", hub, device, repr(metric))

    mock_on_new_metric = MagicMock(side_effect=on_new_metric_mock)
    hub.on_new_metric = mock_on_new_metric

    # Inject 1st message to generate formula metric
    await inject_message(
        hub, "N/123/system/170/Dc/Battery/Power", '{"value": 120}'
    )  # Will generate also formula metrics.
    await finalize_injection(hub, disconnect=False)

    # Validate that the on_new_metric callback was called
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_power")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_charge_energy")
    )
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["system_170"], hub.devices["system_170"].get_metric("system_dc_battery_discharge_energy")
    )
    assert mock_on_new_metric.call_count == 3, "on_new_metric should be called exactly 3 times"

    # Check that we got the callback only once
    hub._keepalive()
    # Wait for the callback to be triggered
    await sleep_short()
    assert mock_on_new_metric.call_count == 3, "on_new_metric should be called exactly 3 times"

    # Inject another message. Should generate this but not the formula metrics again
    await inject_message(hub, "N/123/gps/170/NrOfSatellites", '{"value": 8}')
    await finalize_injection(hub, disconnect=False)

    # Check that we got the callback only once
    hub._keepalive()
    # Wait for the callback to be triggered
    await sleep_short()
    mock_on_new_metric.assert_any_call(
        hub, hub.devices["gps_170"], hub.devices["gps_170"].get_metric("gps_nrofsatellites")
    )
    assert mock_on_new_metric.call_count == 4, "on_new_metric should be called exactly 4 times"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_gps_location_formula():
    """Test that the GPS location formula combines latitude and longitude into a GpsLocation,
    and updates correctly when new coordinates arrive."""
    hub: Hub = await create_mocked_hub()

    callback_values: list[object] = []

    def on_new_metric_mock(_hub: Hub, _device: object, metric: Metric) -> None:
        callback_values.append(metric.value)

    hub.on_new_metric = MagicMock(side_effect=on_new_metric_mock)

    # Initial location with all GPS fields
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await inject_message(hub, "N/123/gps/5/Altitude", '{"value": 260.5}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 45.0}')
    await inject_message(hub, "N/123/gps/5/Speed", '{"value": 12.5}')
    await finalize_injection(hub, disconnect=False)

    # The formula metric should be created on the GPS device
    device = hub.devices["gps_5"]
    location_metric = device.get_metric("gps_location")
    assert location_metric is not None, "GPS location formula metric should exist"
    assert location_metric.metric_kind == MetricKind.DEVICE_TRACKER
    assert location_metric.metric_type == MetricType.LOCATION
    assert isinstance(location_metric.value, GpsLocation)
    assert location_metric.value.latitude == 51.5074
    assert location_metric.value.longitude == -0.1278
    assert location_metric.value.altitude == 260.5
    assert location_metric.value.course == 45.0
    assert location_metric.value.speed == 12.5

    # Verify the formula metric triggered the callback
    gps_callbacks = [v for v in callback_values if isinstance(v, GpsLocation)]
    assert len(gps_callbacks) == 1, f"Expected 1 GpsLocation callback, got {len(gps_callbacks)}"
    assert gps_callbacks[0].latitude == 51.5074

    # Register on_update to track subsequent value changes
    update_values: list[GpsLocation] = []

    def track_location_update(_metric: Metric, value: MetricValue) -> None:
        assert isinstance(value, GpsLocation)
        update_values.append(value)

    location_metric.on_update = track_location_update

    # Update latitude only — formula should recalculate with new lat + old lon
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 48.8566}')
    await sleep_short()

    updated_location = location_metric.value
    assert isinstance(updated_location, GpsLocation)
    assert updated_location.latitude == 48.8566, f"Expected updated latitude, got {updated_location.latitude}"
    assert updated_location.longitude == -0.1278, "Longitude should remain unchanged"
    assert len(update_values) == 1, f"Expected 1 on_update call, got {len(update_values)}"
    assert isinstance(update_values[0], GpsLocation)
    assert update_values[0].latitude == 48.8566

    # Update longitude — formula should recalculate again
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": 2.3522}')
    await sleep_short()

    updated_location = location_metric.value
    assert isinstance(updated_location, GpsLocation)
    assert updated_location.latitude == 48.8566
    assert updated_location.longitude == 2.3522, f"Expected updated longitude, got {updated_location.longitude}"
    assert len(update_values) == 2, f"Expected 2 on_update calls, got {len(update_values)}"
    assert update_values[1].longitude == 2.3522

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_gps_location_utc_time():
    """Receiver time alone updates a stationary tracker, including at midnight."""
    hub = await create_mocked_hub()
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["gps_5"]
    tracker = device.get_metric("gps_location")
    assert tracker is not None
    assert tracker.value == GpsLocation(51.5074, -0.1278)

    await inject_message(hub, "N/123/gps/5/UtcTime", '{"value": 86399999}')
    await finalize_injection(hub, disconnect=False)
    assert tracker.value == GpsLocation(51.5074, -0.1278, utc_time=86_399_999)
    assert "gps_utc_time" not in {metric.short_id for metric in device.metrics}

    on_update = MagicMock()
    tracker.on_update = on_update
    await inject_message(hub, "N/123/gps/5/UtcTime", '{"value": 0}')
    await sleep_short()
    on_update.assert_called_once_with(tracker, GpsLocation(51.5074, -0.1278, utc_time=0))

    await inject_message(hub, "N/123/gps/5/UtcTime", '{"value": null}')
    assert tracker.value == GpsLocation(51.5074, -0.1278)
    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_gps_location_formula_with_null_course():
    """Test that gps_location still resolves when Course is null."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await inject_message(hub, "N/123/gps/5/Altitude", '{"value": 260.5}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": null}')
    await inject_message(hub, "N/123/gps/5/Speed", '{"value": 12.5}')
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["gps_5"]
    location_metric = device.get_metric("gps_location")
    assert location_metric is not None, "GPS location formula metric should exist even when Course is null"
    location = location_metric.value
    assert isinstance(location, GpsLocation)
    assert location.latitude == 51.5074
    assert location.longitude == -0.1278
    assert location.altitude == 260.5
    assert location.course is None
    assert location.speed == 12.5

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_gps_location_formula_optional_dependency_arrives_late():
    """Test that optional gps dependencies can be attached after formula creation."""
    hub: Hub = await create_mocked_hub()

    # Create gps_location formula with required deps only.
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["gps_5"]
    location_metric = device.get_metric("gps_location")
    assert location_metric is not None
    location = location_metric.value
    assert isinstance(location, GpsLocation)
    assert location.course is None

    # Later optional dependency should be attached and recalculate the formula.
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 123.0}')
    await finalize_injection(hub, disconnect=False)

    location = location_metric.value
    assert isinstance(location, GpsLocation)
    assert location.course == 123.0

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_formula_propagates_required_dependency_availability():
    """Test required stale dependencies invalidate formulas while optional ones do not."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 123.0}')
    await finalize_injection(hub, disconnect=False)

    location_metric = hub.devices["gps_5"].get_metric("gps_location")
    latitude_metric = hub._all_metrics["gps_5_gps_latitude"]
    course_metric = hub._all_metrics["gps_5_gps_course"]
    assert location_metric is not None
    assert location_metric.available is True
    original_location = location_metric.value

    latitude_metric._keepalive(force_invalidate=True, log_debug=MagicMock())
    assert latitude_metric.value == 51.5074
    assert latitude_metric.available is False
    assert location_metric.value is original_location
    assert location_metric.available is False

    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    assert location_metric.available is True

    course_metric._keepalive(force_invalidate=True, log_debug=MagicMock())
    assert course_metric.value == 123.0
    assert course_metric.available is False
    assert location_metric.available is True
    location = location_metric.value
    assert isinstance(location, GpsLocation)
    assert location.course is None

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_gps_location_formula_partial():
    """Test that the GPS location formula does not resolve when only one coordinate is available."""
    hub: Hub = await create_mocked_hub()

    # Only inject latitude, no longitude
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await finalize_injection(hub)

    # The formula should not resolve since longitude dependency is missing
    device = hub.devices.get("gps_5")
    if device:
        location_metric = device.get_metric("gps_location")
        assert location_metric is None, "GPS location formula should not resolve with only one coordinate"


@pytest.mark.asyncio
async def test_gps_location_no_fix():
    """Test that the GPS location formula returns None when Fix=0 (no GPS fix)."""
    hub: Hub = await create_mocked_hub()

    # Inject all GPS fields but with Fix=0 (no fix)
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 0}')
    await inject_message(hub, "N/123/gps/5/Altitude", '{"value": 260.5}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 45.0}')
    await inject_message(hub, "N/123/gps/5/Speed", '{"value": 12.5}')
    await finalize_injection(hub, disconnect=False)

    # Formula should return None because there's no fix
    location_metric = hub._all_metrics.get("gps_5_gps_location")
    assert location_metric is not None, "Formula metric should exist internally"
    assert location_metric.value is None, f"GPS location should be None when no fix, got {location_metric.value}"

    # Now restore fix
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await sleep_short()

    assert isinstance(location_metric.value, GpsLocation), (
        f"GPS location should be GpsLocation after fix, got {location_metric.value}"
    )
    assert location_metric.value.latitude == 51.5074

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_hidden_metrics_not_in_public_api():
    """Test that hidden metrics are excluded from all public access points."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await inject_message(hub, "N/123/gps/5/Altitude", '{"value": 260.5}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 45.0}')
    await inject_message(hub, "N/123/gps/5/Speed", '{"value": 12.5}')
    await inject_message(hub, "N/123/gps/5/NrOfSatellites", '{"value": 8}')
    await finalize_injection(hub)

    device = hub.devices["gps_5"]

    # Hidden metrics should not appear in device.metrics
    visible_short_ids = [m.short_id for m in device.metrics]
    assert "gps_latitude" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_longitude" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_fix" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_altitude" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_course" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_speed" not in visible_short_ids, "Hidden metric should not be in device.metrics"
    assert "gps_nrofsatellites" in visible_short_ids, "Non-hidden metric should be in device.metrics"
    assert "gps_location" in visible_short_ids, "Formula metric should be in device.metrics"

    # Hidden metrics should not be returned by device.get_metric
    assert device.get_metric("gps_latitude") is None, "Hidden metric should not be returned by get_metric"
    assert device.get_metric("gps_longitude") is None, "Hidden metric should not be returned by get_metric"

    # Hidden metrics should not be returned by hub.get_metric
    assert hub.get_metric("gps_5_gps_latitude") is None, "Hidden metric should not be returned by hub.get_metric"

    # But they should exist internally for formula dependencies
    assert hub._all_metrics.get("gps_5_gps_latitude") is not None, "Hidden metric should exist internally"
    assert hub._all_metrics.get("gps_5_gps_longitude") is not None, "Hidden metric should exist internally"


@pytest.mark.asyncio
async def test_hidden_metrics_not_in_callback():
    """Test that hidden metrics do not trigger on_new_metric callback."""
    hub: Hub = await create_mocked_hub()

    callback_metrics: list[str] = []

    def on_new_metric_mock(_hub: Hub, _device: object, metric: Metric) -> None:
        callback_metrics.append(metric.short_id)

    hub.on_new_metric = MagicMock(side_effect=on_new_metric_mock)

    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await inject_message(hub, "N/123/gps/5/Position/Longitude", '{"value": -0.1278}')
    await inject_message(hub, "N/123/gps/5/Fix", '{"value": 1}')
    await inject_message(hub, "N/123/gps/5/Altitude", '{"value": 260.5}')
    await inject_message(hub, "N/123/gps/5/Course", '{"value": 45.0}')
    await inject_message(hub, "N/123/gps/5/Speed", '{"value": 12.5}')
    await inject_message(hub, "N/123/gps/5/NrOfSatellites", '{"value": 8}')
    await finalize_injection(hub)

    assert "gps_latitude" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_longitude" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_fix" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_altitude" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_course" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_speed" not in callback_metrics, "Hidden metric should not trigger callback"
    assert "gps_nrofsatellites" in callback_metrics, "Non-hidden metric should trigger callback"
    assert "gps_location" in callback_metrics, "Formula metric should trigger callback"


@pytest.mark.asyncio
async def test_empty_devices_not_notified():
    """Test that devices with no visible metrics and no children are not sent via on_new_device."""
    hub: Hub = await create_mocked_hub()

    notified_device_ids: list[str] = []

    def on_new_device_mock(_hub: Hub, device: Device) -> None:
        notified_device_ids.append(str(device.unique_id))

    hub.on_new_device = MagicMock(side_effect=on_new_device_mock)

    # Inject only hidden GPS metrics (lat+lon) — no visible metrics on the device
    await inject_message(hub, "N/123/gps/5/Position/Latitude", '{"value": 51.5074}')
    await finalize_injection(hub)

    # gps_5 has only hidden metrics and no children — should NOT be notified
    assert "gps_5" not in notified_device_ids, "Device with only hidden metrics and no children should not be notified"

    # Now inject a visible metric — device should appear
    await inject_message(hub, "N/123/gps/5/NrOfSatellites", '{"value": 8}')
    await finalize_injection(hub, disconnect=False)

    assert "gps_5" in notified_device_ids, "Device should be notified once it has visible metrics"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_empty_parent_device_skipped_in_notifications():
    """Test that a parent device with no metrics is skipped in notifications.

    Sub-devices connect to the grandparent (system_0) via parent_device,
    which automatically skips empty intermediate parents.
    """
    hub: Hub = await create_mocked_hub()

    notified_device_ids: list[str] = []

    def on_new_device_mock(_hub: Hub, device: Device) -> None:
        notified_device_ids.append(str(device.unique_id))

    hub.on_new_device = MagicMock(side_effect=on_new_device_mock)

    # Inject a sub-device metric — parent switch_10 has no metrics itself
    await inject_message(hub, "N/123/switch/10/SwitchableOutput/3/State", '{"value": 1}')
    await finalize_injection(hub)

    # Empty parent should NOT be notified (it has no metrics of its own)
    assert "switch_10" not in notified_device_ids, "Empty parent should be skipped in notifications"
    # Child should be notified
    assert "switch_10_output_3" in notified_device_ids, "Child device should be notified"

    # parent_device should skip the empty switch_10 and point to system_0
    device = hub.devices["switch_10_output_3"]
    assert device.parent_device is not None, "Sub-device should have a parent"
    assert device.parent_device.unique_id == "system_0", (
        f"Parent should be system_0 (skipping empty switch_10), got {device.parent_device.unique_id}"
    )


@pytest.mark.asyncio
# async def test_experimental_metrics_not_created_by_default():
#     """Ensure experimental topics do not create devices/metrics when operation_mode is not EXPERIMENTAL."""
#     hub: Hub = await create_mocked_hub()

#     # Inject an experimental topic (generator TodayRuntime is marked experimental in _victron_topics)
#     await inject_message(hub, "N/123/generator/170/TodayRuntime", '{"value": 100}')
#     await finalize_injection(hub)

#     # The experimental topic should not have created a device or metric
#     assert "generator_170" not in hub.devices, "Experimental topic should not create devices/metrics when operation_mode is not EXPERIMENTAL"

@pytest.mark.asyncio
async def test_experimental_metrics_created_when_needed():
    """Ensure experimental topics create devices/metrics when operation_mode is EXPERIMENTAL."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject an experimental topic (generator TodayRuntime is marked experimental in _victron_topics)
    await inject_message(hub, "N/123/generator/170/TodayRuntime", '{"value": 100}')
    await finalize_injection(hub)

    # The experimental topic should not have created a device or metric
    assert "generator_170" in hub.devices, (
        "Experimental topic should not create devices/metrics when operation_mode is not EXPERIMENTAL"
    )


@pytest.mark.asyncio
async def test_read_only_creates_plain_metrics():
    """Ensure that in READ_ONLY mode entities that are normally Switch/Number/Select are created as plain Metric."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.READ_ONLY)
    # Inject a topic that normally creates a Switch/Number (evcharger SetCurrent)
    await inject_message(hub, "N/123/evcharger/170/SetCurrent", '{"value": 100}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert "evcharger_170" in hub.devices, "Device should be created"
    device = hub.devices["evcharger_170"]
    metric = device.get_metric("evcharger_set_current")
    assert metric is not None, "Metric should exist in the device"
    assert not isinstance(metric, WritableMetric), "In READ_ONLY mode the metric should NOT be a WritableMetric"
    assert isinstance(metric, Metric), "In READ_ONLY mode the metric should be a plain Metric"


@pytest.mark.asyncio
async def test_publish():
    """Test that the Hub correctly publishes MQTT messages."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)
    mocked_client: MagicMock = hub._client  # type: ignore[assignment]

    # Clear any previous publish calls recorded by the mocked client
    if hasattr(mocked_client.publish, "reset_mock"):
        mocked_client.publish.reset_mock()

    # Call the publish helper which should result in an internal client.publish call
    hub.publish("generator_service_counter_reset", "170", 1)

    # Finalize injection to allow any keepalive/full-publish flows to complete
    await finalize_injection(hub)

    # Expected topic and payload
    expected_topic = "W/123/generator/170/ServiceCounterReset"
    expected_payload = '{"value": 1}'

    # Ensure the underlying client's publish was called with the expected values
    mocked_client.publish.assert_any_call(expected_topic, expected_payload)


@pytest.mark.asyncio
async def test_publish_topic_not_found():
    """Test that publishing to a non-existent topic raises TopicNotFoundError."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)
    mocked_client: MagicMock = hub._client  # type: ignore[assignment]

    # Clear any previous publish calls recorded by the mocked client
    if hasattr(mocked_client.publish, "reset_mock"):
        mocked_client.publish.reset_mock()

    # Call the publish helper which should result in an internal client.publish call
    with pytest.raises(TopicNotFoundError):
        hub.publish("NO TOPIC", "170", 1)

    # Finalize injection to allow any keepalive/full-publish flows to complete
    await finalize_injection(hub)


@pytest.mark.parametrize("installation_id", [None, "123"])
def test_publish_disconnected(installation_id: str | None) -> None:
    hub = Hub("localhost", 1883, None, None, False)
    hub._installation_id = installation_id

    with pytest.raises(NotConnectedError):
        hub.publish("platform_service_venus_firmware_check", "0", 1)


@pytest.mark.parametrize("topic_prefix", [None, "bridge"])
def test_publish_success_preserves_topic_prefix(topic_prefix: str | None) -> None:
    hub = Hub("localhost", 1883, None, None, False, topic_prefix=topic_prefix)
    hub._installation_id = "123"
    result = MQTTMessageInfo(1)
    result.rc = MQTTErrorCode.MQTT_ERR_SUCCESS

    with patch.object(hub._client, "publish", return_value=result) as publish:
        assert hub.publish("platform_service_venus_firmware_check", "0", 1) is None

    expected_topic = "W/123/platform/0/Firmware/Online/Check"
    if topic_prefix is not None:
        expected_topic = f"{topic_prefix}/{expected_topic}"
    publish.assert_called_once_with(expected_topic, '{"value": 1}')


@pytest.mark.parametrize("rc", [code for code in MQTTErrorCode if code != MQTTErrorCode.MQTT_ERR_SUCCESS])
def test_publish_rejects_unsuccessful_return_codes(rc: MQTTErrorCode) -> None:
    hub = Hub("localhost", 1883, None, None, False)
    hub._installation_id = "123"
    result = MQTTMessageInfo(1)
    result.rc = rc
    error_type = NotConnectedError if rc == MQTTErrorCode.MQTT_ERR_NO_CONN else PublishError

    with (
        patch.object(hub._client, "is_connected", return_value=True),
        patch.object(hub._client, "publish", return_value=result) as publish,
        pytest.raises(error_type) as raised,
    ):
        hub.publish("platform_service_venus_firmware_check", "0", 1)

    publish.assert_called_once_with("W/123/platform/0/Firmware/Online/Check", '{"value": 1}')
    if rc != MQTTErrorCode.MQTT_ERR_NO_CONN:
        assert error_string(rc) in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("rc", [MQTTErrorCode.MQTT_ERR_NO_CONN, MQTTErrorCode.MQTT_ERR_QUEUE_SIZE])
@pytest.mark.parametrize(
    ("topic", "unique_id", "initial_value", "requested_value"),
    [
        ("evcharger/170/SetCurrent", "evcharger_170_evcharger_set_current", 10, 16),
        ("settings/0/Settings/Services/Bol", "system_0_system_dvcc", 0, "on"),
    ],
)
async def test_writable_metric_propagates_publish_failure_without_state_change(
    rc: MQTTErrorCode,
    topic: str,
    unique_id: str,
    initial_value: int,
    requested_value: int | str,
) -> None:
    hub = await create_mocked_hub()
    try:
        await inject_message(hub, f"N/123/{topic}", json.dumps({"value": initial_value}))
        await finalize_injection(hub, disconnect=False)
        metric = hub.get_metric(unique_id)
        assert isinstance(metric, WritableMetric)
        if unique_id == "system_0_system_dvcc":
            assert isinstance(metric, WritableFormulaMetric)
        previous_value = metric.value
        previous_transient_state = metric.transient_state if isinstance(metric, WritableFormulaMetric) else None
        result = MQTTMessageInfo(1)
        result.rc = rc
        error_type = NotConnectedError if rc == MQTTErrorCode.MQTT_ERR_NO_CONN else PublishError

        with (
            patch.object(hub._client, "publish", return_value=result) as publish,
            pytest.raises(error_type),
        ):
            metric.set(requested_value)

        await sleep_short()
        publish.assert_called_once()
        assert metric.value == previous_value
        if isinstance(metric, WritableFormulaMetric):
            assert metric.transient_state == previous_transient_state
    finally:
        await hub.disconnect()


@pytest.mark.asyncio
async def test_filtered_message():
    """Test that the Hub correctly filters MQTT messages for EVCHARGER device type."""
    hub: Hub = await create_mocked_hub(
        device_type_exclude_filter=[DeviceType.EVCHARGER], operation_mode=OperationMode.EXPERIMENTAL
    )

    # Inject messages after the event is set
    await inject_message(hub, "N/123/evcharger/170/SetCurrent", '{"value": 100}')

    # Validate the Hub's state
    assert len(hub.devices) == 0, f"Expected no devices, got {len(hub.devices)}"


@pytest.mark.asyncio
async def test_filtered_message_system():
    """Test that the Hub correctly filters MQTT messages for system device type."""
    hub: Hub = await create_mocked_hub(
        device_type_exclude_filter=[DeviceType.SYSTEM], operation_mode=OperationMode.EXPERIMENTAL
    )

    # Inject messages after the event is set
    await inject_message(hub, "N/123/system/0/Relay/0/State", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state - system device exists but has no metrics due to filtering
    assert len(hub.devices) == 0, f"Expected 0 device, got {len(hub.devices)}"


@pytest.mark.asyncio
async def test_no_filtered_message_placeholder():
    """Test that the Hub correctly filters MQTT messages for generator2 device type."""
    hub: Hub = await create_mocked_hub(
        device_type_exclude_filter=[DeviceType.GENERATOR0], operation_mode=OperationMode.EXPERIMENTAL
    )

    # Inject messages after the event is set
    await inject_message(hub, "N/123/settings/0/Settings/Generator1/Soc/Enabled", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, generator message was filtered
    assert len(hub.devices) == 0, f"Expected no devices, got {len(hub.devices)}"


@pytest.mark.asyncio
async def test_filtered_message_placeholder():
    """Test that the Hub correctly filters MQTT messages for generator1 device type."""
    hub: Hub = await create_mocked_hub(
        device_type_exclude_filter=[DeviceType.GENERATOR1], operation_mode=OperationMode.EXPERIMENTAL
    )

    # Inject messages after the event is set
    await inject_message(hub, "N/123/settings/0/Settings/Generator1/Soc/Enabled", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, generator message was filtered
    assert len(hub.devices) == 0, f"Expected no devices, got {len(hub.devices)}"


@pytest.mark.asyncio
async def test_remote_name_dont_exists():
    """Test that sub-device works without custom name."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/1/State", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state - sub-device should appear
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the sub-device has the metric we published
    device = hub.devices["switch_170_output_1"]
    assert len(device._metrics) == 1, f"Expected 1 metrics, got {len(device._metrics)}"
    metric = device.get_metric("switch_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.name == "State", f"Expected metric name to be 'State', got {metric.name}"
    assert metric.generic_name == "State", f"Expected metric generic_name to be 'State', got {metric.generic_name}"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be 1, got {metric.value}"
    assert metric.key_values["output"] == "1"
    assert device.parent_device is not None, "Sub-device should have a parent"


@pytest.mark.asyncio
async def test_switch_output_token_id_state_is_parsed():
    """Test that switch output IDs encoded as output_1 are parsed and mapped."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/output_1/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_output_1"]
    metric = device.get_metric("switch_output_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.key_values["output"] == "output_1"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be ON, got {metric.value}"


@pytest.mark.asyncio
async def test_switch_output_token_id_name_and_custom_name_are_parsed():
    """Test that switch output IDs encoded as output_1 map attributes and metric together."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/output_1/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/output_1/Name", '{"value": "Toggle"}')
    await inject_message(
        hub,
        "N/123/switch/170/SwitchableOutput/output_1/Settings/CustomName",
        '{"value": "EV connected"}',
    )
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_output_1"]
    assert device.model == "Toggle", f"Expected model to be 'Toggle', got {device.model}"
    assert device.custom_name == "EV connected", f"Expected custom_name to be 'EV connected', got {device.custom_name}"
    assert device.name == "EV connected", f"Expected device name to be 'EV connected', got {device.name}"

    metric = device.get_metric("switch_output_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be ON, got {metric.value}"


@pytest.mark.asyncio
async def test_switch_output_token_id_non_numeric_is_parsed():
    """Test that non-numeric SwitchableOutput IDs are treated as valid output identifiers."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/ev_connected/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/ev_connected/Name", '{"value": "Toggle"}')
    await inject_message(
        hub,
        "N/123/switch/170/SwitchableOutput/ev_connected/Settings/CustomName",
        '{"value": "EV connected"}',
    )
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_ev_connected"]
    assert device.model == "Toggle", f"Expected model to be 'Toggle', got {device.model}"
    assert device.custom_name == "EV connected", f"Expected custom_name to be 'EV connected', got {device.custom_name}"
    assert device.name == "EV connected", f"Expected device name to be 'EV connected', got {device.name}"

    metric = device.get_metric("switch_ev_connected_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.key_values["output"] == "ev_connected"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be ON, got {metric.value}"


@pytest.mark.asyncio
async def test_remote_name_exists():
    """Test that sub-device gets custom name via ATTRIBUTE."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/1/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/1/Settings/CustomName", '{"value": "bla"}')
    await finalize_injection(hub)

    # Validate the Hub's state - sub-device should appear
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the sub-device has the metric and custom name
    device = hub.devices["switch_170_output_1"]
    assert len(device._metrics) == 1, f"Expected 1 metric, got {len(device._metrics)}"
    assert device.custom_name == "bla", f"Expected custom_name to be 'bla', got {device.custom_name}"
    assert device.name == "bla", f"Expected device name to be 'bla', got {device.name}"
    metric = device.get_metric("switch_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.name == "State", f"Expected metric name to be 'State', got {metric.name}"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be 1, got {metric.value}"


@pytest.mark.asyncio
async def test_remote_name_exists_two_devices():
    """Test that multiple sub-devices each get their own custom name."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/1/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/1/Settings/CustomName", '{"value": "bla"}')
    await inject_message(hub, "N/123/switch/155/SwitchableOutput/1/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/155/SwitchableOutput/1/Settings/CustomName", '{"value": "foo"}')
    await finalize_injection(hub)

    # Validate the Hub's state - two sub-devices should appear
    assert len(hub.devices) == 2, f"Expected 2 devices, got {len(hub.devices)}"

    # Validate first sub-device
    device = hub.devices["switch_170_output_1"]
    assert len(device._metrics) == 1, f"Expected 1 metric, got {len(device._metrics)}"
    assert device.custom_name == "bla", f"Expected custom_name to be 'bla', got {device.custom_name}"
    metric = device.get_metric("switch_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.name == "State", f"Expected metric name to be 'State', got {metric.name}"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be 1, got {metric.value}"

    # Validate second sub-device
    device = hub.devices["switch_155_output_1"]
    assert len(device._metrics) == 1, f"Expected 1 metric, got {len(device._metrics)}"
    assert device.custom_name == "foo", f"Expected custom_name to be 'foo', got {device.custom_name}"
    metric = device.get_metric("switch_1_state")
    assert metric is not None, "metric should exist in the device"
    assert metric.name == "State", f"Expected metric name to be 'State', got {metric.name}"
    assert metric.value == GenericOnOff.ON, f"Expected metric value to be 1, got {metric.value}"


@pytest.mark.asyncio
async def test_remote_name_exists_2():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/solarcharger/170/Pv/2/Name", '{"value": "bar"}')
    await inject_message(hub, "N/123/solarcharger/170/Pv/2/P", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["solarcharger_170"]
    assert len(device._metrics) == 2, f"Expected 2 metrics, got {len(device._metrics)}"
    metric = device.get_metric("solarcharger_tracker_2_power")
    assert metric is not None, "metric should exist in the device"
    assert metric.name == "PV tracker bar power", "Expected metric name to be 'PV tracker bar power', got {metric.name}"
    assert metric.generic_name == "PV tracker {tracker} power", (
        "Expected metric name to be 'PV tracker {tracker} power', got {metric.name}"
    )
    assert metric.value == 1, f"Expected metric value to be 1, got {metric.value}"
    assert metric.key_values["tracker"] == "bar"


@pytest.mark.asyncio
async def test_on_connect_sets_up_subscriptions():
    """Test that subscriptions are set up after _on_connect callback."""
    # Create a hub with installation_id
    hub = Hub(host="localhost", port=1883, username=None, password=None, use_ssl=False, installation_id="test123")

    # Create a MagicMock instance with proper method mocks
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True
    mocked_client.publish.return_value = MQTTMessageInfo(1)
    subscribed_requests: list[tuple[int, list[tuple[str, int]]]] = []

    def subscribe_without_ack(topics: list[tuple[str, int]]) -> tuple[int, int]:
        subscribed_requests.append((1, topics))
        return (0, 1)

    mocked_client.subscribe.side_effect = subscribe_without_ack

    # Set required properties
    hub._client = mocked_client
    hub._installation_id = "test123"  # Would have been set during first connect()
    hub._resolved_subscription_list = [t.replace("{installation_id}", "test123") for t in hub._subscription_list]
    hub._first_connect = False  # Mark as not first connect to allow subscriptions
    hub._loop = asyncio.get_running_loop()  # Set the event loop

    # Call _on_connect directly with successful connection (rc=0)
    hub._on_connect_internal(
        mocked_client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None
    )
    await asyncio.sleep(0)
    assert hub._subscription_task is not None

    async with asyncio.timeout(1):
        while not subscribed_requests:
            await asyncio.sleep(0)
    message_id, subscribed_topics = subscribed_requests[0]
    hub._handle_subscription_ack(
        message_id,
        [ReasonCode(PacketTypes.SUBACK, identifier=0) for _topic in subscribed_topics],
    )
    await hub._subscription_task

    assert mocked_client.subscribe.call_count == 1

    # Verify the full_publish_completed subscription was made
    full_publish_topic = "N/test123/full_publish_completed"
    topic_filters = [
        topic for call in mocked_client.subscribe.call_args_list for topic, qos in call.args[0] if qos == 0
    ]
    assert len(topic_filters) == len(hub._resolved_subscription_list) + 1
    assert full_publish_topic in topic_filters


@pytest.mark.asyncio
async def test_subscription_setup_uses_one_multi_filter_request():
    """Test subscription setup sends every topic in one MQTT packet."""
    hub = Hub(
        host="localhost",
        port=1883,
        username=None,
        password=None,
        use_ssl=False,
        installation_id="test123",
    )
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True
    subscribed_requests: list[list[tuple[str, int]]] = []

    def subscribe_without_ack(topics: list[tuple[str, int]]) -> tuple[int, int]:
        subscribed_requests.append(topics)
        return (0, 1)

    mocked_client.subscribe.side_effect = subscribe_without_ack
    hub._client = mocked_client
    hub._installation_id = "test123"
    hub._resolved_subscription_list = [f"N/test123/system/0/Test/{i}" for i in range(51)]
    hub._keepalive = MagicMock()

    setup_task = asyncio.create_task(hub._setup_subscriptions())
    async with asyncio.timeout(1):
        while not subscribed_requests:
            await asyncio.sleep(0)

    assert mocked_client.subscribe.call_count == 1
    assert len(subscribed_requests[0]) == 52
    hub._handle_subscription_ack(
        1,
        [ReasonCode(PacketTypes.SUBACK, identifier=0) for _topic in subscribed_requests[0]],
    )
    await setup_task
    assert mocked_client.subscribe.call_count == 1
    assert hub._pending_subscription is None
    hub._keepalive.assert_called_once_with(True)


@pytest.mark.asyncio
async def test_subscription_rejection_identifies_topic():
    """Test an ordered batch SUBACK maps a rejection to its topic."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True

    def subscribe_with_rejection(_topics: list[tuple[str, int]]) -> tuple[int, int]:
        asyncio.get_running_loop().call_soon(
            hub._handle_subscription_ack,
            1,
            [
                ReasonCode(PacketTypes.SUBACK, identifier=0),
                ReasonCode(PacketTypes.SUBACK, identifier=128),
                ReasonCode(PacketTypes.SUBACK, identifier=0),
            ],
        )
        return (0, 1)

    mocked_client.subscribe.side_effect = subscribe_with_rejection
    hub._client = mocked_client
    hub._installation_id = "test123"
    hub._resolved_subscription_list = ["N/test123/system/0/Serial", "N/test123/battery/+/Dc/0/Voltage"]

    with pytest.raises(CannotConnectError, match=r"N/test123/battery/\+/Dc/0/Voltage"):
        await hub._setup_subscriptions()


@pytest.mark.asyncio
async def test_subscription_ack_result_count_must_match_topics():
    """Test every requested topic has a corresponding SUBACK result."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True

    def subscribe_with_incomplete_ack(_topics: list[tuple[str, int]]) -> tuple[int, int]:
        asyncio.get_running_loop().call_soon(
            hub._handle_subscription_ack,
            1,
            [ReasonCode(PacketTypes.SUBACK, identifier=0)],
        )
        return (0, 1)

    mocked_client.subscribe.side_effect = subscribe_with_incomplete_ack
    hub._client = mocked_client
    hub._installation_id = "test123"
    hub._resolved_subscription_list = ["N/test123/system/0/Serial"]

    with pytest.raises(CannotConnectError, match="1 != 2"):
        await hub._setup_subscriptions()


@pytest.mark.asyncio
async def test_subscription_timeout_cleans_up_request():
    """Test a missing acknowledgement clears its tracking state."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True
    mocked_client.subscribe.return_value = (0, 1)
    hub._client = mocked_client
    hub._installation_id = "test123"
    hub._resolved_subscription_list = [f"N/test123/system/0/Test/{i}" for i in range(20)]

    with (
        patch("victron_mqtt.hub.SUBSCRIPTION_ACK_TIMEOUT_SECONDS", 0.01),
        pytest.raises(CannotConnectError, match="21 topics"),
    ):
        await hub._setup_subscriptions()

    assert mocked_client.subscribe.call_count == 1
    assert hub._pending_subscription is None


@pytest.mark.asyncio
async def test_runtime_subscription_retry_backoff_is_capped() -> None:
    hub = Hub("localhost", 1883, None, None, False)
    setup = AsyncMock(side_effect=[hub_module._RetryableSubscriptionError("missing SUBACK")] * 8 + [None])
    with (
        patch.object(hub, "_setup_subscriptions", new=setup),
        patch("victron_mqtt.hub.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        await hub._setup_runtime_subscriptions()

    assert sleep.await_args_list == [call(delay) for delay in (1, 2, 4, 8, 16, 30, 30, 30)]
    assert setup.await_count == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
async def test_runtime_transport_loss_does_not_stop_reconnect(connected: bool) -> None:
    """Transport loss before its disconnect callback is not a terminal setup error."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    client = MagicMock(spec=Client)
    client.is_connected.side_effect = [connected, True]
    client.subscribe.side_effect = [(MQTTErrorCode.MQTT_ERR_NO_CONN, None), (MQTTErrorCode.MQTT_ERR_SUCCESS, 1)]
    hub._client = client
    hub._installation_id = "test123"
    hub._keepalive = MagicMock()

    async def restore_transport(_delay: float) -> None:
        client.subscribe.side_effect = None
        client.subscribe.return_value = (MQTTErrorCode.MQTT_ERR_SUCCESS, 1)

    with (
        patch("victron_mqtt.hub.asyncio.sleep", side_effect=restore_transport),
        patch.object(hub, "_wait_for_subscription_ack", new_callable=AsyncMock) as ack,
    ):
        hub._start_subscription_setup()
        task = hub._subscription_task
        assert task is not None
        await task
    ack.assert_awaited_once()
    hub._keepalive.assert_called_once_with(True)
    client.disconnect.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["disconnect", "transport_loss"])
async def test_runtime_subscription_backoff_is_cancelled(stop: str, caplog: pytest.LogCaptureFixture) -> None:
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    client = MagicMock(spec=Client)
    client.is_connected.return_value = True
    client.subscribe.side_effect = [(0, 1), (0, 2)]
    hub._client = client
    hub._loop = asyncio.get_running_loop()
    hub._installation_id = "test123"
    hub._first_connect = False
    hub._keepalive = MagicMock()

    with patch("victron_mqtt.hub.SUBSCRIPTION_ACK_TIMEOUT_SECONDS", 0.01):
        hub._start_subscription_setup()
        task = hub._subscription_task
        assert task is not None
        async with asyncio.timeout(1):
            while "retrying in 1 seconds" not in caplog.text:
                await asyncio.sleep(0)
        assert hub._pending_subscription is None

        if stop == "disconnect":
            await hub.disconnect()
            hub._start_subscription_setup()  # A queued connect callback cannot restart shutdown.
            assert hub._subscription_task is None
            client.disconnect.assert_called_once_with()
            client.loop_stop.assert_called_once_with()
            assert client.subscribe.call_count == 1
        else:
            hub._on_disconnect(client, None, DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT), None)
            hub._on_connect_internal(client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK), None)
            async with asyncio.timeout(1):
                while client.subscribe.call_count < 2:
                    await asyncio.sleep(0)
            replacement = hub._subscription_task
            assert replacement is not None
            assert replacement is not task
            hub._handle_subscription_ack(
                1, [ReasonCode(PacketTypes.SUBACK, identifier=0)]
            )  # Late ACK from the lost connection.
            assert hub._pending_subscription is not None
            assert not hub._pending_subscription[1].done()
            hub._handle_subscription_ack(2, [ReasonCode(PacketTypes.SUBACK, identifier=0)])
            await replacement
            hub._keepalive.assert_called_once_with(True)
            client.disconnect.assert_not_called()
        assert task.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [CannotConnectError("subscription rejected"), AuthenticationError("not authorized")]
)
async def test_runtime_subscription_rejection_does_not_retry(failure: CannotConnectError) -> None:
    hub = Hub("localhost", 1883, None, None, False)
    client = MagicMock(spec=Client)
    hub._client = client
    with patch.object(hub, "_setup_subscriptions", new=AsyncMock(side_effect=failure)) as setup:
        hub._start_subscription_setup()
        task = hub._subscription_task
        assert task is not None
        await task
        setup.assert_awaited_once_with()
        client.disconnect.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["replaced", "shutdown"])
async def test_runtime_subscription_failure_ignores_inactive_task(state: str) -> None:
    hub = Hub("localhost", 1883, None, None, False)
    client = MagicMock(spec=Client)
    hub._client = client
    started = asyncio.Event()

    async def fail_after_lifecycle_change() -> None:
        if started.is_set():
            return
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise CannotConnectError("stale subscription failure") from None

    with patch.object(hub, "_setup_subscriptions", side_effect=fail_after_lifecycle_change):
        hub._start_subscription_setup()
        task = hub._subscription_task
        assert task is not None
        await started.wait()
        if state == "replaced":
            hub._start_subscription_setup()
            replacement = hub._subscription_task
            assert replacement is not None
            assert replacement is not task
            await replacement
        else:
            await hub.disconnect()
        await task

    if state == "replaced":
        client.disconnect.assert_not_called()
    else:
        client.disconnect.assert_called_once_with()
        client.loop_stop.assert_called_once_with()


@pytest.mark.asyncio
async def test_disconnect_cleans_up_failed_subscription_task(caplog: pytest.LogCaptureFixture) -> None:
    hub = Hub("localhost", 1883, None, None, False)
    client = MagicMock(spec=Client)
    hub._client = client
    loop_thread = threading.get_ident()
    cleanup_threads: list[int] = []
    client.loop_stop.side_effect = lambda: cleanup_threads.append(threading.get_ident())

    async def fail() -> None:
        raise CannotConnectError("stored subscription failure")

    task = asyncio.create_task(fail())
    await asyncio.gather(task, return_exceptions=True)
    hub._subscription_task = task
    await hub.disconnect()

    assert hub._subscription_task is None
    client.disconnect.assert_called_once_with()
    client.loop_stop.assert_called_once_with()
    assert len(cleanup_threads) == 1
    assert cleanup_threads[0] != loop_thread
    assert "stored subscription failure" in caplog.text


@pytest.mark.asyncio
async def test_disconnect_cancellation_still_stops_network_thread() -> None:
    hub = Hub("localhost", 1883, None, None, False)
    client = MagicMock(spec=Client)
    hub._client = client
    cancelling = asyncio.Event()
    finish = asyncio.Event()

    async def subscription() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await finish.wait()

    hub._subscription_task = asyncio.create_task(subscription())
    await asyncio.sleep(0)
    disconnect = asyncio.create_task(hub.disconnect())
    await cancelling.wait()
    disconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnect
    client.disconnect.assert_called_once_with()
    client.loop_stop.assert_called_once_with()


@pytest.mark.asyncio
async def test_installation_discovery_surfaces_subscription_rejection():
    """Test discovery reports a rejected wildcard subscription immediately."""
    hub = Hub("localhost", 1883, None, None, False)
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True

    def subscribe_with_rejection(_topic: str) -> tuple[int, int]:
        asyncio.get_running_loop().call_soon(
            hub._handle_subscription_ack,
            1,
            [ReasonCode(PacketTypes.SUBACK, identifier=128)],
        )
        return (0, 1)

    mocked_client.subscribe.side_effect = subscribe_with_rejection
    hub._client = mocked_client

    with pytest.raises(CannotConnectError, match=r"N/\+/system/0/Serial"):
        await hub._wait_for_installation_id(expected_id=None)


@pytest.mark.asyncio
async def test_reconnect_replaces_incomplete_subscription_setup():
    """Test reconnect replaces setup that was waiting on the previous connection."""
    hub = Hub("localhost", 1883, None, None, False, installation_id="test123")
    mocked_client: MagicMock = MagicMock(spec=Client)
    mocked_client.is_connected.return_value = True
    mocked_client.subscribe.side_effect = [(0, 1), (0, 2)]
    hub._client = mocked_client
    hub._installation_id = "test123"
    hub._resolved_subscription_list = ["N/test123/system/0/Serial"]
    hub._keepalive = MagicMock()
    hub._loop = asyncio.get_running_loop()
    hub._first_connect = False

    hub._start_subscription_setup()
    first_setup_task = hub._subscription_task
    assert first_setup_task is not None
    async with asyncio.timeout(1):
        while mocked_client.subscribe.call_count < 1:
            await asyncio.sleep(0)

    hub._on_disconnect(
        mocked_client,
        None,
        DisconnectFlags(False),
        ReasonCode(PacketTypes.DISCONNECT, identifier=128),
        None,
    )
    hub._on_connect_internal(
        mocked_client,
        None,
        ConnectFlags(False),
        ReasonCode(PacketTypes.CONNACK, identifier=0),
        None,
    )

    async with asyncio.timeout(1):
        while mocked_client.subscribe.call_count < 2:
            await asyncio.sleep(0)
    assert first_setup_task.cancelled()
    second_setup_task = hub._subscription_task
    assert second_setup_task is not None
    assert second_setup_task is not first_setup_task

    hub._handle_subscription_ack(
        2,
        [
            ReasonCode(PacketTypes.SUBACK, identifier=0),
            ReasonCode(PacketTypes.SUBACK, identifier=0),
        ],
    )
    await second_setup_task
    assert hub._pending_subscription is None
    hub._keepalive.assert_called_once_with(True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topic",
    [
        "N/123/evcharger/170/SetCurrent",
        "N/123/multi/0/Ac/Out/1/L1/P",
    ],
)
async def test_null_message(topic: str) -> None:
    """Test that the Hub correctly filters MQTT messages with null value."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, topic, '{"value": null}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 0, f"Expected no devices, got {len(hub.devices)}"


@pytest.mark.asyncio
async def test_platform_network_services_json_string() -> None:
    """Services JSON remains a string when creating and updating the metric."""
    hub = await create_mocked_hub()
    topic = "N/123/platform/0/Network/Services"
    initial = '{"ethernet": {"Wired": {"Connected": true, "Address": null}}, "wifi": {}}'
    updated = ' { "ethernet": {}, "wifi": {"Access point": {"Connected": false}} } '
    try:
        await inject_message(hub, topic, json.dumps({"value": initial}))
        await finalize_injection(hub, disconnect=False)
        metric = hub.get_metric("system_0_platform_network_services")
        assert metric is not None
        assert metric.value_type is ValueType.JSON
        assert isinstance(metric.value, str)
        assert metric.value == initial
        assert metric.formatted_value == initial
        assert metric.available is True
        assert metric.precision is None

        await inject_message(hub, topic, json.dumps({"value": updated}))
        assert metric.value == updated
        assert metric.formatted_value == updated

        for payload in ('{"value": null}', "not json", "{}"):
            await inject_message(hub, topic, payload)
            assert metric.value == updated
    finally:
        await hub.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("topic_suffix", "device_id", "short_id", "precision", "expected_value"),
    [
        ("system/0/Ac/Consumption/L3/Power", "system_0", "system_consumption_power_l3", 1, 31.2),
        ("multi/0/Ac/Out/L3/P", "multi_0", "multi_acout_power_l3", 1, 31.2),
        ("multi/0/Pv/1/V", "multi_0", "multi_mppt_1_voltage", 3, 31.235),
        ("solarcharger/0/Pv/V", "solarcharger_0", "solarcharger_voltage", 3, 31.235),
    ],
)
async def test_null_to_zero_metrics(
    topic_suffix: str, device_id: str, short_id: str, precision: int | None, expected_value: float | int
) -> None:
    """Null readings create zero-valued metrics and keep existing metrics fresh."""
    hub = await create_mocked_hub()
    topic = f"N/123/{topic_suffix}"
    await inject_message(hub, topic, '{"value": null}')
    await finalize_injection(hub, disconnect=False)

    assert device_id in hub.devices
    metric = hub.devices[device_id].get_metric(short_id)
    assert metric is not None
    assert metric.value == 0.0
    assert type(metric.value) is type(expected_value)
    assert metric.available is True
    assert metric.nullable is False
    assert metric.precision == precision

    await inject_message(hub, topic, '{"value": 31.23456}')
    assert metric.value == expected_value

    for payload in ("not json", "{}", '{"value": "invalid"}'):
        last_seen = metric._last_seen
        await inject_message(hub, topic, payload)
        assert metric.value == expected_value
        assert metric._last_seen == last_seen

    on_update = MagicMock()
    metric.on_update = on_update
    for _ in range(2):
        metric._last_seen -= STALE_METRIC_TIMEOUT_SECONDS + 1
        last_seen = metric._last_seen
        await inject_message(hub, topic, '{"value": null}')
        assert metric.value == 0.0
        assert metric._last_seen > last_seen
        metric._keepalive(force_invalidate=False, log_debug=logger.debug, stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
        assert metric.available is True
    on_update.assert_called_with(metric, 0.0)

    metric._last_seen -= STALE_METRIC_TIMEOUT_SECONDS + 1
    metric._keepalive(force_invalidate=False, log_debug=logger.debug, stale_timeout=STALE_METRIC_TIMEOUT_SECONDS)
    assert metric.value == 0.0
    assert metric.available is False
    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_nullable_messages_create_metrics():
    """Test that nullable Hub4 descriptors create metrics from null values."""
    hub: Hub = await create_mocked_hub()

    nullable_metrics = {
        "MaxChargePower": "hub4_max_charge_power",
        "MaxDischargePower": "hub4_max_discharge_power",
        "Setpoint": "hub4_ac_grid_setpoint",
    }
    for topic_suffix in nullable_metrics:
        await inject_message(hub, f"N/123/hub4/0/Overrides/{topic_suffix}", '{"value": null}')
    await finalize_injection(hub)

    for short_id in nullable_metrics.values():
        metric = hub.devices["hub4_0"].get_metric(short_id)
        assert isinstance(metric, WritableMetric)
        assert metric.value is None
        assert metric.available is True
        assert metric.nullable is True


@pytest.mark.asyncio
async def test_nullable_metrics_update_to_none_after_reconnect():
    """Test that existing nullable metrics accept null after reconnect."""
    hub: Hub = await create_mocked_hub()
    override_values = {
        "MaxChargePower": ("hub4_max_charge_power", 1200.5),
        "MaxDischargePower": ("hub4_max_discharge_power", 2300.0),
        "Setpoint": ("hub4_ac_grid_setpoint", 50),
    }

    for topic_suffix, (_, value) in override_values.items():
        await inject_message(hub, f"N/123/hub4/0/Overrides/{topic_suffix}", json.dumps({"value": value}))
    await finalize_injection(hub, disconnect=False)

    metrics = {}
    for short_id, expected_value in override_values.values():
        metric = hub.devices["hub4_0"].get_metric(short_id)
        assert isinstance(metric, WritableMetric)
        assert metric.value == expected_value
        metrics[short_id] = metric

    hub._on_disconnect(
        hub._client,
        None,
        DisconnectFlags(False),
        ReasonCode(PacketTypes.DISCONNECT, identifier=128),
        None,
    )
    hub._on_connect_internal(
        hub._client,
        None,
        ConnectFlags(False),
        ReasonCode(PacketTypes.CONNACK, identifier=0),
        None,
    )

    for topic_suffix in override_values:
        await inject_message(hub, f"N/123/hub4/0/Overrides/{topic_suffix}", '{"value": null}')
    await finalize_injection(hub)

    for short_id, metric in metrics.items():
        assert hub.devices["hub4_0"].get_metric(short_id) is metric
        assert metric.value is None
        assert metric.available is True


@pytest.mark.asyncio
@patch("victron_mqtt.formula_common.time.monotonic")
async def test_formula_metric(mock_time: MagicMock) -> None:
    """Test that the Hub correctly calculates formula metrics."""
    # Mock time.monotonic() to return a fixed time
    mock_time.return_value = 0

    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject messages after the event is set
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": 1200}', mock_time)
    mock_time.return_value += 0.1
    await finalize_injection(hub, False, mock_time)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 1, f"Expected 1 device (system device), got {len(hub.devices)}"
    device = hub.devices["system_0"]
    assert len(device._metrics) == 3, f"Expected 3 metrics, got {len(device._metrics)}"
    metric1 = device.get_metric("system_dc_battery_power")
    assert metric1 is not None, "metric should exist in the device"
    assert metric1.value == 1200, f"Expected metric value to be 1200, got {metric1.value}"

    metric2 = device.get_metric("system_dc_battery_charge_energy")
    assert metric2 is not None, "metric should exist in the device"
    assert metric2.value == 0.0, f"Expected metric value to be 0.0, got {metric2.value}"
    assert metric2.unique_id == "system_0_system_dc_battery_charge_energy", (
        f"Expected unique_id to be 'system_0_system_dc_battery_charge_energy', got {metric2.generic_short_id}"
    )
    assert metric2.short_id == "system_dc_battery_charge_energy", (
        f"Expected short_id to be 'system_dc_battery_charge_energy', got {metric2.generic_short_id}"
    )
    assert metric2.generic_short_id == "system_dc_battery_charge_energy", (
        f"Expected generic_short_id to be 'system_dc_battery_charge_energy', got {metric2.generic_short_id}"
    )
    assert metric2.name == "DC battery charge energy", (
        f"Expected name to be 'DC battery charge energy', got {metric2.name}"
    )

    metric3 = device.get_metric("system_dc_battery_discharge_energy")
    assert metric3 is not None, "metric should exist in the device"
    assert metric3.value == 0.0, f"Expected metric value to be 0.0, got {metric3.value}"
    assert metric3.generic_short_id == "system_dc_battery_discharge_energy", (
        f"Expected generic_short_id to be 'system_dc_battery_discharge_energy', got {metric3.generic_short_id}"
    )
    assert metric3.name == "DC battery discharge energy", (
        f"Expected name to be 'DC battery discharge energy', got {metric3.name}"
    )

    mock_time.return_value = 15
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": 800}', mock_time)
    assert metric2.value == 0.005, f"Expected metric value to be 0.005, got {metric2.value}"

    mock_time.return_value = 30
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": -1000}', mock_time)
    assert metric2.value == 0.008, f"Expected metric value to be 0.008, got {metric2.value}"

    mock_time.return_value = 45
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": -2000}', mock_time)
    assert metric2.value == 0.008, f"Expected metric value to be 0.008, got {metric2.value}"
    assert metric3.value == 0.004, f"Expected metric value to be 0.004, got {metric3.value}"

    # Test the 2nd way to get metric
    assert hub.get_metric("system_0_system_dc_battery_discharge_energy") is not None

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
@patch("victron_mqtt.formula_common.time.monotonic")
async def test_formula_switch(mock_time: MagicMock) -> None:
    """Test that the Hub correctly calculates formula metrics."""
    # Mock time.monotonic() to return a fixed time
    mock_time.return_value = 0

    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject messages after the event is set
    await inject_message(
        hub, "N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/2/Day", '{"value": -7}', mock_time
    )
    mock_time.return_value += 0.1
    await finalize_injection(hub, False, mock_time)

    # Validate the Hub's state - only system device exists
    assert len(hub.devices) == 1, f"Expected 1 device (system device), got {len(hub.devices)}"
    device = hub.devices["system_0"]
    assert len(device._metrics) == 2, f"Expected 2 metrics, got {len(device._metrics)}"

    metric1 = device.get_metric("system_ess_schedule_charge_2_days")
    assert metric1 is not None, "metric should exist in the device"
    assert metric1.unique_id == "system_0_system_ess_schedule_charge_2_days"
    assert metric1.value == ChargeSchedule.DISABLED_EVERY_DAY, f"Expected metric value to be -7, got {metric1.value}"

    metric2 = device.get_metric("system_ess_schedule_charge_2_enabled")
    assert isinstance(metric2, WritableFormulaMetric)
    assert metric2.unique_id == "system_0_system_ess_schedule_charge_2_enabled"
    assert metric2.generic_short_id == "system_ess_schedule_charge_{slot}_enabled"
    assert metric2.short_id == "system_ess_schedule_charge_2_enabled"
    assert metric2.value == GenericOnOff.OFF, f"Expected metric value to be 'GenericOnOff.OFF', got {metric1.value}"

    mock_time.return_value = 15
    metric2.set(GenericOnOff.ON)
    assert metric1.value == ChargeSchedule.EVERY_DAY, (
        f"Expected metric value to be ChargeSchedule.EVERY_DAY, got {metric1.value}"
    )

    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
async def test_heartbeat_message():
    """Test that the Hub correctly filters MQTT messages for generator1 device type."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/heartbeat", '{"value": 42}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 1, f"Expected 1 device (system device), got {len(hub.devices)}"
    device = hub.devices["system_0"]
    metric = device.get_metric("system_heartbeat")
    assert metric is not None, "metric should exist in the device"
    assert metric.value == 42, f"Expected metric value to be 42, got {metric.value}"


@pytest.mark.asyncio
async def test_depends_on_regular_exists_same_round():
    """Test that the Hub correctly filters MQTT messages for generator1 device type."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject messages after the event is set
    await inject_message(hub, "N/123/settings/0/Settings/Generator1/BatteryVoltage/Enabled", '{"value": 0}')
    await inject_message(hub, "N/123/generator/1/AutoStartEnabled", '{"value": 1}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 2, f"Expected 2 devices (Generator1 and generator), got {len(hub.devices)}"
    device = hub.devices["generator1_0"]
    metric = device.get_metric("generator_1_start_on_voltage_enabled")
    assert metric is not None, "metric should exist in the device"
    assert metric.value == GenericOnOff.OFF, f"Expected metric value to be GenericOnOff.OFF, got {metric.value}"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_depends_on_regular_exists_two_rounds():
    """Test that the Hub correctly filters MQTT messages for generator1 device type."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject messages after the event is set
    await inject_message(hub, "N/123/generator/1/AutoStartEnabled", '{"value": 1}')
    await finalize_injection(hub, disconnect=False)
    await inject_message(hub, "N/123/settings/0/Settings/Generator1/BatteryVoltage/Enabled", '{"value": 0}')
    await finalize_injection(hub, disconnect=False)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 2, f"Expected 2 devices (Generator1 and generator), got {len(hub.devices)}"
    device = hub.devices["generator1_0"]
    metric = device.get_metric("generator_1_start_on_voltage_enabled")
    assert metric is not None, "metric should exist in the device"
    assert metric.value == GenericOnOff.OFF, f"Expected metric value to be GenericOnOff.OFF, got {metric.value}"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_depends_on_regular_dont_exists():
    """Test that the Hub correctly filters MQTT messages for generator1 device type."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    # Inject messages after the event is set
    await inject_message(hub, "N/123/settings/0/Settings/Generator1/BatteryVoltage/Enabled", '{"value": 0}')
    await finalize_injection(hub)

    # Validate the Hub's state - only system device exists, evcharger message was filtered
    assert len(hub.devices) == 0, f"Expected 0 devices, got {len(hub.devices)}"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_ev_charging_started_depends_on_charging_state_same_round():
    """Test that EV ChargingStarted resolves when ChargingState is present in the same publish round."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    await inject_message(hub, "N/123/ev/40/ChargingState", '{"value": 3}')
    await inject_message(hub, "N/123/ev/40/ChargingStarted", '{"value": 1780575127}')
    await finalize_injection(hub)

    assert len(hub.devices) == 1, f"Expected 1 EV device, got {len(hub.devices)}"
    device = hub.devices["ev_40"]

    charging_state = device.get_metric("ev_charging_state")
    assert charging_state is not None, "Charging state metric should exist"

    charging_started = device.get_metric("ev_charging_started")
    assert charging_started is not None, "Charging started metric should exist when ChargingState is present"
    assert charging_started.value == datetime.datetime(2026, 6, 4, 12, 12, 7, tzinfo=datetime.UTC), (
        "Charging started metric should be 2026-06-04 12:12:07 UTC"
    )

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_ev_charging_started_depends_on_charging_state_na():
    """Test that EV ChargingStarted resolves when ChargingState is present in the same publish round."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.EXPERIMENTAL)

    await inject_message(hub, "N/123/ev/40/ChargingState", '{"value": 3}')
    await inject_message(hub, "N/123/ev/40/ChargingStarted", '{"value": null}')
    await finalize_injection(hub)

    assert len(hub.devices) == 1, f"Expected 1 EV device, got {len(hub.devices)}"
    device = hub.devices["ev_40"]

    charging_state = device.get_metric("ev_charging_state")
    assert charging_state is not None, "Charging state metric should exist"

    charging_started = device.get_metric("ev_charging_started")
    assert charging_started is not None, "Charging started metric should exist when ChargingState is present"
    assert charging_started.value == "N/A", "Charging started metric should be N/A value is null"

    await hub_disconnect(hub)


@pytest.mark.asyncio
@patch("victron_mqtt.hub.time.monotonic")
async def test_old_cerbo(mock_time: MagicMock) -> None:
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    # Mock time.monotonic() to return a fixed time
    mock_time.return_value = 0
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 42}', mock_time)
    mock_time.return_value = 190
    await inject_message(hub, "N/123/grid/30/Ac/L1/Energy/Forward", '{"value": 43}', mock_time)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"

    # Validate that the device has the metric we published
    device = hub.devices["grid_30"]
    metric = device.get_metric("grid_energy_forward_l1")
    assert metric is not None, "Metric should exist in the device"
    assert metric.value == 43, f"Expected metric value to be 43, got {metric.value}"
    await hub_disconnect(hub, mock_time)


@pytest.mark.asyncio
async def test_min_max_dependencies():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(hub, "N/123/evcharger/170/MaxCurrent", '{"value": 42}')
    await inject_message(hub, "N/123/evcharger/170/SetCurrent", '{"value": 22}')
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"
    device = hub.devices["evcharger_170"]
    metric = device.get_metric("evcharger_set_current")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.value == 22, f"Expected metric value to be 22, got {metric.value}"
    assert metric.min_value == 0, f"Expected metric min_value to be 0, got {metric.min_value}"
    assert metric.max_value == 42, f"Expected metric max_value to be 42, got {metric.max_value}"


@pytest.mark.asyncio
async def test_min_max_float():
    """Test that the Hub correctly updates its internal state based on MQTT messages."""
    hub: Hub = await create_mocked_hub()

    # Inject messages after the event is set
    await inject_message(
        hub, "N/123/settings/170/Settings/SystemSetup/MaxChargeVoltage", '{"max": 80.0, "min": 0.0, "value": 55.6}'
    )
    await finalize_injection(hub)

    # Validate the Hub's state
    assert len(hub.devices) == 1, f"Expected 1 device, got {len(hub.devices)}"
    device = hub.devices["system_170"]
    metric = device.get_metric("system_ess_max_charge_voltage")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.value == 55.6, f"Expected metric value to be 55.6, got {metric.value}"
    assert metric.min_value == 0, f"Expected metric min_value to be 0, got {metric.min_value}"
    assert metric.max_value == 80, f"Expected metric max_value to be 80, got {metric.max_value}"
    assert metric.step == 0.1, f"Expected metric step to be 0.1, got {metric.step}"


@pytest.mark.asyncio
async def test_dynamic_step_dependencies_fallback_default():
    """Test that dynamic step falls back to the default when dependency is missing."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.step == 1, f"Expected metric step to fall back to 1, got {metric.step}"


@pytest.mark.asyncio
async def test_dynamic_step_dependencies_resolved_metric():
    """Test that dynamic step resolves from the referenced StepSize metric."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Settings/StepSize", '{"value": 5}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.step == 5, f"Expected metric step to resolve to 5, got {metric.step}"


@pytest.mark.asyncio
async def test_dynamic_unit_fallback_default():
    """Test that dynamic unit falls back to the default when dependency is missing."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.unit_of_measurement == "%", f"Expected unit to fall back to '%', got {metric.unit_of_measurement}"


@pytest.mark.asyncio
async def test_dynamic_unit_resolved_metric():
    """Test that dynamic unit resolves from the referenced Unit metric."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Settings/Unit", '{"value": "°C"}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.unit_of_measurement == "°C", f"Expected unit to resolve to '°C', got {metric.unit_of_measurement}"


@pytest.mark.asyncio
async def test_dynamic_min_max_fallback_default():
    """Test that dynamic min/max fall back to defaults when dependencies are missing."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.min_value == 0, f"Expected min to fall back to 0, got {metric.min_value}"
    assert metric.max_value == 100, f"Expected max to fall back to 100, got {metric.max_value}"


@pytest.mark.asyncio
async def test_dynamic_min_max_resolved_metric():
    """Test that dynamic min/max resolve from the referenced DimmingMin/DimmingMax metrics."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Settings/DimmingMin", '{"value": 10}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Settings/DimmingMax", '{"value": 50}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/2/Dimming", '{"value": 40}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_2"]
    metric = device.get_metric("switch_2_dimming")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.min_value == 10, f"Expected min to resolve to 10, got {metric.min_value}"
    assert metric.max_value == 50, f"Expected max to resolve to 50, got {metric.max_value}"


@pytest.mark.asyncio
async def test_charge_current_limit_max_from_product_table():
    """E2E: max charge current is resolved from the product table when the GX omits it."""
    hub: Hub = await create_mocked_hub()

    # SmartSolar MPPT 100/50 (0xA057) -> rated 50 A. Payload carries no max.
    await inject_message(hub, "N/123/solarcharger/170/ProductId", f'{{"value": {0xA057}}}')
    await inject_message(hub, "N/123/solarcharger/170/Settings/ChargeCurrentLimit", '{"value": 30}')
    await finalize_injection(hub)

    device = hub.devices["solarcharger_170"]
    assert device.product_id == 0xA057
    metric = device.get_metric("solarcharger_charge_current_limit")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.value == 30, f"Expected value 30, got {metric.value}"
    assert metric.max_value == 50, f"Expected max to resolve to 50 from product table, got {metric.max_value}"


@pytest.mark.asyncio
async def test_charge_current_limit_max_gx_reported_wins():
    """E2E: a GX-reported max in the payload takes precedence over the product table."""
    hub: Hub = await create_mocked_hub()

    # Known product (table -> 50), but the payload also reports its own max of 40.
    await inject_message(hub, "N/123/solarcharger/170/ProductId", f'{{"value": {0xA057}}}')
    await inject_message(hub, "N/123/solarcharger/170/Settings/ChargeCurrentLimit", '{"value": 30, "max": 40}')
    await finalize_injection(hub)

    device = hub.devices["solarcharger_170"]
    metric = device.get_metric("solarcharger_charge_current_limit")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.max_value == 40, f"Expected GX-reported max 40 to win, got {metric.max_value}"


@pytest.mark.asyncio
async def test_charge_current_limit_max_unknown_product_falls_back():
    """E2E: an unknown product ID falls back to the descriptor default (200)."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/solarcharger/170/ProductId", '{"value": 65535}')
    await inject_message(hub, "N/123/solarcharger/170/Settings/ChargeCurrentLimit", '{"value": 30}')
    await finalize_injection(hub)

    device = hub.devices["solarcharger_170"]
    metric = device.get_metric("solarcharger_charge_current_limit")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.max_value == 200, f"Expected fallback max 200, got {metric.max_value}"


@pytest.mark.asyncio
async def test_charge_current_limit_max_no_product_id_falls_back():
    """E2E: when no ProductId is published, the max falls back to the descriptor default (200)."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/solarcharger/170/Settings/ChargeCurrentLimit", '{"value": 30}')
    await finalize_injection(hub)

    device = hub.devices["solarcharger_170"]
    assert device.product_id is None
    metric = device.get_metric("solarcharger_charge_current_limit")
    assert isinstance(metric, WritableMetric), "Metric should exist in the device"
    assert metric.max_value == 200, f"Expected fallback max 200, got {metric.max_value}"


@pytest.mark.asyncio
async def test_on_connect_fail_before_first_connect():
    """Test that connection failures before first connect raise CannotConnectError."""
    hub = Hub(host="localhost", port=1883, username=None, password=None, use_ssl=False, installation_id="test123")

    mocked_client = MagicMock(spec=Client)
    hub._client = mocked_client
    hub._loop = asyncio.get_running_loop()
    hub._first_connect = True  # Mark as first connect

    # Simulate connection failures during initial connection
    # Call _on_connect_fail multiple times, reaching the max attempts
    for _ in range(CONNECT_MAX_FAILED_ATTEMPTS):
        hub._on_connect_fail(mocked_client, None)

    # Verify that _connect_failed_reason was set after max attempts reached
    assert hub._connect_failed_reason is not None, "Connection should have failed after max attempts"
    assert isinstance(hub._connect_failed_reason, CannotConnectError), (
        f"Expected CannotConnectError, got {type(hub._connect_failed_reason)}"
    )
    assert "after 3 attempts" in str(hub._connect_failed_reason), (
        f"Error message should mention 3 attempts, got: {hub._connect_failed_reason}"
    )


@pytest.mark.asyncio
async def test_on_connect_fail_after_first_successful_connect():
    """Test that connection failures after first successful connection keep retrying forever."""
    hub = Hub(host="localhost", port=1883, username=None, password=None, use_ssl=False, installation_id="test123")

    mocked_client = MagicMock(spec=Client)
    hub._client = mocked_client
    hub._loop = asyncio.get_running_loop()
    hub._installation_id = "test123"  # Would have been set during first connect()
    hub._first_connect = False  # Mark as not first connect (already connected once)

    # Simulate a successful connection first
    hub._on_connect_internal(
        mocked_client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None
    )

    # Verify that counters were reset after successful connection
    assert hub._connect_failed_attempts == 0, "Failed attempts should be reset after successful connection"
    assert hub._connect_failed_since == 0, "Connect failed since should be reset after successful connection"
    assert hub._connect_failed_reason is None, "Connect failed reason should be cleared after successful connection"

    # Now simulate multiple connection failures - should NOT raise error even after max attempts
    for attempt in range(CONNECT_MAX_FAILED_ATTEMPTS + 5):
        hub._on_connect_fail(mocked_client, None)
        # After successful connect, _on_connect_fail should NOT set _connect_failed_reason
        # because it keeps retrying forever
        if attempt < CONNECT_MAX_FAILED_ATTEMPTS:
            assert hub._connect_failed_reason is None, f"Should not fail on attempt {attempt}"

    # After max attempts exceeded but after successful connection, should still NOT have failed
    # because the logic allows infinite retries after first successful connection
    assert hub._connect_failed_attempts > CONNECT_MAX_FAILED_ATTEMPTS, (
        "Should have accumulated more failed attempts than max"
    )
    # Note: _on_connect_fail won't raise after max attempts if called before _wait_for_connect completes


@pytest.mark.asyncio
async def test_on_connect_fail_resets_counters_on_successful_reconnect():
    """Test that failed attempt counters are reset after reconnecting successfully."""
    hub = Hub(host="localhost", port=1883, username=None, password=None, use_ssl=False, installation_id="test123")

    mocked_client = MagicMock(spec=Client)
    hub._client = mocked_client
    hub._loop = asyncio.get_running_loop()
    hub._installation_id = "test123"  # Would have been set during first connect()
    hub._first_connect = False

    # First successful connection
    hub._on_connect_internal(
        mocked_client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None
    )
    assert hub._connect_failed_attempts == 0

    # Simulate some connection failures
    hub._on_connect_fail(mocked_client, None)
    hub._on_connect_fail(mocked_client, None)
    assert hub._connect_failed_attempts == 2, "Should have 2 failed attempts"

    # Reconnect successfully
    hub._on_connect_internal(
        mocked_client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, identifier=0), None
    )

    # Verify counters were reset
    assert hub._connect_failed_attempts == 0, "Failed attempts should be reset after successful reconnection"
    assert hub._connect_failed_since == 0, "Connect failed since should be reset"
    assert hub._connect_failed_reason is None, "Connect failed reason should be cleared"

    # New failures should not immediately fail
    hub._on_connect_fail(mocked_client, None)
    assert hub._connect_failed_attempts == 1, "Should restart counting from 1"


@pytest.mark.asyncio
@patch("victron_mqtt.hub.time.monotonic")
async def test_on_connect_fail_tracking_time_after_first_connect(mock_time: MagicMock):
    """Test that _on_connect_fail properly tracks disconnection time before first connect."""
    # Mock time.monotonic() to return a fixed time
    mock_time.return_value = 7
    hub: Hub = await create_mocked_hub()

    # First failure - should initialize _connect_failed_since
    hub._on_connect_fail(hub._client, None)
    assert hub._connect_failed_since == 7, "Should have recorded failure time"

    # Second failure- should keep same _connect_failed_since
    mock_time.return_value = 10
    hub._on_connect_fail(hub._client, None)
    assert hub._connect_failed_since == 7, "Should keep same failure time across retries"


@pytest.mark.asyncio
async def test_suppress_republish_still_creates_new_metrics():
    """Test that new metrics are created even when suppress-republish prevents full_publish_completed.

    When the keepalive includes suppress-republish, Venus OS does not send
    full_publish_completed. The hub should still process pending placeholders
    into metrics via the periodic trigger in the keepalive loop.
    """
    hub: Hub = await create_mocked_hub()

    # Track new metrics via callback
    mock_on_new_metric = MagicMock()
    hub.on_new_metric = mock_on_new_metric

    # Inject messages to create placeholders
    await inject_message(hub, "N/123/system/170/Dc/System/Power", '{"value": 1.1}')

    # Verify placeholders were created
    assert len(hub._metrics_placeholders) > 0, "Should have pending placeholders after inject"

    # Non-forced keepalive sends suppress-republish; mock won't respond with full_publish_completed
    hub._keepalive()
    await sleep_short()

    # Placeholders are NOT processed by a regular keepalive (suppress-republish, no response)
    assert len(hub._metrics_placeholders) > 0, "Placeholders should still be pending after suppress-republish keepalive"

    # Simulate what the keepalive loop does every 3 minutes: call _handle_full_publish_message directly
    hub._handle_full_publish_message("{}", skip_validation=True)
    await sleep_short()

    # Now placeholders should be converted to metrics
    assert len(hub._metrics_placeholders) == 0, "Placeholders should be cleared after periodic trigger"
    device = hub.devices.get("system_170")
    assert device is not None, "Device should exist"
    metric = device.get_metric("system_dc_consumption")
    assert metric is not None, "Metric should have been created"
    assert metric.value == 1.1, f"Expected metric value to be 1.1, got {metric.value}"

    await hub_disconnect(hub)


# ═══════════════════════════════════════════════════════════════════════════
# Helper fixtures (from test_coverage.py)
# ═══════════════════════════════════════════════════════════════════════════


def _make_descriptor(**overrides: Any) -> TopicDescriptor:
    defaults: dict[str, Any] = {
        "topic": "N/{installation_id}/battery/{device_id}/Soc",
        "message_type": MetricKind.SENSOR,
        "short_id": "test_metric",
        "name": "Test Metric",
        "description": "Describes the test metric.",
        "value_type": ValueType.FLOAT,
        "metric_type": MetricType.ELECTRIC_STORAGE_PERCENTAGE,
    }
    defaults.update(overrides)
    return TopicDescriptor(**defaults)


def _make_metric(
    descriptor: TopicDescriptor | None = None,
    hub: Hub | MagicMock | None = None,
    **overrides: Any,
) -> Metric:
    if descriptor is None:
        descriptor = _make_descriptor(**overrides)
    if hub is None:
        hub = MagicMock()
        hub._update_frequency_seconds = 0
        hub._loop = MagicMock()
        hub._loop.is_running.return_value = False
        hub._topic_log_info = None
    m = Metric.__new__(Metric)
    m._descriptor = descriptor
    m._short_id = descriptor.short_id
    assert descriptor.name is not None
    m._name = descriptor.name
    m._unit_of_measurement = descriptor.unit_of_measurement
    m._value_scale = None
    m._unique_id = f"device_0_{descriptor.short_id}"
    m._value = None
    m._available = False
    m._hub = hub
    m._on_update = None
    m._key_values = {}
    m._last_seen = 0.0
    m._last_notified = 0.0
    m._depend_on_me = []
    frequency = hub._update_frequency_seconds
    if descriptor.metric_type in UNTHROTTLED_METRIC_TYPES:
        m._update_interval_seconds = None
    elif isinstance(frequency, str):
        m._update_interval_seconds = AUTO_UPDATE_INTERVALS[frequency].get(
            descriptor.metric_type, AUTO_UPDATE_INTERVAL_DEFAULT
        )
    else:
        m._update_interval_seconds = frequency
    return m


@pytest.mark.parametrize(
    "metric_type",
    [MetricType.PERCENTAGE, MetricType.ELECTRIC_STORAGE_PERCENTAGE, MetricType.HUMIDITY],
)
@pytest.mark.parametrize("update_frequency", [None, "auto", "auto_unthrottled", 0, 5, 30])
def test_percentage_metrics_are_always_unthrottled(metric_type: MetricType, update_frequency: str | int | None) -> None:
    """Percentage-family metrics should publish every changed value regardless of frequency."""
    hub = MagicMock()
    hub._update_frequency_seconds = update_frequency
    hub._loop = MagicMock()
    hub._loop.is_running.return_value = True
    metric = _make_metric(descriptor=_make_descriptor(metric_type=metric_type), hub=hub)
    metric.on_update = MagicMock()

    assert metric.update_interval_seconds is None

    with patch("victron_mqtt.metric.time.monotonic", side_effect=[10, 11, 12]):
        metric._handle_message(10, MagicMock())
        metric._handle_message(20, MagicMock())
        metric._handle_message(30, MagicMock())

    assert hub._loop.call_soon_threadsafe.call_count == 3


def _make_parsed_topic(device_type: DeviceType, device_id: str, installation_id: str) -> ParsedTopic:
    return ParsedTopic(
        installation_id=installation_id,
        device_id=device_id,
        device_type=device_type,
        wildcards_with_device_type=f"N/##installation_id##/{device_type.code}/+/Soc",
        wildcards_without_device_type="N/##installation_id##/##device_id##/Soc",
        full_topic=f"N/{installation_id}/{device_type.code}/{device_id}/Soc",
    )


def _make_device(device_type: DeviceType = DeviceType.BATTERY, device_id: str = "0") -> Device:
    pt = _make_parsed_topic(device_type=device_type, device_id=device_id, installation_id="123")
    desc = _make_descriptor()
    return Device(unique_id=f"{device_type.code}_{device_id}", parsed_topic=pt, descriptor=desc)


# ═══════════════════════════════════════════════════════════════════════════
# Hub tests (from test_coverage.py)
# ═══════════════════════════════════════════════════════════════════════════


class TestHubValidation:
    """Test Hub constructor validation (lines 157, 159)."""

    def test_empty_host_raises(self):
        with pytest.raises(ValueError, match="host must be a non-empty string"):
            Hub(host="", port=1883, username=None, password=None, use_ssl=False)

    def test_invalid_port_zero(self):
        with pytest.raises(ValueError, match="port must be an integer"):
            Hub(host="localhost", port=0, username=None, password=None, use_ssl=False)

    def test_invalid_port_too_large(self):
        with pytest.raises(ValueError, match="port must be an integer"):
            Hub(host="localhost", port=70000, username=None, password=None, use_ssl=False)


class TestHubProperties:
    """Test Hub property accessors (lines 888, 893, 898, 954)."""

    @pytest.mark.asyncio
    async def test_model_name(self):
        hub = await create_mocked_hub()
        assert hub.model_name is None

        await inject_message(hub, "N/123/system/0/ProductName", '{"value": "Cerbo GX"}')
        await finalize_injection(hub)

        assert hub.model_name == "Cerbo GX"

    def test_topic_prefix(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False, topic_prefix="myprefix")
        assert hub.topic_prefix == "myprefix"

    def test_connected(self):
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            hub = Hub("localhost", 1883, None, None, False)
            hub._client = mock_client
            mock_client.is_connected.return_value = True
        assert hub.connected is True

    def test_on_new_metric_property(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False)
        assert hub.on_new_metric is None
        callback = MagicMock()
        hub.on_new_metric = callback
        assert hub.on_new_metric is callback


class TestHubTopicPrefix:
    """Test topic prefix add/remove methods (lines 791, 797-799)."""

    def test_add_prefix(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False, topic_prefix="prefix")
        assert hub._add_topic_prefix("N/123/test") == "prefix/N/123/test"

    def test_add_prefix_none(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False)
        assert hub._add_topic_prefix("N/123/test") == "N/123/test"

    def test_remove_prefix(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False, topic_prefix="prefix")
        assert hub._remove_topic_prefix("prefix/N/123/test") == "N/123/test"

    def test_remove_prefix_none(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False)
        assert hub._remove_topic_prefix("N/123/test") == "N/123/test"

    def test_remove_prefix_no_match(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False, topic_prefix="prefix")
        assert hub._remove_topic_prefix("other/N/123/test") == "other/N/123/test"


class TestHubKeepaliveEcho:
    """Test get_keepalive_echo static method (lines 975-977)."""

    def test_valid_echo(self):
        payload = json.dumps({"full-publish-completed-echo": "echo123"})
        assert Hub.get_keepalive_echo(payload) == "echo123"

    def test_malformed_json(self):
        assert Hub.get_keepalive_echo("not json") is None

    def test_missing_key(self):
        payload = json.dumps({"other": "value"})
        assert Hub.get_keepalive_echo(payload) is None

    def test_empty_string(self):
        assert Hub.get_keepalive_echo("") is None


class TestHubSSL:
    """Test SSL setup path (lines 285-290)."""

    def test_ssl_context_setup(self):
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            hub = Hub("localhost", 8883, None, None, True)
        assert hub.use_ssl is True


class TestHubReadOnlyMode:
    """Test READ_ONLY operation mode (line 207, 214-217)."""

    def test_read_only_mode_filters_writable(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False, operation_mode=OperationMode.READ_ONLY)
        # In READ_ONLY, writable topics should be converted to sensors
        # Just verify the hub was created without error
        assert hub._operation_mode == OperationMode.READ_ONLY


class TestHubKeepaliveNotConnected:
    """Test keepalive when not connected (lines 622-624)."""

    def test_keepalive_not_connected(self):
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            mock_client.is_connected.return_value = False
            hub = Hub("localhost", 1883, None, None, False, installation_id="123")
        # Should return early without error
        hub._keepalive()


class TestHubOnLog:
    """Test _on_log callback (line 343)."""

    def test_on_log(self):
        with patch("victron_mqtt.hub.mqtt.Client"):
            hub = Hub("localhost", 1883, None, None, False)
        # Should not raise
        hub._on_log(MagicMock(spec=Client), None, logging.DEBUG, "test message")


@pytest.mark.asyncio
class TestHubConnectionErrors:
    """Test connection timeout and error paths."""

    async def test_connect_timeout(self):
        """Test connection timeout raises CannotConnectError (lines 841-843)."""
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            mock_client.is_connected.return_value = False
            hub = Hub("localhost", 1883, None, None, False)
            # connect_async is called but _connected_event is never set → timeout
            with (
                pytest.raises(CannotConnectError, match="Timeout"),
                patch.object(
                    hub, "_wait_for_connect", side_effect=CannotConnectError("Timeout waiting for first connection")
                ),
            ):
                await hub.connect()

    async def test_wait_for_refresh_timeout(self):
        """Test first refresh timeout raises CannotConnectError (lines 851-853)."""
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            mock_client.is_connected.return_value = True
            hub = Hub("localhost", 1883, None, None, False, installation_id="123")
            hub._client = mock_client
            hub._first_full_publish = False
            with (
                pytest.raises(CannotConnectError, match="Timeout"),
                patch.object(hub._first_refresh_event, "wait", side_effect=asyncio.TimeoutError),
            ):
                # Patch the event wait to timeout
                await hub.wait_for_first_refresh()


class TestHubOnConnectFail:
    """Test _on_connect_fail callback (line 911)."""

    def test_on_connect_fail_first_connect(self):
        with patch("victron_mqtt.hub.mqtt.Client") as mock_cls:
            mock_client = MagicMock()
            mock_cls.return_value = mock_client
            hub = Hub("localhost", 1883, None, None, False)
            hub._client = mock_client
        hub._first_connect = True
        hub._connect_failed_attempts = 0
        hub._on_connect_fail(mock_client, None)
        assert hub._connect_failed_attempts == 1


# ═══════════════════════════════════════════════════════════════════════════
# Metric tests (from test_coverage.py)
# ═══════════════════════════════════════════════════════════════════════════


class TestMetricFormatValue:
    """Test format_value method (lines 108-115)."""

    def test_format_none(self):
        m = _make_metric()
        assert m.format_value(None) == ""

    def test_format_float_precision_zero(self):
        desc = _make_descriptor(
            precision=0, metric_type=MetricType.NONE, unit_of_measurement="W", value_type=ValueType.FLOAT
        )
        m = _make_metric(descriptor=desc)
        # NONE metric_type + FLOAT value_type keeps precision
        assert m.format_value(3.7) == "3 W"

    def test_format_no_unit(self):
        desc = _make_descriptor(metric_type=MetricType.NONE, unit_of_measurement=None, value_type=ValueType.STRING)
        m = _make_metric(descriptor=desc)
        assert m.format_value(42) == "42"

    def test_format_with_unit(self):
        m = _make_metric()
        assert m.format_value(85.0) == "85.0 %"


class TestMetricFormattedValue:
    """Test formatted_value property (line 120)."""

    def test_formatted_value(self):
        m = _make_metric()
        m._value = 42.5
        assert m.formatted_value == "42.5 %"


class TestMetricProperties:
    """Test metric property accessors (lines 158, 163, 168, 173)."""

    @pytest.mark.parametrize("value_type", list(ValueType))
    def test_value_type(self, value_type: ValueType) -> None:
        metric = _make_metric(value_type=value_type)
        assert metric.value_type is value_type
        assert Metric.value_type.fset is None

    def test_value_type_public_export(self) -> None:
        assert victron_mqtt.ValueType is ValueType
        assert "ValueType" in victron_mqtt.__all__

    def test_metric_type(self):
        m = _make_metric()
        assert m.metric_type == MetricType.ELECTRIC_STORAGE_PERCENTAGE

    def test_metric_nature(self):
        m = _make_metric()
        assert m.metric_nature == MetricNature.MEASUREMENT

    def test_metric_kind(self):
        m = _make_metric()
        assert m.metric_kind == MetricKind.SENSOR

    def test_description(self):
        m = _make_metric()
        assert m.description == "Describes the test metric."

    def test_generic_metadata_comes_from_descriptor(self):
        m = _make_metric()
        assert m.generic_short_id == "test_metric"
        assert m.generic_name == "Test Metric"

    def test_precision(self):
        desc = _make_descriptor(precision=2)
        m = _make_metric(descriptor=desc)
        assert m.precision == 2


class TestMetricOnUpdate:
    """Test update callback scheduling."""

    def test_missing_callback_logs_why_update_was_not_scheduled(self):
        metric = _make_metric()
        log = MagicMock()

        with patch("victron_mqtt.metric.time.monotonic", return_value=10.0):
            metric._handle_message(70.0, log)

        log.assert_any_call(
            "Metric %s update not scheduled: %s (value=%r, available=%s, last_seen=%.2f, last_notified=%.2f)",
            metric.unique_id,
            "on_update callback is not registered",
            70.0,
            True,
            10.0,
            0.0,
        )

    def test_stopped_loop_logs_why_update_was_not_scheduled(self):
        metric = _make_metric()
        metric.on_update = MagicMock()
        log = MagicMock()

        with patch("victron_mqtt.metric.time.monotonic", return_value=10.0):
            metric._handle_message(70.0, log)

        log.assert_any_call(
            "Metric %s update not scheduled: %s (value=%r, available=%s, last_seen=%.2f, last_notified=%.2f)",
            metric.unique_id,
            "event loop is not running",
            70.0,
            True,
            10.0,
            0.0,
        )

    def test_scheduling_failure_leaves_value_pending(self):
        hub = MagicMock()
        hub._update_frequency_seconds = 0
        hub._loop = MagicMock()
        hub._loop.is_running.return_value = True
        hub._loop.call_soon_threadsafe.side_effect = RuntimeError("loop closed")
        metric = _make_metric(hub=hub)
        metric.on_update = MagicMock()

        with patch("victron_mqtt.metric.time.monotonic", return_value=10.0):
            metric._handle_message(70.0, MagicMock())

        assert metric._last_seen == 10.0
        assert metric._last_notified == 0.0


class TestMetricKeepalive:
    """Test _keepalive method paths (lines 201-205)."""

    def test_keepalive_updated_not_published(self):
        """Line 201-202: Metric updated but not yet published."""
        m = _make_metric()
        m._value = 42.0
        m._available = True
        m._last_seen = 10.0
        m._last_notified = 5.0
        log = MagicMock()
        m._keepalive(force_invalidate=False, log_debug=log)
        # Should have re-published (called _handle_message)
        log.assert_any_call(
            "Metric %s was last seen at %.2f but last notified at %.2f, re-publishing",
            m.unique_id,
            10.0,
            5.0,
        )

    def test_keepalive_up_to_date(self):
        """Line 204: Metric is current."""
        m = _make_metric()
        m._value = 42.0
        m._last_seen = 5.0
        m._last_notified = 10.0
        log = MagicMock()
        m._keepalive(force_invalidate=False, log_debug=log)
        log.assert_called()

    def test_keepalive_invalidates_stale_metric(self):
        """A stale metric retains its last value while becoming unavailable."""
        m = _make_metric()
        m._value = 42.0
        m._available = True
        m._last_seen = 5.0
        m._last_notified = 5.0
        log = MagicMock()
        with patch("victron_mqtt.metric.time.monotonic", return_value=100.0):
            m._keepalive(force_invalidate=False, log_debug=log, stale_timeout=50.0)
        assert m._value == 42.0
        assert m.available is False

    def test_keepalive_invalidates_stale_nullable_metric(self):
        """A nullable metric with a current null value can still become unavailable."""
        m = _make_metric(descriptor=_make_descriptor(nullable=True))
        m._available = True
        m._last_seen = 5.0
        m._last_notified = 5.0
        log = MagicMock()
        with patch("victron_mqtt.metric.time.monotonic", return_value=100.0):
            m._keepalive(force_invalidate=False, log_debug=log, stale_timeout=50.0)
        assert m.value is None
        assert m.available is False

    def test_keepalive_keeps_fresh_metric(self):
        """A metric seen within the timeout keeps its value."""
        m = _make_metric()
        m._value = 42.0
        m._available = True
        m._last_seen = 90.0
        m._last_notified = 90.0
        log = MagicMock()
        with patch("victron_mqtt.metric.time.monotonic", return_value=100.0):
            m._keepalive(force_invalidate=False, log_debug=log, stale_timeout=50.0)
        assert m._value == 42.0

    def test_keepalive_no_timeout_keeps_value(self):
        """Without a timeout, an up-to-date metric is untouched (back-compat)."""
        m = _make_metric()
        m._value = 42.0
        m._last_seen = 5.0
        m._last_notified = 10.0
        log = MagicMock()
        m._keepalive(force_invalidate=False, log_debug=log)
        assert m._value == 42.0


# ═══════════════════════════════════════════════════════════════════════════
# Device tests
# ═══════════════════════════════════════════════════════════════════════════


class TestDeviceProperties:
    """Test device property setters and getters (lines 68-88, 213, 222, 279)."""

    def test_set_model_property(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="model",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": "SmartSolar 150/35"}')
        assert dev.model == "SmartSolar 150/35"

    def test_set_manufacturer_property(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="manufacturer",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": "Victron Energy"}')
        assert dev.manufacturer == "Victron Energy"

    def test_set_serial_number_property(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="serial_number",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": "HQ123456789"}')
        assert dev.serial_number == "HQ123456789"

    def test_set_firmware_version_property(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="firmware_version",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": "v3.40"}')
        assert dev.firmware_version == "v3.40"

    def test_set_custom_name_property(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="custom_name",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": "MyBattery"}')
        assert dev.custom_name == "MyBattery"

    def test_store_product_id(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="victron_productid",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.INT,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": 4660}')
        assert dev.product_id == 0x1234

    def test_product_id_unknown_when_absent(self):
        dev = _make_device()
        assert dev.product_id is None

    def test_product_id_requires_int(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="victron_productid",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        with pytest.raises(AssertionError, match="ProductId must be an int"):
            dev._set_device_property_from_topic(desc, '{"value": "4660"}')
        assert dev.product_id is None

    def test_unknown_property_logs_warning(self, caplog: pytest.LogCaptureFixture):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="unsupported_property",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        with caplog.at_level(logging.WARNING):
            dev._set_device_property_from_topic(desc, '{"value": "Ignored"}')
        assert "Unhandled device property unsupported_property" in caplog.text
        assert not hasattr(dev, "_unsupported_property")

    def test_none_payload_ignored(self):
        dev = _make_device()
        desc = _make_descriptor(
            short_id="model",
            message_type=MetricKind.ATTRIBUTE,
            value_type=ValueType.STRING,
            metric_type=MetricType.NONE,
        )
        dev._set_device_property_from_topic(desc, '{"value": null}')
        assert dev.model is None

    def test_device_name_with_custom_name(self):
        dev = _make_device()
        dev._custom_name = "Custom Battery"
        assert dev.name == "Custom Battery"

    def test_device_name_with_model(self):
        dev = _make_device()
        dev._model = "SmartSolar 150/35"
        assert dev.name == "SmartSolar 150/35"

    def test_device_name_fallback_to_type(self):
        dev = _make_device()
        assert dev.name == "Battery"

    def test_fallback_placeholder_repr(self):
        dev = _make_device()
        pt = MagicMock()
        td = MagicMock()
        fp = FallbackPlaceholder(device=dev, parsed_topic=pt, topic_descriptor=td, value=True)
        r = repr(fp)
        assert "FallbackPlaceholder" in r


# ═══════════════════════════════════════════════════════════════════════════
# WritableMetric tests (from test_coverage.py)
# ═══════════════════════════════════════════════════════════════════════════


class TestMetricEnumValues:
    """Test enum_values property (line 100)."""

    def test_enum_values_with_enum(self):
        desc = _make_descriptor(
            value_type=ValueType.ENUM,
            enum=GenericOnOff,
            message_type=MetricKind.SWITCH,
        )
        wm = Metric.__new__(Metric)
        wm._descriptor = desc
        assert wm.enum_values == ["off", "on"]

    def test_enum_values_without_enum(self):
        desc = _make_descriptor()
        wm = Metric.__new__(Metric)
        wm._descriptor = desc
        assert wm.enum_values is None


class TestWritableMetricBitmask:
    """Test bitmask wrapping path (lines 119-121)."""

    def test_wrap_bitmask_value(self):
        desc = _make_descriptor(
            value_type=ValueType.BITMASK,
            enum=GenericOnOff,
            message_type=MetricKind.SENSOR,
        )
        payload = WritableMetric._wrap_payload(desc, GenericOnOff.OFF)
        data = json.loads(payload)
        assert data["value"] == 0


@pytest.fixture(params=[ValueType.STRING, ValueType.JSON])
def text_descriptor(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> TopicDescriptor:
    descriptor = TopicDescriptor(
        topic="N/{installation_id}/battery/{device_id}/Text",
        message_type=MetricKind.TEXT,
        short_id="battery_text",
        name="Text",
        description="Writable text for testing.",
        value_type=request.param,
    )
    monkeypatch.setattr(hub_module, "topics", [*topics, descriptor])
    return descriptor


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["Updated text", "", "  text  ", "00123", 'Line 1\n"Line 2"\\', "\u00e9\u4f60\u597d"])
@pytest.mark.parametrize("use_value_setter", [False, True])
async def test_text_metric_writes_strings(text_descriptor: TopicDescriptor, value: str, use_value_setter: bool) -> None:
    assert victron_mqtt.MetricKind.TEXT.value == "text"
    hub = await create_mocked_hub()
    try:
        await inject_message(hub, "N/123/battery/0/Text", '{"value": "Initial"}')
        await finalize_injection(hub, disconnect=False)
        metric = hub.get_metric("battery_0_battery_text")
        assert isinstance(metric, WritableMetric)
        assert metric.metric_kind == MetricKind.TEXT
        assert metric.value == "Initial"
        assert metric.formatted_value == "Initial"
        assert metric.value_type is text_descriptor.value_type

        with patch.object(hub._client, "publish", wraps=hub._client.publish) as publish:
            if use_value_setter:
                metric.value = value
            else:
                metric.set(value)
            publish.assert_called_once_with("W/123/battery/0/Text", json.dumps({"value": value}))

        await sleep_short()
        assert metric.value == value
        assert isinstance(metric.value, str)
        assert metric.formatted_value == value
    finally:
        await hub.disconnect()


@pytest.mark.asyncio
async def test_text_metric_is_read_only_sensor(text_descriptor: TopicDescriptor) -> None:
    hub = await create_mocked_hub(operation_mode=OperationMode.READ_ONLY)
    try:
        await inject_message(hub, "N/123/battery/0/Text", '{"value": "Initial"}')
        await finalize_injection(hub, disconnect=False)
        metric = hub.get_metric("battery_0_battery_text")
        assert isinstance(metric, Metric)
        assert not isinstance(metric, WritableMetric)
        assert metric.metric_kind == MetricKind.SENSOR
        assert metric.value_type is text_descriptor.value_type
        assert metric.value == "Initial"
        assert text_descriptor.message_type == MetricKind.TEXT

        await inject_message(hub, "N/123/battery/0/Text", '{"value": ""}')
        assert metric.value == ""
    finally:
        await hub.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "writable"),
    [
        (MetricKind.SWITCH, True),
        (MetricKind.NUMBER, True),
        (MetricKind.SELECT, True),
        (MetricKind.BUTTON, True),
        (MetricKind.TIME, True),
        (MetricKind.TEXT, True),
        (MetricKind.DYNAMIC, False),
        (MetricKind.SENSOR, False),
    ],
)
@pytest.mark.parametrize("operation_mode", [OperationMode.FULL, OperationMode.READ_ONLY, OperationMode.EXPERIMENTAL])
async def test_formula_metric_writability(
    text_descriptor: TopicDescriptor, kind: MetricKind, writable: bool, operation_mode: OperationMode
) -> None:
    hub = await create_mocked_hub(operation_mode=operation_mode)
    try:
        await inject_message(hub, "N/123/battery/0/Text", '{"value": "Initial"}')
        await finalize_injection(hub, disconnect=False)
        descriptor = TopicDescriptor(
            topic="$$func/battery/test_text_read:test_text_write",
            message_type=kind,
            short_id="battery_formula_text",
            name="Formula text",
            description="Writable formula text for testing.",
            value_type=text_descriptor.value_type,
            output_type="output_type:0" if kind == MetricKind.DYNAMIC else None,
            labels="labels:[]" if kind == MetricKind.DYNAMIC else None,
        )
        with (
            patch("victron_mqtt._victron_formulas.test_text_read", return_value=("Initial", None), create=True) as read,
            patch(
                "victron_mqtt._victron_formulas.test_text_write",
                return_value=("Updated text", None),
                create=True,
            ) as write,
        ):
            metric = hub.devices["battery_0"]._add_formula_metric(descriptor, hub, {})
            read_only = writable and operation_mode == OperationMode.READ_ONLY
            expected_kind = (
                (MetricKind.BINARY_SENSOR if kind == MetricKind.SWITCH else MetricKind.SENSOR) if read_only else kind
            )
            assert isinstance(metric, WritableFormulaMetric) is (writable and not read_only)
            assert metric.metric_kind == expected_kind
            assert metric.value_type is text_descriptor.value_type
            assert descriptor.message_type == kind
            metric.init({}, logger.debug)
            if isinstance(metric, WritableFormulaMetric):
                metric.set("Updated text")
                write.assert_called_once_with("Updated text", {}, None)
                assert metric.value == "Updated text"
            else:
                assert not hasattr(metric, "set")
                write.assert_not_called()
                assert metric.value == "Initial"
                read.return_value = ("Refreshed text", None)
                metric._handle_formula(logger.debug)
                assert metric.value == "Refreshed text"
    finally:
        await hub.disconnect()


def test_writable_metric_wraps_epoch_datetime():
    """Test EPOCH values are writable through the generic payload dispatcher."""
    desc = _make_descriptor(
        value_type=ValueType.EPOCH,
        metric_type=MetricType.TIMESTAMP,
        message_type=MetricKind.TIME,
    )
    value = datetime.datetime(2026, 9, 1, tzinfo=datetime.UTC)

    payload = WritableMetric._wrap_payload(desc, value)

    assert json.loads(payload) == {"value": value.timestamp()}


class TestWritableFormulaMetricKeepalive:
    """Test WritableFormulaMetric _keepalive (line 43)."""

    def test_keepalive_is_noop(self):
        hub = MagicMock()
        hub._update_frequency_seconds = 0
        hub._loop = MagicMock()
        hub._loop.is_running.return_value = False
        hub._topic_log_info = None

        desc = _make_descriptor(is_formula=True)
        log = MagicMock()

        wfm = WritableFormulaMetric.__new__(WritableFormulaMetric)
        wfm._descriptor = desc
        wfm._short_id = desc.short_id
        wfm._unique_id = "dev_test_metric"
        wfm._value = None
        wfm._hub = hub
        wfm._on_update = None
        wfm._key_values = {}
        wfm._last_seen = 0.0
        wfm._last_notified = 0.0
        wfm._depend_on_me = []
        wfm._update_interval_seconds = 0

        wfm._keepalive(force_invalidate=False, log_debug=log)
        log.assert_called()


class TestWritableFormulaMetricSet:
    """Test WritableFormulaMetric set when formula returns None (lines 54-56)."""

    def test_set_formula_returns_none(self):
        hub = MagicMock()
        hub._update_frequency_seconds = 0
        hub._loop = MagicMock()
        hub._loop.is_running.return_value = False
        hub._topic_log_info = None

        desc = _make_descriptor(is_formula=True)

        def write_func(_value: object, _depends_on: dict[str, object], _state: object) -> None:
            return None

        wfm = WritableFormulaMetric.__new__(WritableFormulaMetric)
        wfm._device = _make_device()
        wfm._descriptor = desc
        wfm._short_id = desc.short_id
        wfm._unique_id = "dev_test_metric"
        wfm._value = 42
        wfm._available = True
        wfm._hub = hub
        wfm._on_update = None
        wfm._key_values = {}
        wfm._last_seen = 0.0
        wfm._last_notified = 0.0
        wfm._depend_on_me = []
        wfm._update_interval_seconds = 0
        wfm._value_scale = None
        wfm._func = MagicMock()
        wfm._write_func = write_func
        wfm._depends_on = {}
        wfm.transient_state = None

        wfm.set("test")
        # Formula returned None, so value should be set to None
        assert wfm._value is None


# ═══════════════════════════════════════════════════════════════════════════
# Formula tests (from test_coverage.py)
# ═══════════════════════════════════════════════════════════════════════════


class TestFormulaMetricNoneReturn:
    """Test FormulaMetric when formula returns None (lines 57-59)."""

    def test_formula_returns_none(self):
        hub = MagicMock()
        hub._update_frequency_seconds = 0
        hub._loop = MagicMock()
        hub._loop.is_running.return_value = False
        hub._topic_log_info = None

        desc = _make_descriptor(is_formula=True)
        log = MagicMock()

        def formula_none(_depends_on: dict[str, object], _state: object) -> None:
            return None

        fm = FormulaMetric.__new__(FormulaMetric)
        fm._device = _make_device()
        fm._descriptor = desc
        fm._short_id = desc.short_id
        fm._unique_id = "dev_test_metric"
        fm._value = None
        fm._available = False
        fm._hub = hub
        fm._on_update = None
        fm._key_values = {}
        fm._last_seen = 0.0
        fm._last_notified = 0.0
        fm._depend_on_me = []
        fm._update_interval_seconds = 0
        fm._value_scale = None
        fm._func = formula_none
        fm._depends_on = {}
        fm._required_dependency_short_ids = set()
        fm.transient_state = None

        fm._handle_formula(log)
        # formula returned None, so value should be None
        assert fm._value is None


class TestScheduleChargeFormulas:
    """Test _victron_formulas schedule charge functions (lines 58, 80, 84-87)."""

    def test_schedule_charge_enabled_none_value(self):
        metric = MagicMock()
        metric.value = None
        result = schedule_charge_enabled({"m": metric}, None)
        assert result == (None, None)

    def test_schedule_charge_enabled_on(self):
        metric = MagicMock()
        metric.value = ChargeSchedule.MONDAY
        result = schedule_charge_enabled({"m": metric}, None)
        assert result[0] == GenericOnOff.ON

    def test_schedule_charge_enabled_off(self):
        metric = MagicMock()
        metric.value = ChargeSchedule.DISABLED_MONDAY
        result = schedule_charge_enabled({"m": metric}, None)
        assert result[0] == GenericOnOff.OFF

    def test_schedule_set_enable_disabled_sunday(self):
        """Line 79-80: Enable when currently DISABLED_SUNDAY."""
        metric = MagicMock(spec=WritableMetric)
        metric.value = ChargeSchedule.DISABLED_SUNDAY
        result = schedule_charge_enabled_set(GenericOnOff.ON, {"m": metric}, None)
        metric.set.assert_called_once_with(ChargeSchedule.SUNDAY)
        assert result[0] == GenericOnOff.ON

    def test_schedule_set_enable_negative_code(self):
        """Line 81-82: Enable with negative schedule code."""
        metric = MagicMock(spec=WritableMetric)
        schedule_val = MagicMock(spec=ChargeSchedule)
        schedule_val.code = -1
        type(metric).value = schedule_val
        metric.value = schedule_val
        result = schedule_charge_enabled_set(GenericOnOff.ON, {"m": metric}, None)
        assert result[0] == GenericOnOff.ON

    def test_schedule_set_disable_sunday(self):
        """Line 84-85: Disable when currently SUNDAY."""
        metric = MagicMock(spec=WritableMetric)
        metric.value = ChargeSchedule.SUNDAY
        result = schedule_charge_enabled_set(GenericOnOff.OFF, {"m": metric}, None)
        metric.set.assert_called_once_with(ChargeSchedule.DISABLED_SUNDAY)
        assert result[0] == GenericOnOff.OFF

    def test_schedule_set_disable_positive_code(self):
        """Line 86-87: Disable with positive schedule code."""
        metric = MagicMock(spec=WritableMetric)
        schedule_val = MagicMock(spec=ChargeSchedule)
        schedule_val.code = 1
        type(metric).value = schedule_val
        metric.value = schedule_val
        result = schedule_charge_enabled_set(GenericOnOff.OFF, {"m": metric}, None)
        assert result[0] == GenericOnOff.OFF

    def test_schedule_set_with_string_id_off(self):
        """Passing string id 'off' should resolve via from_id_or_string."""
        metric = MagicMock(spec=WritableMetric)
        schedule_val = MagicMock(spec=ChargeSchedule)
        schedule_val.code = 1
        type(metric).value = schedule_val
        metric.value = schedule_val
        result = schedule_charge_enabled_set("off", {"m": metric}, None)
        assert result[0] == GenericOnOff.OFF

    def test_schedule_set_with_string_id_on(self):
        """Passing string id 'on' should resolve via from_id_or_string."""
        metric = MagicMock(spec=WritableMetric)
        metric.value = ChargeSchedule.DISABLED_SUNDAY
        result = schedule_charge_enabled_set("on", {"m": metric}, None)
        metric.set.assert_called_once_with(ChargeSchedule.SUNDAY)
        assert result[0] == GenericOnOff.ON


class TestLeftRiemannSum:
    """Test left_riemann_sum formula (lines 44-47)."""

    def test_left_riemann_sum_first_call(self):
        metric = MagicMock()
        metric.value = 1000.0  # 1000W
        result = left_riemann_sum({"m": metric}, None)
        assert result is not None
        value, state = result
        assert value == 0.0  # First call, no energy yet
        assert isinstance(state, LRSLastReading)

    def test_left_riemann_sum_none_value(self):
        metric = MagicMock()
        metric.value = None
        result = left_riemann_sum({"m": metric}, None)
        assert result is None


@pytest.mark.asyncio
async def test_energy_checkpoint_restart(tmp_path: Path) -> None:
    """Restore all cumulative native totals before discovery callbacks, without integrating downtime."""
    path = tmp_path / "missing" / "energy.json"
    power = "N/123/system/0/Dc/Battery/Power"
    pv_power = "N/123/system/0/Dc/Pv/Power"
    charge = "system_0_system_dc_battery_charge_energy"
    discharge = "system_0_system_dc_battery_discharge_energy"
    pv = "system_0_system_dc_pv_energy"
    with patch("victron_mqtt.formula_common.time") as clock:
        hub = await create_mocked_hub(checkpoint_path=str(path))
        clock.monotonic.return_value = 10
        await inject_message(hub, power, '{"value": 1000}')
        await inject_message(hub, pv_power, '{"value": 2000}')
        await inject_message(hub, "N/123/battery/7/History/ChargedEnergy", '{"value": 42}')
        await finalize_injection(hub, disconnect=False)
        clock.monotonic.return_value = 20
        await inject_message(hub, power, '{"value": -2000}')
        await inject_message(hub, pv_power, '{"value": 2000}')
        clock.monotonic.return_value = 27
        await inject_message(hub, power, '{"value": 1000}')
        hub._keepalive_metrics(force_invalidate=True)
        assert not hub._all_metrics[charge].available
        await hub.disconnect()

        assert json.loads(path.read_text())["totals"] == pytest.approx(
            {f"123/{charge}": 10 / 3600, f"123/{discharge}": 14 / 3600, f"123/{pv}": 20 / 3600}
        )
        resumed = await create_mocked_hub(checkpoint_path=str(path))
        discovered: dict[str, MetricValue] = {}

        def capture(_hub: Hub, _device: Device, metric: Metric) -> None:
            discovered[metric.unique_id] = metric.value

        resumed.on_new_metric = capture
        clock.monotonic.return_value = 100_000
        await inject_message(resumed, power, '{"value": 900}')
        await inject_message(resumed, pv_power, '{"value": 0}')
        await inject_message(resumed, "N/123/system/7/Dc/Battery/Power", '{"value": 1000}')
        await finalize_injection(resumed, disconnect=False)
        assert discovered[charge] == 0.003
        assert discovered[discharge] == 0.004
        assert discovered[pv] == 0.006
        assert discovered["system_7_system_dc_battery_charge_energy"] == 0
        clock.monotonic.return_value += 2.4
        await inject_message(resumed, power, '{"value": -2000}')
        resumed._on_disconnect(resumed._client, None, DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT))
        resumed._on_connect(resumed._client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK))
        await sleep_short()
        clock.monotonic.return_value += 6
        await inject_message(resumed, power, '{"value": 900}')
        await resumed.disconnect()
        totals = json.loads(path.read_text())["totals"]
        assert totals[f"123/{charge}"] == pytest.approx((10 + 0.9 * 2.4) / 3600)
        assert totals[f"123/{discharge}"] == pytest.approx((14 + 2 * 6) / 3600)
        assert totals[f"123/{pv}"] == pytest.approx(20 / 3600)

        other = await create_mocked_hub(installation_id="other", checkpoint_path=str(path))
        await inject_message(other, "N/other/system/0/Dc/Battery/Power", '{"value": 1000}')
        await finalize_injection(other)
        assert other._all_metrics[charge].value == 0
        assert other._all_metrics[discharge].value == 0
        assert json.loads(path.read_text())["totals"][f"123/{charge}"] == totals[f"123/{charge}"]


@pytest.mark.asyncio
async def test_energy_checkpoint_disabled() -> None:
    with patch.object(hub_module, "Checkpoint") as factory:
        hub = await create_mocked_hub()
        await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": 1000}')
        await finalize_injection(hub)
        assert hub._all_metrics["system_0_system_dc_battery_charge_energy"].value == 0
        factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("{", "Ignoring damaged energy checkpoint"),
        ('{"version": "1", "totals": {}}', "Ignoring damaged energy checkpoint"),
        ('{"version": 1, "totals": {"123/x": -1}}', "Ignoring invalid energy total"),
    ],
)
async def test_energy_checkpoint_damaged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, contents: str, message: str
) -> None:
    """Damaged content is ignored once and replaced by the next save, even with no new totals."""
    path = tmp_path / "energy.json"
    path.write_text(contents)
    hub = await create_mocked_hub(checkpoint_path=str(path))
    await hub.disconnect()
    assert message in caplog.text
    assert json.loads(path.read_text()) == {"version": 1, "totals": {}}


@pytest.mark.asyncio
async def test_energy_checkpoint_newer_version(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    contents = '{"version": 2, "totals": {}}'
    path = tmp_path / "energy.json"
    path.write_text(contents)
    hub = await create_mocked_hub(checkpoint_path=str(path))
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": 1000}')
    await finalize_injection(hub)
    assert hub._all_metrics["system_0_system_dc_battery_charge_energy"].value == 0
    assert "Cannot read energy checkpoint" in caplog.text
    assert path.read_text() == contents


@pytest.mark.asyncio
async def test_energy_checkpoint_failed_replace(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "energy.json"
    charge = "system_0_system_dc_battery_charge_energy"
    discharge = "system_0_system_dc_battery_discharge_energy"
    original = json.dumps({"version": 1, "totals": {f"123/{charge}": 1.25, f"123/{discharge}": -3}})
    path.write_text(original)
    hub = await create_mocked_hub(checkpoint_path=str(path))
    await inject_message(hub, "N/123/system/0/Dc/Battery/Power", '{"value": 500}')
    await finalize_injection(hub, disconnect=False)
    assert hub._all_metrics[charge].value == 1.25
    assert hub._all_metrics[discharge].value == 0
    assert "Ignoring invalid energy total" in caplog.text
    with patch.object(Path, "replace", side_effect=PermissionError("read-only")):
        await hub.disconnect()
    assert "Cannot write energy checkpoint" in caplog.text
    assert path.read_text() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.asyncio
async def test_energy_checkpoint_flush_inflight(tmp_path: Path) -> None:
    """Shutdown waits for a periodic write and saves any newer samples after it."""
    path = tmp_path / "energy.json"
    power = "N/123/system/0/Dc/Battery/Power"
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release = threading.Event()
    with patch.object(checkpoint_module, "_INTERVAL_SECONDS", 0.02), patch("victron_mqtt.formula_common.time") as clock:
        hub = await create_mocked_hub(checkpoint_path=str(path))
        checkpoint = hub._checkpoint
        assert checkpoint is not None
        write = checkpoint._write

        def slow_write(totals: dict[str, float]) -> None:
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(5), "Checkpoint write blocked the event loop"
            write(totals)

        with patch.object(checkpoint, "_write", side_effect=slow_write) as writes:
            try:
                clock.monotonic.return_value = 1
                await inject_message(hub, power, '{"value": 1800}')
                await finalize_injection(hub, disconnect=False)
                await asyncio.wait_for(writing.wait(), 5)
                for second in range(2, 12):
                    clock.monotonic.return_value = second
                    await inject_message(hub, power, '{"value": 1800}')
                disconnect = asyncio.create_task(hub.disconnect())
                await asyncio.wait_for(checkpoint._stopping.wait(), 5)
            finally:
                release.set()
            await disconnect
        assert writes.call_count == 2
        assert json.loads(path.read_text())["totals"]["123/system_0_system_dc_battery_charge_energy"] == pytest.approx(
            0.005
        )


# ═══════════════════════════════════════════════════════════════════════════
# Dynamic MetricKind tests (SwitchableOutput State)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_state_type_dropdown_becomes_select():
    """When Settings/Type is 6 (dropdown) and Labels are set, State metric_kind should be SELECT."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 6}')
    await inject_message(
        hub, "N/123/switch/170/SwitchableOutput/0/Settings/Labels", '{"value": "[\\"Off\\", \\"Eco\\", \\"On\\"]"}'
    )
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert isinstance(metric, WritableMetric)
    assert metric.metric_kind == MetricKind.SELECT, f"Expected SELECT, got {metric.metric_kind}"
    assert metric.enum_values == ["Off", "Eco", "On"]
    assert metric.value == GenericOnOff.ON


@pytest.mark.asyncio
async def test_dimmable_output_state_switch_and_dimming_number():
    """Dimmable output should have State as SWITCH and Dimming as NUMBER on the same device."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 2}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Dimming", '{"value": 52}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]

    state_metric = device.get_metric("switch_0_state")
    assert state_metric is not None
    assert isinstance(state_metric, WritableMetric)
    assert state_metric.metric_kind == MetricKind.SWITCH
    assert state_metric.value == GenericOnOff.ON

    dimming_metric = device.get_metric("switch_0_dimming")
    assert dimming_metric is not None
    assert isinstance(dimming_metric, WritableMetric)
    assert dimming_metric.metric_kind == MetricKind.NUMBER
    assert dimming_metric.value == 52.0


@pytest.mark.asyncio
async def test_state_no_type_defaults_switch():
    """When Settings/Type is not present, State should default to SWITCH (output_type defaults to 1)."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert isinstance(metric, WritableMetric)
    assert metric.metric_kind == MetricKind.SWITCH
    assert metric.enum_values == ["off", "on"]


@pytest.mark.asyncio
async def test_state_type_dropdown_without_labels_stays_switch():
    """When Settings/Type is 6 but Labels are missing, metric_kind should stay SWITCH."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 6}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert isinstance(metric, WritableMetric)
    assert metric.metric_kind == MetricKind.SWITCH, "Without labels, should remain SWITCH"


@pytest.mark.asyncio
async def test_state_dropdown_set_by_label():
    """When State is in dropdown mode, setting by label should publish the label index."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 6}')
    await inject_message(
        hub, "N/123/switch/170/SwitchableOutput/0/Settings/Labels", '{"value": "[\\"Off\\", \\"Eco\\", \\"On\\"]"}'
    )
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 0}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert isinstance(metric, WritableMetric)
    assert metric.metric_kind == MetricKind.SELECT

    published = {}

    def mock_publish(topic: str, value: PayloadType) -> None:
        published["topic"] = topic
        published["value"] = value

    hub._publish = mock_publish  # type: ignore[assignment]

    metric.value = "Eco"

    assert published, "Expected publish to be called after setting value"
    assert published["value"] == '{"value": 1}', f"Expected published value index 1 for 'Eco', got {published['value']}"


@pytest.mark.asyncio
async def test_state_read_only_dropdown_becomes_sensor():
    """In READ_ONLY mode, DYNAMIC with DROPDOWN should resolve to SENSOR (read-only SELECT)."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.READ_ONLY)

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 6}')
    await inject_message(
        hub, "N/123/switch/170/SwitchableOutput/0/Settings/Labels", '{"value": "[\\"Off\\", \\"Eco\\", \\"On\\"]"}'
    )
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert not isinstance(metric, WritableMetric), "In READ_ONLY mode the metric should NOT be a WritableMetric"
    assert metric.metric_kind == MetricKind.SENSOR


@pytest.mark.asyncio
async def test_state_read_only_toggle_becomes_binary_sensor():
    """In READ_ONLY mode, DYNAMIC with non-dropdown type should resolve to BINARY_SENSOR (read-only SWITCH)."""
    hub: Hub = await create_mocked_hub(operation_mode=OperationMode.READ_ONLY)

    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/Settings/Type", '{"value": 1}')
    await inject_message(hub, "N/123/switch/170/SwitchableOutput/0/State", '{"value": 1}')
    await finalize_injection(hub)

    device = hub.devices["switch_170_output_0"]
    metric = device.get_metric("switch_0_state")

    assert metric is not None
    assert not isinstance(metric, WritableMetric), "In READ_ONLY mode the metric should NOT be a WritableMetric"
    assert metric.metric_kind == MetricKind.BINARY_SENSOR


@pytest.mark.asyncio
async def test_dvcc_bol_creates_switch_and_sensor():
    """Settings/Services/Bol should create a writable SWITCH and a read-only SENSOR via formula metrics."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/settings/0/Settings/Services/Bol", '{"value": 1}')
    await finalize_injection(hub)

    device = next(iter(hub.devices.values()))

    # SWITCH metric (writable, GenericOnOff via formula)
    switch_metric = device.get_metric("system_dvcc")
    assert switch_metric is not None, "SWITCH metric system_dvcc should exist"
    assert isinstance(switch_metric, WritableMetric), "system_dvcc should be writable"
    assert switch_metric.metric_kind == MetricKind.SWITCH
    assert switch_metric.value == GenericOnOff.ON

    # SENSOR metric (read-only, DVCCMode via formula)
    sensor_metric = device.get_metric("system_dvcc_state")
    assert sensor_metric is not None, "SENSOR metric system_dvcc_state should exist"
    assert not isinstance(sensor_metric, WritableMetric), "system_dvcc_state should be read-only"
    assert sensor_metric.metric_kind == MetricKind.SENSOR
    assert sensor_metric.value == DVCCMode.ON


@pytest.mark.asyncio
async def test_dvcc_bol_forced_on():
    """When DVCC is forced on (value=3), SWITCH shows ON and SENSOR shows FORCED_ON."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/settings/0/Settings/Services/Bol", '{"value": 3}')
    await finalize_injection(hub)

    device = next(iter(hub.devices.values()))

    # SWITCH should show ON (bit 0 is set)
    switch_metric = device.get_metric("system_dvcc")
    assert switch_metric is not None
    assert switch_metric.value == GenericOnOff.ON

    # SENSOR should show FORCED_ON
    sensor_metric = device.get_metric("system_dvcc_state")
    assert sensor_metric is not None
    assert sensor_metric.value == DVCCMode.FORCED_ON


@pytest.mark.asyncio
async def test_dvcc_bol_forced_off():
    """When DVCC is forced off (value=2), SWITCH shows OFF and SENSOR shows FORCED_OFF."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/settings/0/Settings/Services/Bol", '{"value": 2}')
    await finalize_injection(hub)

    device = next(iter(hub.devices.values()))

    # SWITCH should show OFF (bit 0 is not set)
    switch_metric = device.get_metric("system_dvcc")
    assert switch_metric is not None
    assert switch_metric.value == GenericOnOff.OFF

    # SENSOR should show FORCED_OFF
    sensor_metric = device.get_metric("system_dvcc_state")
    assert sensor_metric is not None
    assert sensor_metric.value == DVCCMode.FORCED_OFF


@pytest.mark.asyncio
async def test_dvcc_bol_off():
    """When DVCC is off (value=0), both SWITCH and SENSOR show OFF."""
    hub: Hub = await create_mocked_hub()

    await inject_message(hub, "N/123/settings/0/Settings/Services/Bol", '{"value": 0}')
    await finalize_injection(hub)

    device = next(iter(hub.devices.values()))

    switch_metric = device.get_metric("system_dvcc")
    assert switch_metric is not None
    assert switch_metric.value == GenericOnOff.OFF

    sensor_metric = device.get_metric("system_dvcc_state")
    assert sensor_metric is not None
    assert sensor_metric.value == DVCCMode.OFF


@pytest.mark.asyncio
async def test_setup_tls_disabled():
    """No TLS setup when use_ssl is False and no ssl_context is given."""
    hub = Hub("localhost", 1883, None, None, use_ssl=False)
    hub._client = MagicMock()
    await hub._setup_tls()
    hub._client.tls_set_context.assert_not_called()


@pytest.mark.asyncio
async def test_setup_tls_default_is_unverified():
    """use_ssl without ssl_context keeps the legacy unverified context."""
    hub = Hub("localhost", 1883, None, None, use_ssl=True)
    hub._client = MagicMock()
    await hub._setup_tls()
    context = hub._client.tls_set_context.call_args[0][0]
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


@pytest.mark.asyncio
async def test_setup_tls_custom_context_used_verbatim():
    """A caller-provided ssl_context is passed through untouched."""
    custom = ssl.create_default_context()
    hub = Hub("localhost", 1883, None, None, use_ssl=True, ssl_context=custom)
    hub._client = MagicMock()
    await hub._setup_tls()
    hub._client.tls_set_context.assert_called_once_with(custom)
    assert custom.verify_mode == ssl.CERT_REQUIRED


def test_ssl_context_requires_use_ssl():
    """Providing ssl_context with use_ssl=False is rejected."""
    custom = ssl.create_default_context()
    with pytest.raises(ValueError, match="ssl_context requires use_ssl=True"):
        Hub("localhost", 1883, None, None, use_ssl=False, ssl_context=custom)


@pytest.mark.asyncio
async def test_connect_sets_up_tls():
    """connect() with use_ssl=True routes through _setup_tls and configures the client."""
    hub = Hub("localhost", 8883, None, None, use_ssl=True)
    hub._client = MagicMock()
    with (
        pytest.raises(CannotConnectError, match="Timeout"),
        patch.object(hub, "_wait_for_connect", side_effect=CannotConnectError("Timeout waiting for first connection")),
    ):
        await hub.connect()
    context = hub._client.tls_set_context.call_args[0][0]
    assert context.verify_mode == ssl.CERT_NONE


async def _inject_pulsemeter(
    hub: Hub, device_id: int = 1, aggregate: str = "283.0", count: str = "283", multiplier: str = "1.0"
) -> None:
    iid = hub.installation_id
    await inject_message(hub, f"N/{iid}/pulsemeter/{device_id}/Aggregate", f'{{"value": {aggregate}}}')
    await inject_message(hub, f"N/{iid}/pulsemeter/{device_id}/Count", f'{{"value": {count}}}')
    await inject_message(hub, f"N/{iid}/pulsemeter/{device_id}/Settings/Multiplier", f'{{"value": {multiplier}}}')
    await inject_message(hub, f"N/{iid}/pulsemeter/{device_id}/ProductId", '{"value": 41317}')


@pytest.mark.asyncio
async def test_pulsemeter_reported_fixture():
    """The pulse meter from discussion #162 exposes raw read-only values with the GX volume unit."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 1}')
    await _inject_pulsemeter(hub)
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["pulsemeter_1"]
    assert device.device_type == DeviceType.PULSEMETER
    aggregate = device.get_metric("pulsemeter_aggregate")
    count = device.get_metric("pulsemeter_count")
    multiplier = device.get_metric("pulsemeter_multiplier")
    assert aggregate is not None
    assert count is not None
    assert multiplier is not None

    assert aggregate.value == 283.0
    assert aggregate.unit_of_measurement == "L"
    assert aggregate.metric_type == MetricType.CUMULATIVE_VOLUME
    assert aggregate.metric_nature == MetricNature.NO_STATISTICS

    assert count.value == 283
    assert count.unit_of_measurement == "pulses"
    assert count.metric_nature == MetricNature.TOTAL_INCREASING

    assert multiplier.value == 1.0
    assert multiplier.unit_of_measurement == "L/pulse"
    assert multiplier.metric_type == MetricType.DYNAMIC
    assert multiplier.metric_nature == MetricNature.NO_STATISTICS

    for metric in (aggregate, count, multiplier):
        assert not isinstance(metric, WritableMetric)

    await hub_disconnect(hub)


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "unit"), [(0, "m³"), (1, "L"), (3, "gal")])
async def test_pulsemeter_volume_units(code: int, unit: str):
    """The GX volume unit is presented without converting the raw values."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", f'{{"value": {code}}}')
    await _inject_pulsemeter(hub, aggregate="12.5", multiplier="0.001")
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["pulsemeter_1"]
    aggregate = device.get_metric("pulsemeter_aggregate")
    multiplier = device.get_metric("pulsemeter_multiplier")
    assert aggregate is not None
    assert multiplier is not None
    assert aggregate.value == 12.5
    assert aggregate.unit_of_measurement == unit
    assert multiplier.value == 0.001
    assert multiplier.unit_of_measurement == f"{unit}/pulse"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_pulsemeter_imperial_gallons_presented_in_litres():
    """Imperial gallon readings are converted to litres, including later updates and republishes."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 2}')
    await _inject_pulsemeter(hub, aggregate="10.0", count="10", multiplier="1.0")
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["pulsemeter_1"]
    aggregate = device.get_metric("pulsemeter_aggregate")
    count = device.get_metric("pulsemeter_count")
    multiplier = device.get_metric("pulsemeter_multiplier")
    assert aggregate is not None
    assert count is not None
    assert multiplier is not None
    assert aggregate.unit_of_measurement == "L"
    assert multiplier.unit_of_measurement == "L/pulse"
    assert aggregate.value == pytest.approx(45.4609)
    assert multiplier.value == pytest.approx(4.54609)
    assert count.value == 10
    assert count.unit_of_measurement == "pulses"

    # Live updates are converted once; a full republish of the same raw values does not convert again.
    await _inject_pulsemeter(hub, aggregate="11.0", count="11", multiplier="1.0")
    await finalize_injection(hub, disconnect=False)
    assert aggregate.value == pytest.approx(50.00699)
    assert multiplier.value == pytest.approx(4.54609)
    assert count.value == 11
    assert isinstance(multiplier.value, float)
    assert aggregate.value == pytest.approx(11 * multiplier.value)
    aggregate._keepalive(force_invalidate=False, stale_timeout=None, log_debug=lambda *_: None)
    assert aggregate.value == pytest.approx(50.00699)

    await hub_disconnect(hub)


@pytest.mark.asyncio
@pytest.mark.parametrize("volume_unit", [None, "7", "null"])
async def test_pulsemeter_count_without_valid_volume_unit(volume_unit: str | None):
    """Count does not depend on VolumeUnit, while volume metrics wait for a valid unit."""
    hub: Hub = await create_mocked_hub()
    if volume_unit is not None:
        await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", f'{{"value": {volume_unit}}}')
    await _inject_pulsemeter(hub)
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["pulsemeter_1"]
    count = device.get_metric("pulsemeter_count")
    assert count is not None
    assert count.value == 283
    assert device.get_metric("pulsemeter_aggregate") is None
    assert device.get_metric("pulsemeter_multiplier") is None

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_pulsemeter_late_volume_unit_then_fixed():
    """Volume metrics appear once VolumeUnit arrives and keep the unit read at discovery."""
    hub: Hub = await create_mocked_hub()
    await _inject_pulsemeter(hub)
    await finalize_injection(hub, disconnect=False)
    assert hub.devices["pulsemeter_1"].get_metric("pulsemeter_aggregate") is None

    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 0}')
    await _inject_pulsemeter(hub, aggregate="0.283", multiplier="0.001")
    await finalize_injection(hub, disconnect=False)

    device = hub.devices["pulsemeter_1"]
    aggregate = device.get_metric("pulsemeter_aggregate")
    multiplier = device.get_metric("pulsemeter_multiplier")
    assert aggregate is not None
    assert multiplier is not None
    assert aggregate.value == 0.283
    assert aggregate.unit_of_measurement == "m³"
    assert multiplier.unit_of_measurement == "m³/pulse"

    # A later unit change is not applied until the integration reloads.
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 3}')
    await finalize_injection(hub, disconnect=False)
    assert aggregate.unit_of_measurement == "m³"
    assert multiplier.unit_of_measurement == "m³/pulse"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_pulsemeter_two_instances():
    """Two pulse meters create two devices sharing the installation volume unit."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 2}')
    await _inject_pulsemeter(hub, device_id=1, aggregate="10.0", count="10")
    await _inject_pulsemeter(hub, device_id=2, aggregate="20.0", count="20")
    await finalize_injection(hub, disconnect=False)

    for device_id, value in ((1, 10), (2, 20)):
        device = hub.devices[f"pulsemeter_{device_id}"]
        aggregate = device.get_metric("pulsemeter_aggregate")
        count = device.get_metric("pulsemeter_count")
        assert aggregate is not None
        assert count is not None
        assert aggregate.value == pytest.approx(value * 4.54609)
        assert aggregate.unit_of_measurement == "L"
        assert count.value == value
        assert aggregate.unique_id == f"pulsemeter_{device_id}_pulsemeter_aggregate"

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_pulsemeter_separate_installations():
    """Each hub reads the volume unit of its own installation."""
    hub_a: Hub = await create_mocked_hub()
    hub_b: Hub = await create_mocked_hub(installation_id="456")
    await inject_message(hub_a, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 1}')
    await _inject_pulsemeter(hub_a)
    await inject_message(hub_b, "N/456/settings/0/Settings/System/VolumeUnit", '{"value": 3}')
    await _inject_pulsemeter(hub_b)
    await finalize_injection(hub_a, disconnect=False)
    await finalize_injection(hub_b, disconnect=False)

    aggregate_a = hub_a.devices["pulsemeter_1"].get_metric("pulsemeter_aggregate")
    aggregate_b = hub_b.devices["pulsemeter_1"].get_metric("pulsemeter_aggregate")
    assert aggregate_a is not None
    assert aggregate_b is not None
    assert aggregate_a.unit_of_measurement == "L"
    assert aggregate_b.unit_of_measurement == "gal"

    await hub_disconnect(hub_a)
    await hub_disconnect(hub_b)


@pytest.mark.asyncio
async def test_pulsemeter_null_values_and_counter_reset():
    """Null readings are not created, and a counter reset is reported as a normal value."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 1}')
    await _inject_pulsemeter(hub, aggregate="null", count="null", multiplier="null")
    await finalize_injection(hub, disconnect=False)
    assert "pulsemeter_1" not in hub.devices

    await _inject_pulsemeter(hub)
    await finalize_injection(hub, disconnect=False)
    count = hub.devices["pulsemeter_1"].get_metric("pulsemeter_count")
    assert count is not None
    assert count.value == 283

    await inject_message(hub, "N/123/pulsemeter/1/Count", '{"value": 0}')
    await sleep_short()
    assert count.value == 0

    await hub_disconnect(hub)


@pytest.mark.asyncio
async def test_pulsemeter_does_not_change_digital_input_or_tank():
    """Digital inputs and tank volumes keep their existing behavior."""
    hub: Hub = await create_mocked_hub()
    await inject_message(hub, "N/123/settings/0/Settings/System/VolumeUnit", '{"value": 3}')
    await inject_message(hub, "N/123/digitalinput/3/State", '{"value": 2}')
    await inject_message(hub, "N/123/tank/4/Remaining", '{"value": 0.5}')
    await finalize_injection(hub, disconnect=False)

    assert hub.devices["digitalinput_3"].device_type == DeviceType.DIGITAL_INPUT
    assert hub.devices["digitalinput_3"].get_metric("digitalinput_state") is not None
    remaining = hub.devices["tank_4"].get_metric("tank_remaining")
    assert remaining is not None
    assert remaining.value == 500.0
    assert remaining.unit_of_measurement == "L"
    assert remaining.metric_type == MetricType.LIQUID_VOLUME
    assert remaining.metric_nature == MetricNature.MEASUREMENT
    assert not any(device.device_type == DeviceType.PULSEMETER for device in hub.devices.values())

    await hub_disconnect(hub)
