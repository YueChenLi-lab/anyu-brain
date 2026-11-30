"""Typed, media-free messages at the companionship boundary."""

import json
from dataclasses import dataclass
from enum import Enum
from typing import TypeAlias

from .contracts import ContractError, ErrorCode
from .safety import require
from .schema import validate_shape


class EventKind(str, Enum):
    TEXT = "text"
    ASR = "asr"
    VISION = "vision"
    TASK_FEEDBACK = "task_feedback"
    CANCEL = "cancel"


def _confidence(value: object) -> None:
    require(type(value) in (int, float) and 0 <= value <= 1, ErrorCode.INVALID_ARGUMENT, "invalid confidence")


@dataclass(frozen=True)
class ASRResult:
    text: str
    confidence: float
    is_final: bool = True

    def __post_init__(self):
        require(type(self.text) is str and len(self.text) <= 512 and type(self.is_final) is bool,
                ErrorCode.INVALID_ARGUMENT, "invalid ASR summary")
        _confidence(self.confidence)


@dataclass(frozen=True)
class VisualObservation:
    object_name: str
    confidence: float
    observed_at: str
    frame_id: str
    zone: str

    def __post_init__(self):
        validate_shape("Name", self.object_name)
        require(len(self.object_name) <= 64, ErrorCode.INVALID_ARGUMENT, "invalid visual object name")
        _confidence(self.confidence)
        validate_shape("Timestamp", self.observed_at)
        validate_shape("Identifier", self.frame_id)
        validate_shape("Identifier", self.zone)


@dataclass(frozen=True)
class CancelRequest:
    task_id: str | None = None

    def __post_init__(self):
        if self.task_id is not None:
            validate_shape("Identifier", self.task_id)


@dataclass(frozen=True)
class TaskFeedback:
    task_id: str
    phase: str
    step_id: str | None
    status: str | None
    error_code: str


Payload: TypeAlias = str | ASRResult | tuple[VisualObservation, ...] | CancelRequest | TaskFeedback


@dataclass(frozen=True)
class InteractionEvent:
    event_id: str
    session_id: str
    timestamp: str
    kind: EventKind
    payload: Payload

    def __post_init__(self):
        validate_shape("Identifier", self.event_id)
        validate_shape("Identifier", self.session_id)
        validate_shape("Timestamp", self.timestamp)
        require(isinstance(self.kind, EventKind), ErrorCode.INVALID_ARGUMENT, "unknown interaction event kind")
        types = {
            EventKind.TEXT: str, EventKind.ASR: ASRResult, EventKind.VISION: tuple,
            EventKind.CANCEL: CancelRequest, EventKind.TASK_FEEDBACK: TaskFeedback,
        }
        require(type(self.payload) is types[self.kind], ErrorCode.INVALID_ARGUMENT, "invalid interaction payload")
        if self.kind == EventKind.TEXT:
            require(0 < len(self.payload) <= 512, ErrorCode.INVALID_ARGUMENT, "invalid interaction text")
        if self.kind == EventKind.VISION:
            require(len(self.payload) <= 32 and all(type(item) is VisualObservation for item in self.payload),
                    ErrorCode.INVALID_ARGUMENT, "invalid visual batch")


def _unique_record(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(pairs) != len(record):
        raise ValueError("duplicate JSON key")
    return record


def decode_event(value: str) -> InteractionEvent:
    """Accept only an allowlisted semantic event. Task feedback is outbound only."""
    require(type(value) is str and len(value) <= 16000, ErrorCode.INVALID_ARGUMENT, "invalid event size")
    try:
        raw = json.loads(value, object_pairs_hook=_unique_record)
        require(type(raw) is dict and raw.keys() == {"event_id", "session_id", "timestamp", "kind", "payload"},
                ErrorCode.INVALID_ARGUMENT, "invalid event fields")
        kind = EventKind(raw["kind"])
        data = raw["payload"]
        if kind == EventKind.ASR:
            require(type(data) is dict and data.keys() == {"text", "confidence", "is_final"},
                    ErrorCode.INVALID_ARGUMENT, "invalid ASR fields")
            data = ASRResult(**data)
        elif kind == EventKind.VISION:
            require(type(data) is list and len(data) <= 32, ErrorCode.INVALID_ARGUMENT, "invalid visual batch")
            data = tuple(VisualObservation(**item) for item in data)
        elif kind == EventKind.CANCEL:
            require(type(data) is dict and data.keys() == {"task_id"}, ErrorCode.INVALID_ARGUMENT, "invalid cancel fields")
            data = CancelRequest(**data)
        elif kind != EventKind.TEXT:
            raise ContractError(ErrorCode.FORBIDDEN, "task feedback is outbound only")
        return InteractionEvent(raw["event_id"], raw["session_id"], raw["timestamp"], kind, data)
    except ContractError:
        raise
    except (TypeError, ValueError, RecursionError):
        raise ContractError(ErrorCode.INVALID_ARGUMENT, "invalid interaction event JSON") from None
