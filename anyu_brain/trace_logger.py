"""JSONL task traces with an allowlist of fields and no raw model/backend text."""

import json
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from .contracts import ContractError, ErrorCode, Evidence, Outcome, Phase, RobotState, StateConsistency
from .runtime_backend import Feedback
from .schema import validate_shape


_PARAMETERS = {
    "navigate_to": ("target_zone",), "find_object": ("object_name",),
    "pick_object": ("observation_step_id",), "place_object": ("target_surface",),
    "speak": ("text", "tone"), "get_robot_state": ("category",),
}


def _evidence_summary(items: tuple[Evidence, ...]) -> list[dict[str, str]]:
    summarized = []
    for item in items:
        try:
            validate_shape("Evidence", item)
        except ContractError:
            continue
        summarized.append({
            "source": "mock" if item["source"] == "mock" else "backend",
            "reference_sha256": sha256(item["reference"].encode("utf-8")).hexdigest(),
            "observed_at": item["observed_at"],
        })
    return summarized


class TraceLogger:
    def __init__(self, on_record: Callable[[dict[str, object]], None] | None = None):
        self._events: list[dict[str, object]] = []
        self._on_record = on_record

    def record(self, task_id: str, phase: Phase | None, elapsed_ms: int, *,
               step_id: str | None = None, skill: str | None = None, execution_id: str | None = None,
               status: Outcome | None = None, code: ErrorCode = ErrorCode.OK,
               state: RobotState | None = None, consistency: StateConsistency = StateConsistency.UNVERIFIED,
               evidence: tuple[Evidence, ...] = (), feedback: tuple[Feedback, ...] = (),
               timeout_ms: int | None = None, cancel_confirmed: bool | None = None, dispatched: bool | None = None,
               recovery: str | None = None) -> None:
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "phase": phase.value if phase is not None else "Terminal", "elapsed_ms": elapsed_ms,
            "task_id": task_id, "step_id": step_id, "execution_id": execution_id, "skill": skill,
            "status": status.value if status is not None else None, "error_code": code.value,
            "state_consistency": consistency.value, "timeout_ms": timeout_ms,
            "cancel_confirmed": cancel_confirmed, "dispatched": dispatched, "feedback": [item.value for item in feedback],
            "parameter_summary": {"fields": list(_PARAMETERS.get(skill, ()))},
            "state_summary": _state_summary(state),
            "verification_evidence": _evidence_summary(evidence), "recovery": recovery,
        }
        self._events.append(event)
        if self._on_record is not None:
            try:
                self._on_record(deepcopy(event))
            except Exception:
                # An unavailable feedback consumer must not interrupt safety or verification.
                event["feedback_delivery_failed"] = True

    def events(self) -> list[dict[str, object]]:
        return deepcopy(self._events)

    def write_jsonl(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as output:
            for event in self._events:
                output.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")


def _state_summary(state: RobotState | None) -> dict[str, object] | None:
    if state is None or type(state) is not dict:
        return None
    battery = state.get("battery")
    return {
        "battery": battery if type(battery) in (int, float) and 0 <= battery <= 100 else None,
        "zone_known": state.get("zone") is not None, "holding": state.get("holding") is not None,
        **{key: state.get(key) if type(state.get(key)) is bool else None
           for key in ("estop", "online", "camera_online")},
    }
