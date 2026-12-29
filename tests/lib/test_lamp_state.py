"""Tests for the shared state model (ported from lamp-state.test.ts)."""

from custom_components.dyson_lightcycle.lib.state import (
    DEFAULT_LAMP_STATE,
    LampState,
    describe_lamp_state,
    with_patch,
)


def _base() -> LampState:
    return LampState()


class TestWithPatch:
    def test_returns_new_state_with_patch_applied_and_leaves_original(self):
        original = _base()
        next_state = with_patch(original, {"on": True, "brightness": 50, "kelvin": 4000})

        assert next_state is not original
        assert next_state == LampState(on=True, brightness=50, kelvin=4000)
        assert original == DEFAULT_LAMP_STATE

    def test_supports_falsy_overrides_and_mode_changes(self):
        original = LampState(
            on=True,
            daylight=True,
            auto_brightness=True,
            movement=True,
            preset="study",
        )
        next_state = with_patch(
            original,
            {
                "on": False,
                "brightness": 0,
                "daylight": False,
                "auto_brightness": False,
                "movement": False,
                "preset": "none",
            },
        )

        assert next_state == LampState(brightness=0)
        assert original.on is True
        assert original.preset == "study"

    def test_returns_equal_copy_for_empty_patch(self):
        original = _base()
        next_state = with_patch(original, {})

        assert next_state is not original
        assert next_state == original

    def test_does_not_mutate_defaults(self):
        next_state = with_patch(DEFAULT_LAMP_STATE, {"on": True})

        assert next_state.on is True
        assert DEFAULT_LAMP_STATE.on is False
        assert LampState() == DEFAULT_LAMP_STATE


class TestDescribeLampState:
    def test_describes_off_and_on_states(self):
        assert describe_lamp_state(DEFAULT_LAMP_STATE) == "off, 100%, 2700K"
        assert (
            describe_lamp_state(LampState(on=True, brightness=50, kelvin=4000)) == "on, 50%, 4000K"
        )

    def test_appends_active_modes_in_daylight_auto_movement_preset_order(self):
        assert (
            describe_lamp_state(
                LampState(
                    daylight=True,
                    auto_brightness=True,
                    movement=True,
                    preset="study",
                )
            )
            == "off, 100%, 2700K, daylight, auto, movement, study"
        )
        assert (
            describe_lamp_state(LampState(on=True, brightness=25, kelvin=6500, preset="relax"))
            == "on, 25%, 6500K, relax"
        )

    def test_omits_inactive_modes_and_none_preset(self):
        assert describe_lamp_state(LampState(preset="none")) == "off, 100%, 2700K"
        for preset in ("study", "relax", "precision"):
            assert describe_lamp_state(LampState(preset=preset)) == f"off, 100%, 2700K, {preset}"
