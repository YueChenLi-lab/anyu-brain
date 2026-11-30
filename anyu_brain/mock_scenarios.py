"""Explicit fault fixtures for the in-memory Mock backend."""

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType


class Fault(str, Enum):
    PATH_BLOCKED = "path_blocked"
    NOT_FOUND = "not_found"
    LOW_CONFIDENCE = "low_confidence"
    GRASP_FAILURE = "grasp_failure"
    SURFACE_OCCUPIED = "surface_occupied"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    CANCEL_UNCONFIRMED = "cancel_unconfirmed"
    CAMERA_OFFLINE = "camera_offline"
    STALE_STATE = "stale_state"
    LOW_BATTERY = "low_battery"
    ESTOP = "estop"


@dataclass(frozen=True)
class MockScenario:
    name: str
    trigger_step: str = ""
    trigger_skill: str = ""
    fault: Fault | None = None
    second_toy_surface: str = "living_room_table"


SCENARIOS = MappingProxyType({
    scenario.name: scenario
    for scenario in (
        MockScenario("success"),
        MockScenario("path_blocked", "to-living-room", "navigate_to", Fault.PATH_BLOCKED),
        MockScenario("not_found", "find", "find_object", Fault.NOT_FOUND),
        MockScenario("low_confidence", "find", "find_object", Fault.LOW_CONFIDENCE),
        MockScenario("grasp_failure", "pick", "pick_object", Fault.GRASP_FAILURE),
        MockScenario("surface_occupied", "place", "place_object", Fault.SURFACE_OCCUPIED, "study_table"),
        MockScenario("timeout", "to-study", "navigate_to", Fault.TIMEOUT),
        MockScenario("cancelled", "to-study", "navigate_to", Fault.CANCELLED),
        MockScenario("cancel_unconfirmed", "to-study", "navigate_to", Fault.CANCEL_UNCONFIRMED),
        MockScenario("camera_offline", "find", "find_object", Fault.CAMERA_OFFLINE),
        MockScenario("stale_state", "to-living-room", "navigate_to", Fault.STALE_STATE),
        MockScenario("low_battery", "to-living-room", "navigate_to", Fault.LOW_BATTERY),
        MockScenario("estop", "to-living-room", "navigate_to", Fault.ESTOP),
    )
})
