"""Enum values shown by the Venus OS GUI (gui-v2 src/enums.h) must be decodable, and the ESS mode must work without
BatteryLife/State when Hub4Mode reports external control."""

import json
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest
import pytest_asyncio
from paho.mqtt.client import ConnectFlags, DisconnectFlags
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from victron_mqtt._victron_enums import ESSMode, ESSModeHub4, ESSState, ESSUserMode, State
from victron_mqtt.constants import OperationMode
from victron_mqtt.hub import Hub
from victron_mqtt.metric import Metric
from victron_mqtt.testing import create_mocked_hub, finalize_injection, hub_disconnect, inject_message
from victron_mqtt.writable_metric import WritableMetric

HUB4 = "N/123/settings/0/Settings/CGwacs/Hub4Mode"
BATTERYLIFE = "N/123/settings/0/Settings/CGwacs/BatteryLife/State"
SYSTEM_TYPE = "N/123/system/0/SystemType"
MULTI_MODE = "N/123/multi/42/Settings/Ess/Mode"
MULTI_MIN = "N/123/multi/42/Settings/Ess/MinimumSocLimit"
GX_SETTINGS = (
    (HUB4, 1),
    (BATTERYLIFE, 1),
    ("N/123/settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit", 10),
    ("N/123/settings/0/Settings/CGwacs/BatteryLife/SocLimit", 10),
)
GX_IDS = (
    "system_ess_mode",
    "system_ess_batterylife_state_sensor",
    "system_ess_batterylife_state",
    "system_ess_min_soc_limit",
    "system_ess_batterylife_soc_limit",
    "system_control_active_soc_limit",
)


@pytest.mark.parametrize(
    ("code", "member", "member_id"),
    [
        (249, State.LOAD_DETECT, "load_detect"),
        (250, State.BLOCKED, "blocked"),
        (251, State.TEST, "test"),
        (260, State.DYNAMIC_ESS, "dynamic_ess"),
    ],
)
def test_state_values_from_gui(code: int, member: State, member_id: str) -> None:
    assert State.from_code(code) is member
    assert member.id == member_id


def test_ess_state_disabled() -> None:
    assert ESSState.from_code(0) is ESSState.DISABLED
    assert ESSState.DISABLED.id == "disabled"


@pytest_asyncio.fixture
async def hub() -> AsyncIterator[Hub]:
    hub = await create_mocked_hub()
    try:
        yield hub
    finally:
        await hub_disconnect(hub)


async def _inject(hub: Hub, *messages: tuple[str, int | str | None]) -> None:
    for topic, value in messages:
        await inject_message(hub, topic, json.dumps({"value": value}))
    await finalize_injection(hub, disconnect=False)


def _ess_mode(hub: Hub) -> Metric:
    return next(
        m for d in hub.devices.values() for m in d.metrics if m.generic_short_id == "system_ess_batterylife_state"
    )


def _capture_writes(hub: Hub) -> list[tuple[str, object]]:
    writes: list[tuple[str, object]] = []
    hub._publish = lambda topic, value: writes.append((topic, value))  # type: ignore[method-assign]
    return writes


@pytest.mark.asyncio
@pytest.mark.parametrize("type_first", [True, False])
async def test_ac_system_ignores_gx_defaults_in_either_discovery_order(hub: Hub, type_first: bool) -> None:
    source = (SYSTEM_TYPE, "AC System")
    messages = (source, *GX_SETTINGS) if type_first else (*GX_SETTINGS, source)
    await _inject(
        hub,
        *messages,
        (MULTI_MODE, 1),
        (MULTI_MIN, 50),
        ("N/123/multi/43/Settings/Ess/Mode", 0),
        ("N/123/settings/0/Settings/CGwacs/BatteryLife/Schedule/Charge/0/Day", -7),
    )
    system = hub.devices["system_0"]
    assert all(system.get_metric(short_id) is None for short_id in GX_IDS)
    assert system.get_metric("system_ess_schedule_charge_0_enabled") is not None
    mode = hub.devices["multi_42"].get_metric("multi_ess_mode")
    assert mode
    assert mode.value is ESSMode.SELF_CONSUMPTION
    other = hub.devices["multi_43"].get_metric("multi_ess_mode")
    assert other
    assert other.value is ESSMode.SELF_CONSUMPTION_BATTERYLIFE
    minimum = hub.devices["multi_42"].get_metric("multi_ess_min_soc_limit")
    assert isinstance(minimum, WritableMetric)
    assert minimum.value == 50
    writes = _capture_writes(hub)
    minimum.set(55)
    assert writes == [("W/123/multi/42/Settings/Ess/MinimumSocLimit", '{"value": 55}')]


@pytest.mark.asyncio
async def test_late_ac_system_clears_existing_gx_metrics_and_blocks_writes(hub: Hub) -> None:
    await _inject(hub, *GX_SETTINGS, ("N/123/system/0/Control/ActiveSocLimit", 30))
    system = hub.devices["system_0"]
    metrics = {m.short_id: m for m in system.metrics if m.short_id in GX_IDS}
    assert set(metrics) == set(GX_IDS)
    assert metrics["system_ess_batterylife_state_sensor"].value is ESSState.WITH_BATTERY_LIFE
    mode = _ess_mode(hub)
    assert isinstance(mode, WritableMetric)
    assert mode.value is ESSUserMode.OPTIMIZED_BATTERY_LIFE
    updates: list[object] = []
    mode.on_update = lambda _, value: updates.append(value)

    await _inject(hub, (SYSTEM_TYPE, "AC System"))
    assert updates
    assert all(value is None for value in updates)
    await _inject(hub, (SYSTEM_TYPE, None), (SYSTEM_TYPE, "unknown"), *GX_SETTINGS, (HUB4, 3))
    hub._keepalive_metrics()
    assert all(not m.available and m.value is None for m in metrics.values())
    with patch.object(hub, "_publish") as publish:
        for short_id, value in (
            ("system_ess_mode", ESSModeHub4.EXTERNAL_CONTROL),
            ("system_ess_min_soc_limit", 40),
            ("system_ess_batterylife_state", ESSUserMode.EXTERNAL_CONTROL),
            ("system_ess_batterylife_state", ESSUserMode.KEEP_BATTERIES_CHARGED),
            ("system_ess_batterylife_state_full", ESSState.KEEP_BATTERIES_CHARGED),
        ):
            metric = system._metrics[short_id]
            assert isinstance(metric, WritableMetric)
            with pytest.raises(ValueError, match="AC System"):
                metric.set(value)
        publish.assert_not_called()

    await _inject(hub, (HUB4, 3), (BATTERYLIFE, 10), (SYSTEM_TYPE, "ESS"), (HUB4, 1))
    assert _ess_mode(hub) is mode
    assert mode.available
    assert mode.value is ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE
    assert not metrics["system_ess_min_soc_limit"].available
    writes = _capture_writes(hub)
    mode.set(ESSUserMode.KEEP_BATTERIES_CHARGED)
    assert writes == [("W/123/settings/0/Settings/CGwacs/BatteryLife/State", '{"value": 9}')]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["ESS", "Hub-1", "Hub-2", "Hub-3", "Hub-4"])
async def test_vebus_selection_allows_fresh_discovery_after_ac_system(hub: Hub, selection: str) -> None:
    await _inject(hub, (SYSTEM_TYPE, "AC System"), *GX_SETTINGS)
    await _inject(hub, (HUB4, 3), (SYSTEM_TYPE, selection))
    assert _ess_mode(hub).value is ESSUserMode.EXTERNAL_CONTROL
    assert hub.devices["system_0"].get_metric("system_ess_batterylife_state_sensor") is None
    await _inject(hub, (BATTERYLIFE, 10), (HUB4, 2))
    assert _ess_mode(hub).value is ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE


@pytest.mark.asyncio
async def test_reconnect_keeps_source_but_discards_partial_snapshot(hub: Hub) -> None:
    await _inject(hub, *GX_SETTINGS)
    mode = _ess_mode(hub)
    await _inject(hub, (SYSTEM_TYPE, "AC System"))
    await inject_message(hub, BATTERYLIFE, '{"value": 9}')
    hub._on_disconnect(hub._client, None, DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT, identifier=128))
    hub._on_connect_internal(hub._client, None, ConnectFlags(False), ReasonCode(PacketTypes.CONNACK))
    await inject_message(hub, HUB4, '{"value": 3}')
    await inject_message(hub, SYSTEM_TYPE, '{"value": null}')
    assert not mode.available
    assert mode.value is None
    await _inject(hub, (HUB4, 1), (SYSTEM_TYPE, "ESS"))
    assert mode.value is None
    await _inject(hub, (BATTERYLIFE, 10))
    assert mode.value is ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE


@pytest.mark.asyncio
async def test_read_only_source_change_clears_cached_gx_values() -> None:
    hub = await create_mocked_hub(operation_mode=OperationMode.READ_ONLY)
    try:
        await _inject(hub, *GX_SETTINGS)
        mode = _ess_mode(hub)
        assert not isinstance(mode, WritableMetric)
        await _inject(hub, (SYSTEM_TYPE, "AC System"), (MULTI_MODE, 1))
        assert not mode.available
        assert mode.value is None
        await _inject(hub, (SYSTEM_TYPE, "Hub-1"))
        assert not mode.available
        assert mode.value is None
        await _inject(hub, (HUB4, 3))
        assert mode.value is ESSUserMode.EXTERNAL_CONTROL
    finally:
        await hub_disconnect(hub)


@pytest.mark.asyncio
@pytest.mark.parametrize("system_type", [None, "ESS", "Hub-4"])
async def test_mixed_services_do_not_disable_gx_ess(hub: Hub, system_type: str | None) -> None:
    await _inject(
        hub,
        ("N/123/acsystem/0/Ac/In/L1/P", 100),
        (MULTI_MODE, 1),
        (SYSTEM_TYPE, system_type),
        ("N/123/system/0/Control/EssState", None),
        (HUB4, 3),
    )
    mode = _ess_mode(hub)
    assert isinstance(mode, WritableMetric)
    assert mode.value is ESSUserMode.EXTERNAL_CONTROL
    await _inject(hub, (HUB4, 1), (BATTERYLIFE, 9))
    assert mode.value is ESSUserMode.KEEP_BATTERIES_CHARGED
    writes = _capture_writes(hub)
    mode.set(ESSUserMode.OPTIMIZED_NO_BATTERY_LIFE)
    assert writes == [("W/123/settings/0/Settings/CGwacs/BatteryLife/State", '{"value": 10}')]


@pytest.mark.asyncio
async def test_ess_mode_external_control_with_disabled_batterylife(hub: Hub) -> None:
    await _inject(hub, (HUB4, 3), (BATTERYLIFE, 0))
    assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_unknown_for_disabled_batterylife_without_external_control(hub: Hub) -> None:
    await _inject(hub, (HUB4, 1), (BATTERYLIFE, 0))
    assert _ess_mode(hub).value is None


@pytest.mark.asyncio
async def test_ess_mode_external_control_with_null_batterylife(hub: Hub) -> None:
    await _inject(hub, (HUB4, 3), (BATTERYLIFE, None))
    assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_created_without_batterylife_topic(hub: Hub) -> None:
    await _inject(hub, (HUB4, 3))
    assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_recalculated_when_batterylife_arrives_late(hub: Hub) -> None:
    await _inject(hub, (HUB4, 1))
    metric = _ess_mode(hub)
    assert metric.value is None

    await _inject(hub, (BATTERYLIFE, 9))
    assert _ess_mode(hub) is metric
    assert metric.value == ESSUserMode.KEEP_BATTERIES_CHARGED


@pytest.mark.asyncio
async def test_set_external_control_without_batterylife_writes_only_hub4mode(hub: Hub) -> None:
    await _inject(hub, (HUB4, 1))
    metric = _ess_mode(hub)
    assert isinstance(metric, WritableMetric)
    writes = _capture_writes(hub)

    metric.set(ESSUserMode.EXTERNAL_CONTROL)

    assert [topic for topic, _ in writes] == ["W/123/settings/0/Settings/CGwacs/Hub4Mode"]


@pytest.mark.asyncio
async def test_set_other_mode_without_batterylife_writes_nothing(hub: Hub) -> None:
    await _inject(hub, (HUB4, 3))
    metric = _ess_mode(hub)
    assert isinstance(metric, WritableMetric)
    writes = _capture_writes(hub)

    with pytest.raises(ValueError, match="BatteryLife/State"):
        metric.set(ESSUserMode.KEEP_BATTERIES_CHARGED)

    assert writes == []


@pytest.mark.asyncio
async def test_set_mode_with_both_topics_keeps_phase_setting(hub: Hub) -> None:
    await _inject(hub, (HUB4, 2), (BATTERYLIFE, 1))
    metric = _ess_mode(hub)
    assert isinstance(metric, WritableMetric)
    writes = _capture_writes(hub)

    metric.set(ESSUserMode.KEEP_BATTERIES_CHARGED)

    assert [topic for topic, _ in writes] == ["W/123/settings/0/Settings/CGwacs/BatteryLife/State"]


@pytest.mark.asyncio
async def test_set_mode_leaving_external_control_writes_hub4mode_and_batterylife(hub: Hub) -> None:
    await _inject(hub, (HUB4, 3), (BATTERYLIFE, 0))
    metric = _ess_mode(hub)
    assert isinstance(metric, WritableMetric)
    writes = _capture_writes(hub)

    metric.set(ESSUserMode.OPTIMIZED_BATTERY_LIFE)

    assert writes == [
        ("W/123/settings/0/Settings/CGwacs/Hub4Mode", '{"value": 1}'),
        ("W/123/settings/0/Settings/CGwacs/BatteryLife/State", '{"value": 1}'),
    ]
