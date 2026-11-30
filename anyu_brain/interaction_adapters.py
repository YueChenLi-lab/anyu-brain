"""Local ASR, TTS and visual-summary ports with deterministic Mock adapters."""

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Protocol

from .contracts import ErrorCode
from .interaction_events import ASRResult, VisualObservation
from .mock import MockBackend
from .planning_domain import MOCK_OBJECTS
from .safety import MOCK_POLICY, require
from .schema import utc_now, utc_stamp


class ASR(Protocol):
    async def transcribe(self, sample_ref: str) -> ASRResult: ...


class TTS(Protocol):
    async def speak(self, reply: str) -> None: ...


class Vision(Protocol):
    async def refresh(self, object_name: str) -> tuple[VisualObservation, ...]: ...


class ReplayASR:
    def __init__(self, samples: Mapping[str, ASRResult]):
        self._samples = dict(samples)

    async def transcribe(self, sample_ref: str) -> ASRResult:
        require(sample_ref in self._samples, ErrorCode.NOT_FOUND, "unknown offline audio sample")
        return self._samples[sample_ref]


class MockTTS:
    """Record only reply lengths. No audio is synthesized or played."""

    def __init__(self):
        self.reply_lengths: list[int] = []

    async def speak(self, reply: str) -> None:
        self.reply_lengths.append(len(reply))


class ReplayVision:
    def __init__(self, frames: Mapping[str, tuple[tuple[VisualObservation, ...], ...]]):
        self._frames = {name: iter(batches) for name, batches in frames.items()}

    async def refresh(self, object_name: str) -> tuple[VisualObservation, ...]:
        sequence = self._frames.get(object_name)
        return next(sequence, ()) if sequence is not None else ()


class MockVision:
    """Sample semantic object locations from the in-process Mock world."""

    def __init__(self, backend: MockBackend, clock: Callable[[], datetime] = utc_now):
        self._backend = backend
        self._clock = clock

    async def refresh(self, object_name: str) -> tuple[VisualObservation, ...]:
        snapshot = self._backend.snapshot()
        if not snapshot["robot"]["camera_online"]:
            return ()
        surfaces = snapshot["object_surfaces"]
        return tuple(
            VisualObservation(item.name, 0.95, utc_stamp(self._clock()), "camera_link",
                              MOCK_POLICY.surface_zones[surfaces[item.reference]])
            for item in MOCK_OBJECTS if item.name == object_name and surfaces[item.reference] is not None
        )
