"""Offline companionship, semantic sight and confirmation before Mock motion."""

import asyncio
import json
import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from uuid import uuid4

from .contracts import ContractError, ErrorCode
from .interaction_adapters import ASR, TTS, Vision, MockVision, utc_now, utc_stamp
from .interaction_bridge import InteractionFeedback, InteractionSession, is_status_text
from .interaction_events import ASRResult, CancelRequest, EventKind, InteractionEvent, TaskFeedback, VisualObservation, decode_event
from .memory import FactInput, Kind, MemoryStore, Source, Visibility
from .mock import MockBackend
from .model_provider import ModelProvider
from .planner import DeterministicPlanner
from .planning_domain import MOCK_OBJECTS, Disposition, KnownObject, PlanningDecision, normalize
from .planning_memory import PlanningMemory
from .safety import MOCK_POLICY, require
from .schema import parse_timestamp, validate_shape

_CONFIRM = frozenset({"确认", "确认搬运", "可以执行"})
_CANCEL = frozenset({"取消", "取消任务", "停止", "停止任务", "停一下", "不用了"})
_ROOMS = {"charging_area": "充电区", "living_room": "客厅", "study": "书房"}
_SURFACES = {"living_room_table": "客厅桌", "study_table": "书房桌"}
_ROOM_REQUESTS = frozenset({"你在哪", "你在哪个房间", "现在在哪个房间", "查询房间", "你在哪里"})
_SMALL_TALK = {"陪我聊聊": "我在这里，可以陪你聊一会儿。", "我有点累": "可以先歇一会儿，我在这里。"}
_PROGRESS_PHASES = frozenset({"Preflight", "Execute", "Verify", "Recover", "Terminal"})
ProgressSink = Callable[[InteractionEvent], None]


@dataclass(frozen=True)
class InteractionConfig:
    asr_min_confidence: float = 0.8
    vision_min_confidence: float = 0.8
    observation_max_age_s: float = 3
    confirmation_timeout_s: float = 30
    adapter_timeout_s: float = 2
    vision_frames: frozenset[str] = frozenset({"base_link", "camera_link"})
    transfer_objects: frozenset[str] = frozenset({"toy-1", "toy-2"})

    def __post_init__(self):
        for confidence in (self.asr_min_confidence, self.vision_min_confidence):
            require(type(confidence) in (int, float) and 0 <= confidence <= 1,
                    ErrorCode.INVALID_ARGUMENT, "invalid interaction confidence threshold")
        for seconds in (self.observation_max_age_s, self.confirmation_timeout_s, self.adapter_timeout_s):
            require(type(seconds) in (int, float) and 0 < seconds <= 3600 and math.isfinite(seconds),
                    ErrorCode.INVALID_ARGUMENT, "invalid interaction time limit")
        for name in ("vision_frames", "transfer_objects"):
            values = getattr(self, name)
            require(type(values) in (list, tuple, set, frozenset), ErrorCode.INVALID_ARGUMENT, "invalid allowlist")
            for value in values:
                validate_shape("Identifier", value)
            object.__setattr__(self, name, frozenset(values))

    @classmethod
    def from_file(cls, path: Path) -> "InteractionConfig":
        try:
            return cls(**json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError) as error:
            if isinstance(error, ContractError):
                raise
            raise ContractError(ErrorCode.INVALID_ARGUMENT, "invalid interaction configuration") from None


@dataclass(frozen=True)
class _Pending:
    item: KnownObject
    surface: str
    issued: datetime
    expires: datetime


@dataclass(frozen=True)
class _Active:
    task_id: str
    signal: asyncio.Event
    progress: ProgressSink | None


class CompanionSession:
    """One conversation, one Runtime and at most one unconfirmed transfer."""

    def __init__(self, backend: MockBackend, *, session_id: str = "companion",
                 config: InteractionConfig = InteractionConfig(), asr: ASR | None = None,
                 tts: TTS | None = None, vision: Vision | None = None, provider: ModelProvider | None = None,
                 clock: Callable[[], datetime] = utc_now, memory: MemoryStore | None = None):
        validate_shape("Identifier", session_id)
        self.session_id = session_id
        self.config = config
        self._clock = clock
        self._asr, self._tts = asr, tts
        self._vision = vision if vision is not None else MockVision(backend, clock)
        self._memory = memory
        self._planning_memory = PlanningMemory(memory) if memory is not None else None
        self._bridge = InteractionSession(backend, status_only=False, provider=provider, on_trace=self._on_trace,
                                          memory=memory)
        self._event_ids, self._turn_ids, self._task_ids = count(1), count(1), count(1)
        self._seen: set[str] = set()
        self._operation = asyncio.Lock()
        self._cancel_revision = 0
        self._pending: _Pending | None = None
        self._active: _Active | None = None
        self._observations: dict[str, tuple[VisualObservation, ...]] = {}
        self._audit: list[dict[str, object]] = []

    def audit_records(self) -> list[dict[str, object]]:
        return [record.copy() for record in self._audit]

    def runtime_trace(self) -> list[dict]:
        return self._bridge.runtime_trace()

    def new_event(self, kind: EventKind, payload, *, timestamp: datetime | None = None) -> InteractionEvent:
        timestamp = self._clock() if timestamp is None else timestamp
        return InteractionEvent(f"local-{next(self._event_ids)}", self.session_id, utc_stamp(timestamp), kind, payload)

    async def get_robot_state(self) -> InteractionFeedback:
        return await self.handle_message("查询状态")

    async def handle_message(self, message: object, *, progress: ProgressSink | None = None) -> InteractionFeedback:
        try:
            event = decode_event(message) if type(message) is str and message.lstrip().startswith("{") else (
                self.new_event(EventKind.TEXT, message)
            )
        except ContractError as error:
            return self._log("invalid", self._answer("rejected", "rejected", error.error_code, "事件格式无效。"))
        return await self.handle_event(event, progress=progress)

    async def handle_audio(self, sample_ref: str, *, progress: ProgressSink | None = None) -> InteractionFeedback:
        try:
            validate_shape("Identifier", sample_ref)
            require(self._asr is not None, ErrorCode.CAPABILITY_UNAVAILABLE, "local ASR is unavailable")
            received = self._clock()
            result = await asyncio.wait_for(self._asr.transcribe(sample_ref), self.config.adapter_timeout_s)
            event = self.new_event(EventKind.ASR, result, timestamp=received)
        except Exception:
            return self._log("asr", self._answer("clarify", "rejected", ErrorCode.CAPABILITY_UNAVAILABLE,
                                                "暂时无法获取语音结果，请使用文字。"))
        return await self.handle_event(event, progress=progress)

    async def handle_event(self, event: InteractionEvent, *, progress: ProgressSink | None = None) -> InteractionFeedback:
        admitted = False
        try:
            require(event.session_id == self.session_id, ErrorCode.FORBIDDEN, "event belongs to another session")
            require(event.event_id not in self._seen, ErrorCode.INVALID_ARGUMENT, "duplicate interaction event")
            self._seen.add(event.event_id)
            admitted = True
            if event.kind == EventKind.VISION:
                reply = self._accept_vision(event.payload)
            elif event.kind == EventKind.CANCEL:
                reply = self._cancel(event.payload)
            elif event.kind == EventKind.TASK_FEEDBACK:
                raise ContractError(ErrorCode.FORBIDDEN, "task feedback is outbound only")
            else:
                text = self._text(event)
                if text is None:
                    reply = self._answer("asr", "ignored", ErrorCode.OK, "")
                elif normalize(text) in _CANCEL:
                    reply = self._cancel(CancelRequest())
                elif self._operation.locked():
                    reply = self._answer("rejected", "rejected", ErrorCode.CAPABILITY_UNAVAILABLE, "当前会话正在处理任务。")
                else:
                    async with self._operation:
                        reply = await self._turn(text, parse_timestamp(event.timestamp), progress)
        except ContractError as error:
            message = "语音结果不够明确，请重说或使用文字。" if (
                event.kind == EventKind.ASR and error.error_code == ErrorCode.LOW_CONFIDENCE
            ) else self._clarification(error.error_code)
            reply = self._answer("clarify", "rejected", error.error_code, message)
        speech = None
        if admitted and event.kind == EventKind.ASR and reply["reply"] and self._tts is not None:
            try:
                await asyncio.wait_for(self._tts.speak(reply["reply"]), self.config.adapter_timeout_s)
                speech = "completed"
            except Exception:
                speech = "unavailable"
        return self._log(event.kind.value, reply, speech)

    def _text(self, event: InteractionEvent) -> str | None:
        if event.kind == EventKind.TEXT:
            require(bool(event.payload.strip()), ErrorCode.INVALID_ARGUMENT, "a nonempty utterance is required")
            return event.payload
        result: ASRResult = event.payload
        if not result.is_final:
            return None
        require(result.confidence >= self.config.asr_min_confidence and bool(result.text.strip()),
                ErrorCode.LOW_CONFIDENCE, "ASR result is uncertain")
        return result.text

    async def _turn(self, text: str, event_time: datetime, progress: ProgressSink | None) -> InteractionFeedback:
        normalized = normalize(text)
        if normalized in _CONFIRM:
            return await self._confirm(event_time, progress)
        self._pending = None
        if is_status_text(text) or normalized in _ROOM_REQUESTS or normalized == "介绍当前状态":
            reply = await self._bridge.get_robot_state()
            if reply["state"] is not None:
                zone = _ROOMS.get(reply["state"]["zone"], "未知区域")
                if normalized in _ROOM_REQUESTS:
                    reply.update(kind="room", reply=f"我目前在{zone}。")
                else:
                    battery = reply["state"]["battery"]
                    charge = f"{battery}%" if battery is not None else "未知"
                    reply["reply"] = f"我目前在{zone}，模拟电量为{charge}。"
            return reply
        if normalized in _SMALL_TALK:
            return self._answer("chat", "completed", ErrorCode.OK, _SMALL_TALK[normalized])
        if self._planning_memory is not None:
            answer = self._planning_memory.resolve_query(text)
            if answer is not None:
                status = "completed" if answer.disposition == Disposition.ANSWER else "rejected"
                return self._answer(answer.disposition.value, status, answer.error_code, answer.reply)
        query = re.fullmatch(r"(?:请问)?(.+?)(?:在哪里|在哪儿|在哪|的位置)", normalized)
        if query:
            require(query[1] in MOCK_POLICY.object_names, ErrorCode.OBJECT_NOT_ALLOWED, "object name is ambiguous")
            try:
                observation = await self._location(query[1])
            except ContractError as error:
                hint = self._planning_memory.search_hint(query[1]) if self._planning_memory is not None else None
                if hint is None:
                    raise
                return self._answer("clarify", "rejected", error.error_code, f"当前观测未确认。{hint}")
            return self._answer("object", "completed", ErrorCode.OK,
                                f"最近在{_ROOMS[observation.zone]}观测到{observation.object_name}。")
        resolution = DeterministicPlanner.resolve_local(
            text, self._bridge.known_objects(), MOCK_POLICY, frozenset(), self._planning_memory,
        )
        if isinstance(resolution, PlanningDecision):
            status = "completed" if resolution.disposition == Disposition.CHAT else "rejected"
            return self._answer(resolution.disposition.value, status, resolution.error_code, resolution.reply or "")
        item = resolution.object
        require(item is not None and item.reference in self.config.transfer_objects,
                ErrorCode.FORBIDDEN, "only confirmed demo transfers are allowed")
        revision = self._cancel_revision
        try:
            await self._location(item.name, expected_zone=item.zone)
        except ContractError:
            if revision == self._cancel_revision:
                raise
        if revision != self._cancel_revision:
            return self._answer("cancel", "cancelled", ErrorCode.CANCELLED, "已取消本次搬运准备。")
        issued = self._clock()
        self._pending = _Pending(item, resolution.target, issued, issued + timedelta(seconds=self.config.confirmation_timeout_s))
        return self._answer("confirmation", "awaiting_confirmation", ErrorCode.OK,
                            f"请确认将{_ROOMS[item.zone]}的{item.name}移到{_SURFACES[resolution.target]}。"
                            "回复“确认”执行，或回复“取消”。")

    async def _confirm(self, event_time: datetime, progress: ProgressSink | None) -> InteractionFeedback:
        pending, now = self._pending, self._clock()
        require(pending is not None and pending.issued <= event_time <= now < pending.expires,
                ErrorCode.PRECONDITION_FAILED, "no active transfer confirmation")
        self._pending = None
        task_id = f"companion-task-{uuid4().hex if self._memory is not None else next(self._task_ids)}"
        active = _Active(task_id, asyncio.Event(), progress)
        self._active = active
        try:
            try:
                await self._location(pending.item.name, expected_zone=pending.item.zone)
            except ContractError:
                if not active.signal.is_set():
                    raise
            if active.signal.is_set():
                return self._answer("cancel", "cancelled", ErrorCode.CANCELLED, "已取消搬运。", task_id)
            require(self._clock() < pending.expires and pending.item in self._bridge.known_objects(),
                    ErrorCode.STATE_CONFLICT, "transfer source or confirmation changed")
            instruction = f"把{pending.item.reference}从{pending.item.zone}搬到{pending.surface}"
            return await self._bridge.handle_text(instruction, task_id=task_id, cancel=active.signal, objects=(pending.item,))
        finally:
            self._active = None
            self._observations.pop(pending.item.name, None)

    def _cancel(self, request: CancelRequest) -> InteractionFeedback:
        active = self._active
        if request.task_id is not None and (active is None or active.task_id != request.task_id):
            return self._answer("cancel", "rejected", ErrorCode.INVALID_ARGUMENT, "取消请求与当前任务不匹配。")
        self._cancel_revision += 1
        pending, self._pending = self._pending, None
        if active is not None:
            active.signal.set()
            return self._answer("cancel", "accepted", ErrorCode.OK, "已提交取消请求，等待任务终态。", active.task_id)
        if pending is not None or self._operation.locked():
            return self._answer("cancel", "cancelled", ErrorCode.CANCELLED, "已取消待处理请求。")
        return self._answer("cancel", "rejected", ErrorCode.PRECONDITION_FAILED, "当前没有待取消的任务。")

    def _accept_vision(self, samples: tuple[VisualObservation, ...]) -> InteractionFeedback:
        self._check_batch(samples)
        for name in sorted({sample.object_name for sample in samples}):
            combined = (*self._observations.get(name, ()), *(sample for sample in samples if sample.object_name == name))
            self._observations[name] = tuple(sorted(combined, key=lambda item: parse_timestamp(item.observed_at))[-32:])
        now = self._clock()
        require(all(0 <= (now - parse_timestamp(sample.observed_at)).total_seconds()
                    <= self.config.observation_max_age_s for sample in samples),
                ErrorCode.STALE_STATE, "stale or future visual data")
        for name in sorted({sample.object_name for sample in samples}):
            self._evaluate(name)
        return self._answer("vision", "accepted", ErrorCode.OK, "")

    @staticmethod
    def _check_batch(samples: tuple[VisualObservation, ...]) -> None:
        require(type(samples) is tuple and len(samples) <= 32 and all(type(item) is VisualObservation for item in samples),
                ErrorCode.INVALID_ARGUMENT, "invalid visual summaries")
        for sample in samples:
            require(sample.object_name in MOCK_POLICY.object_names and sample.zone in _ROOMS,
                    ErrorCode.INVALID_ARGUMENT, "visual summary is outside the Mock vocabulary")

    def _evaluate(self, name: str, expected_zone: str | None = None) -> VisualObservation:
        records = self._observations.get(name, ())
        require(bool(records), ErrorCode.STATE_UNAVAILABLE, "no observation")
        now = self._clock()
        ages = [(item, (now - parse_timestamp(item.observed_at)).total_seconds()) for item in records]
        valid = [item for item, age in ages if 0 <= age <= self.config.observation_max_age_s]
        require(bool(valid) and not any(age < 0 for _, age in ages), ErrorCode.STALE_STATE, "stale or future visual data")
        require(all(item.frame_id in self.config.vision_frames for item in valid),
                ErrorCode.FRAME_NOT_ALLOWED, "unknown visual frame")
        require(len({item.zone for item in valid}) == 1, ErrorCode.STATE_CONFLICT, "visual observations conflict")
        require(all(item.confidence >= self.config.vision_min_confidence for item in valid),
                ErrorCode.LOW_CONFIDENCE, "visual confidence is too low")
        latest = max(valid, key=lambda item: parse_timestamp(item.observed_at))
        require(expected_zone is None or expected_zone == latest.zone, ErrorCode.STATE_CONFLICT, "object zone changed")
        return latest

    async def _location(self, name: str, expected_zone: str | None = None) -> VisualObservation:
        try:
            return self._evaluate(name, expected_zone)
        except ContractError as unqualified:
            previous = self._observations.get(name, ())
            try:
                refreshed = await asyncio.wait_for(self._vision.refresh(name), self.config.adapter_timeout_s)
                self._check_batch(refreshed)
                require(all(item.object_name == name for item in refreshed), ErrorCode.INVALID_ARGUMENT,
                        "visual refresh returned another object")
            except Exception:
                raise unqualified from None
            if not refreshed:
                raise unqualified
            during_refresh = tuple(item for item in self._observations.get(name, ()) if item not in previous)
            self._observations[name] = (*refreshed, *during_refresh)
            observation = self._evaluate(name, expected_zone)
            if observation in refreshed:
                self._remember_observation(observation)
            return observation

    def _remember_observation(self, observation: VisualObservation) -> None:
        if self._memory is None:
            return
        matching = [item.reference for item in MOCK_OBJECTS if item.name == observation.object_name]
        if len(matching) == 1:
            try:
                self._memory.put(FactInput(Kind.LOCATION, matching[0], Source.SENSOR, observation.observed_at,
                                           observation.confidence, zone=observation.zone, visibility=Visibility.PLANNER))
            except (ContractError, sqlite3.Error):
                self._audit.append({"kind": "memory", "status": "unavailable"})

    def _on_trace(self, trace: dict[str, object]) -> None:
        active = self._active
        if active is None or trace["task_id"] != active.task_id or trace["phase"] not in _PROGRESS_PHASES:
            return
        feedback = TaskFeedback(active.task_id, trace["phase"], trace["step_id"], trace["status"], trace["error_code"])
        event = self.new_event(EventKind.TASK_FEEDBACK, feedback)
        self._audit.append({"kind": event.kind.value, "phase": feedback.phase,
                            "status": feedback.status, "error_code": feedback.error_code})
        if active.progress is not None:
            active.progress(event)

    def _answer(self, kind: str, status: str, code: ErrorCode, reply: str, task_id: str | None = None) -> InteractionFeedback:
        return {"mode": "mock", "task_id": task_id or f"turn-{next(self._turn_ids)}", "kind": kind, "status": status,
                "error_code": code.value, "reply": reply, "state": None, "runtime": None, "model_calls": 0}

    def _log(self, kind: str, reply: InteractionFeedback, speech: str | None = None) -> InteractionFeedback:
        self._audit.append({"kind": kind, "result": reply["kind"], "status": reply["status"],
                            "error_code": reply["error_code"], "speech": speech})
        return reply

    @staticmethod
    def _clarification(code: ErrorCode) -> str:
        if code in {ErrorCode.STALE_STATE, ErrorCode.STATE_CONFLICT, ErrorCode.LOW_CONFIDENCE,
                    ErrorCode.FRAME_NOT_ALLOWED, ErrorCode.STATE_UNAVAILABLE}:
            return "当前观测不足或有冲突，请重新说明或确认现场状态。"
        if code == ErrorCode.PRECONDITION_FAILED:
            return "没有有效的搬运确认，请重新提出搬运请求。"
        if code == ErrorCode.OBJECT_NOT_ALLOWED:
            return "请说出明确的已知物品名称。"
        if code == ErrorCode.FORBIDDEN:
            return "此交互不在当前陪伴会话的允许范围。"
        return "请提供有效的文字或语义事件。"
