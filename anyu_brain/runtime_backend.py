"""Asynchronous backend interfaces used by the Runtime."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol

from .contracts import Evidence, ObjectObservation, RobotState, SkillRequest, SkillResult


class Feedback(str, Enum):
    ACCEPTED = "accepted"
    RESULT = "result"


@dataclass(frozen=True)
class Observation:
    state: RobotState | None
    available_skills: frozenset[str]
    evidence: tuple[Evidence, ...] = ()
    object_observation: ObjectObservation | None = None
    object_surfaces: Mapping[str, str | None] | None = None
    speech_finished: bool | None = None


class RuntimeBackend(Protocol):
    @property
    def now(self) -> datetime: ...

    async def observe(self, task_id: str, execution_id: str | None = None) -> Observation: ...

    async def execute(self, request: SkillRequest, execution_id: str,
                      feedback: Callable[[Feedback], None]) -> SkillResult: ...

    async def cancel(self, execution_id: str) -> bool:
        """Return True only when the execution has stopped and cannot produce later effects."""
        ...
