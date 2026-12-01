"""Enum values shown by the Venus OS GUI (gui-v2 src/enums.h) must be decodable."""

from victron_mqtt._victron_enums import ESSModeHub4, ESSState, ESSUserMode, State
from victron_mqtt._victron_formulas import ess_user_mode


class _Metric:
    def __init__(self, short_id: str, value: object) -> None:
        self.generic_short_id = short_id
        self.value = value


def _mode(bl: int, hub4: ESSModeHub4):
    deps = {
        "a": _Metric("system_ess_batterylife_state_full", ESSState.from_code(bl)),
        "b": _Metric("system_ess_mode", hub4),
    }
    return ess_user_mode(deps, None)[0]  # type: ignore[arg-type]


def test_state_values_from_gui() -> None:
    for code in (249, 250, 251, 260):
        assert State.from_code(code) is not None


def test_ess_state_disabled() -> None:
    assert ESSState.from_code(0) == ESSState.DISABLED


def test_ess_user_mode_with_disabled_batterylife() -> None:
    assert _mode(0, ESSModeHub4.EXTERNAL_CONTROL) == ESSUserMode.EXTERNAL_CONTROL
    assert _mode(0, ESSModeHub4.PHASE_COMPENSATION_ENABLED) is None
    assert _mode(5, ESSModeHub4.PHASE_COMPENSATION_ENABLED) == ESSUserMode.OPTIMIZED_BATTERY_LIFE


def test_ess_user_mode_external_control_without_batterylife_value() -> None:
    deps = {
        "a": _Metric("system_ess_batterylife_state_full", None),
        "b": _Metric("system_ess_mode", ESSModeHub4.EXTERNAL_CONTROL),
    }
    assert ess_user_mode(deps, None)[0] == ESSUserMode.EXTERNAL_CONTROL  # type: ignore[arg-type]
