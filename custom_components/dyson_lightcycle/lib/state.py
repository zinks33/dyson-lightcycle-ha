"""Shared lamp state model used by the BLE session, the mock lamp and tests."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

type LampPreset = Literal["none", "study", "relax", "precision"]


@dataclass(frozen=True)
class LampState:
    """Mirror of the lamp's observable state."""

    on: bool = False
    brightness: int = 100
    kelvin: int = 2700
    daylight: bool = False
    auto_brightness: bool = False
    movement: bool = False
    preset: LampPreset = "none"


DEFAULT_LAMP_STATE = LampState()


def with_patch(state: LampState, patch: Mapping[str, Any]) -> LampState:
    """Return a new state with ``patch`` applied, leaving ``state`` untouched."""
    return replace(state, **patch)


def describe_lamp_state(state: LampState) -> str:
    """Compact one-line description of the state for logs."""
    modes = [
        "daylight" if state.daylight else "",
        "auto" if state.auto_brightness else "",
        "movement" if state.movement else "",
        state.preset if state.preset != "none" else "",
    ]
    parts = [
        "on" if state.on else "off",
        f"{state.brightness}%",
        f"{state.kelvin}K",
        *(mode for mode in modes if mode),
    ]
    return ", ".join(parts)
