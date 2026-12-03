"""Enum values shown by the Venus OS GUI (gui-v2 src/enums.h) must be decodable, and the ESS mode must work without
BatteryLife/State when Hub4Mode reports external control."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from victron_mqtt._victron_enums import ESSState, ESSUserMode, State
from victron_mqtt.hub import Hub
from victron_mqtt.metric import Metric
from victron_mqtt.testing import create_mocked_hub, finalize_injection, hub_disconnect, inject_message
from victron_mqtt.writable_metric import WritableMetric

HUB4 = "N/123/settings/0/Settings/CGwacs/Hub4Mode"
BATTERYLIFE = "N/123/settings/0/Settings/CGwacs/BatteryLife/State"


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


@asynccontextmanager
async def _mocked_hub() -> AsyncIterator[Hub]:
    hub = await create_mocked_hub()
    try:
        yield hub
    finally:
        await hub_disconnect(hub)


async def _inject(hub: Hub, *messages: tuple[str, int | None]) -> None:
    for topic, value in messages:
        await inject_message(hub, topic, '{"value": null}' if value is None else f'{{"value": {value}}}')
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
async def test_ess_mode_external_control_with_disabled_batterylife() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 3), (BATTERYLIFE, 0))
        assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_unknown_for_disabled_batterylife_without_external_control() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 1), (BATTERYLIFE, 0))
        assert _ess_mode(hub).value is None


@pytest.mark.asyncio
async def test_ess_mode_external_control_with_null_batterylife() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 3), (BATTERYLIFE, None))
        assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_created_without_batterylife_topic() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 3))
        assert _ess_mode(hub).value == ESSUserMode.EXTERNAL_CONTROL


@pytest.mark.asyncio
async def test_ess_mode_recalculated_when_batterylife_arrives_late() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 1))
        metric = _ess_mode(hub)
        assert metric.value is None

        await _inject(hub, (BATTERYLIFE, 9))
        assert _ess_mode(hub) is metric
        assert metric.value == ESSUserMode.KEEP_BATTERIES_CHARGED


@pytest.mark.asyncio
async def test_set_external_control_without_batterylife_writes_only_hub4mode() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 1))
        metric = _ess_mode(hub)
        assert isinstance(metric, WritableMetric)
        writes = _capture_writes(hub)

        metric.set(ESSUserMode.EXTERNAL_CONTROL)

        assert [topic for topic, _ in writes] == ["W/123/settings/0/Settings/CGwacs/Hub4Mode"]


@pytest.mark.asyncio
async def test_set_other_mode_without_batterylife_writes_nothing() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 3))
        metric = _ess_mode(hub)
        assert isinstance(metric, WritableMetric)
        writes = _capture_writes(hub)

        with pytest.raises(ValueError, match="BatteryLife/State"):
            metric.set(ESSUserMode.KEEP_BATTERIES_CHARGED)

        assert writes == []


@pytest.mark.asyncio
async def test_set_mode_with_both_topics_keeps_phase_setting() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 2), (BATTERYLIFE, 1))
        metric = _ess_mode(hub)
        assert isinstance(metric, WritableMetric)
        writes = _capture_writes(hub)

        metric.set(ESSUserMode.KEEP_BATTERIES_CHARGED)

        assert [topic for topic, _ in writes] == ["W/123/settings/0/Settings/CGwacs/BatteryLife/State"]


@pytest.mark.asyncio
async def test_set_mode_leaving_external_control_writes_hub4mode_and_batterylife() -> None:
    async with _mocked_hub() as hub:
        await _inject(hub, (HUB4, 3), (BATTERYLIFE, 0))
        metric = _ess_mode(hub)
        assert isinstance(metric, WritableMetric)
        writes = _capture_writes(hub)

        metric.set(ESSUserMode.OPTIMIZED_BATTERY_LIFE)

        assert writes == [
            ("W/123/settings/0/Settings/CGwacs/Hub4Mode", '{"value": 1}'),
            ("W/123/settings/0/Settings/CGwacs/BatteryLife/State", '{"value": 1}'),
        ]
