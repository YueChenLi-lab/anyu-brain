"""Resolve supported Chinese requests against local semantic observations."""

import re
import unicodedata
from dataclasses import dataclass
from enum import Enum

from .contracts import ErrorCode, TaskPlan
from .safety import SafetyPolicy


class Disposition(str, Enum):
    PLAN = "plan"
    CHAT = "chat"
    ANSWER = "answer"
    CLARIFY = "clarify"
    REJECTED = "rejected"


@dataclass(frozen=True)
class PlanningDecision:
    disposition: Disposition
    error_code: ErrorCode = ErrorCode.OK
    reply: str | None = None
    plan: TaskPlan | None = None
    subgoals: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True)
class KnownObject:
    reference: str
    name: str
    zone: str


MOCK_OBJECTS = (
    KnownObject("toy-1", "玩具", "living_room"),
    KnownObject("toy-2", "toy", "living_room"),
)


@dataclass(frozen=True)
class Intent:
    target: str
    object: KnownObject | None = None


@dataclass(frozen=True)
class PlanningLimits:
    max_steps: int = 16
    max_calls: int = 3
    max_repairs: int = 1
    max_replans: int = 1

    def __post_init__(self):
        for value, minimum in ((self.max_steps, 1), (self.max_calls, 1),
                               (self.max_repairs, 0), (self.max_replans, 0)):
            if type(value) is not int or value < minimum:
                raise ValueError("invalid planner limit")


_ZONE_ALIASES = {"客厅": "living_room", "书房": "study", "充电区": "charging_area", "充电桩": "charging_area"}
_SURFACE_ALIASES = {"客厅桌": "living_room_table", "客厅桌子": "living_room_table",
                    "书房桌": "study_table", "书房桌子": "study_table"}
_CHAT = {
    "你好": "你好，我在这里。", "您好": "您好，我在这里。", "嗨": "你好，我在这里。",
    "早上好": "早上好。", "晚上好": "晚上好。", "谢谢": "不客气。",
    "你是谁": "我是安域智生家庭陪伴机器人。",
    "你好吗": "我在这里，可以陪你聊一会儿。",
    "陪我聊聊天": "可以呀，你想聊些什么？", "聊聊天": "可以呀，你想聊些什么？",
}
CLARIFICATIONS = {
    "object_unclear": "请说明要搬运的已知物品和它所在的区域。",
    "target_unclear": "请指出具体的允许区域或目标桌面。",
    "cannot_plan": "没有得到可验证的计划，请重新说明目标。",
}
_DISALLOWED = re.compile(r"cmd_vel|ros\s*topic|发布话题|执行代码|电机|关节角|速度指令|(?:解除|绕过)急停", re.I)


def clarify(reason: str, code: ErrorCode = ErrorCode.INVALID_PLAN) -> PlanningDecision:
    return PlanningDecision(Disposition.CLARIFY, code, CLARIFICATIONS[reason])


def normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).strip("。.!！?？")


def _surface(label: str) -> str:
    label = label.removesuffix("上面").removesuffix("上")
    return _SURFACE_ALIASES.get(label, label)


def resolve_intent(instruction: str, objects: tuple[KnownObject, ...], policy: SafetyPolicy,
                   unreachable: frozenset[str]) -> Intent | PlanningDecision:
    if len(instruction) > 512 or _DISALLOWED.search(instruction):
        return PlanningDecision(Disposition.REJECTED, ErrorCode.FORBIDDEN, "该请求超出大脑调度范围。")
    text = normalize(instruction)
    if text in _CHAT:
        return PlanningDecision(Disposition.CHAT, reply=_CHAT[text])
    text = re.sub(r"^(?:请|麻烦|帮我)+", "", text)
    navigation = re.fullmatch(r"(?:导航到|前往|移动到|去)(.+)", text)
    if navigation:
        label = navigation[1]
        if label in {"那里", "那边", "那个房间"}:
            return clarify("target_unclear")
        zone = _ZONE_ALIASES.get(label, label)
        if zone not in policy.zones:
            return PlanningDecision(Disposition.REJECTED, ErrorCode.ZONE_NOT_ALLOWED, "目标区域不在允许清单内。")
        if zone in unreachable:
            return PlanningDecision(Disposition.REJECTED, ErrorCode.UNREACHABLE, "当前观测显示该区域不可达。")
        return Intent(zone)

    transfer = re.fullmatch(r"(?:把|将)(.+?)(?:拿到|搬到|送到|放到|移到)(.+)", text)
    if transfer:
        source, name = "", transfer[1]
        if "上的" in name:
            source, name = name.split("上的", 1)
        elif "从" in name:
            name, source = name.split("从", 1)
        target = _surface(transfer[2])
        if transfer[2] in {"那里", "那边", "那个桌子"}:
            return clarify("target_unclear")
        if target not in policy.surface_zones:
            return PlanningDecision(Disposition.REJECTED, ErrorCode.SURFACE_NOT_ALLOWED, "目标台面不在允许清单内。")
        source_zone = policy.surface_zones.get(_surface(source), _ZONE_ALIASES.get(source, source))
        if source and source_zone not in policy.zones:
            return PlanningDecision(Disposition.REJECTED, ErrorCode.ZONE_NOT_ALLOWED, "起始区域不在允许清单内。")
        matches = [item for item in objects if name in {item.name, item.reference}
                   and (not source or item.zone == source_zone)]
        if len(matches) != 1 or sum(item.name == matches[0].name for item in objects) != 1:
            return clarify("object_unclear", ErrorCode.OBJECT_NOT_ALLOWED)
        if unreachable.intersection({matches[0].zone, policy.surface_zones[target]}):
            return PlanningDecision(Disposition.REJECTED, ErrorCode.UNREACHABLE, "当前观测显示搬运路线不可达。")
        return Intent(target, matches[0])
    if text.startswith(("把", "将", "拿", "搬", "抓")):
        return clarify("object_unclear")
    return PlanningDecision(Disposition.REJECTED, ErrorCode.INVALID_PLAN, "请提供已知区域或桌面之间的搬运请求。")
