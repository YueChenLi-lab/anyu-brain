"""Resolve a small set of memory questions without constructing executable goals."""

import re
import sqlite3
from collections import defaultdict
from datetime import timedelta

from .contracts import ErrorCode
from .memory import Fact, Kind, MemoryStore, Source
from .planning_domain import MOCK_OBJECTS, Disposition, PlanningDecision, normalize
from .schema import parse_timestamp

_LABELS = {
    "living_room": "客厅", "study": "书房", "charging_area": "充电区",
    "living_room_table": "客厅桌", "study_table": "书房桌",
}
_RECENT = re.compile(r"刚才(?:在)?(?:(客厅桌|书房桌|桌)上(?:的)?)?(.+?)(?:在哪里|在哪儿|在哪|的位置)?")
_USUAL = re.compile(r"(?:我)?平时(?:把)?(.+?)(?:放在哪里|放在哪儿|放在哪|放哪儿|放哪)")
_RECENT_AGE = timedelta(minutes=10)
_CONFLICT_WINDOW = timedelta(minutes=2)


class PlanningMemory:
    """A local Planner context with only historical, allowlisted search locations."""

    def __init__(self, store: MemoryStore):
        self._store = store

    def _locations(self, name: str) -> tuple[Fact, ...]:
        references = [item.reference for item in MOCK_OBJECTS if name in {item.name, item.reference}]
        if len(references) != 1:
            return ()
        return tuple(fact for fact in self._store.query(Kind.LOCATION, references[0], planner_only=True, limit=1000)
                     if fact.confidence >= self._store.policy.minimum_confidence)

    @staticmethod
    def _conflicting(records: tuple[Fact, ...]) -> bool:
        newest = records[0]
        since = parse_timestamp(newest.observed_at) - _CONFLICT_WINDOW
        surfaces = set()
        for fact in records:
            if parse_timestamp(fact.observed_at) < since:
                break
            if fact.zone != newest.zone:
                return True
            if fact.surface is not None:
                surfaces.add(fact.surface)
            if fact.source == Source.TASK:
                break
        return len(surfaces) > 1

    @staticmethod
    def _label(fact: Fact) -> str:
        return _LABELS.get(fact.surface or fact.zone, "允许区域")

    def search_hint(self, name: str) -> str | None:
        try:
            records = self._locations(name)
        except sqlite3.Error:
            return None
        if records and not self._conflicting(records):
            return f"历史搜索线索指向{self._label(records[0])}。仍需现场确认。"
        return None

    def hint_for_request(self, text: str) -> str | None:
        names = {item.name for item in MOCK_OBJECTS if item.name in text or item.reference in text}
        return self.search_hint(next(iter(names))) if len(names) == 1 else None

    def resolve_query(self, text: str) -> PlanningDecision | None:
        text = normalize(text)
        recent = _RECENT.fullmatch(text)
        usual = _USUAL.fullmatch(text)
        if recent is None and usual is None:
            return None
        name = recent[2] if recent else usual[1]
        try:
            records = self._locations(name)
        except sqlite3.Error:
            return self._clarify("无法读取历史记忆，请说明物品和桌面。", ErrorCode.STATE_UNAVAILABLE)
        if not records:
            return self._clarify("没有足够的有效历史记录，请说明物品和桌面。", ErrorCode.NOT_FOUND)
        if self._conflicting(records):
            return self._clarify("历史位置记录有冲突，请说明是哪张桌子或现场确认。", ErrorCode.STATE_CONFLICT)
        if recent:
            newest = records[0]
            expected = recent[1]
            if (_RECENT_AGE < self._store.clock() - parse_timestamp(newest.observed_at)
                    or (expected and newest.surface is None)
                    or (expected not in {None, "桌"} and self._label(newest) != expected)):
                return self._clarify("无法确认你指的是哪次桌面观测，请说明具体桌面。", ErrorCode.STALE_STATE)
            return PlanningDecision(Disposition.ANSWER, reply=f"刚才的历史记录指向{self._label(newest)}。当前位置需现场确认。")

        days = defaultdict(set)
        for fact in records:
            days[(fact.zone, fact.surface)].add(fact.observed_at[:10])
        best = max(map(len, days.values()))
        common = {location for location, dates in days.items() if len(dates) == best}
        if best < 2 or len(common) != 1:
            return self._clarify("目前无法判断平时放在哪里，请补充常放的桌面。", ErrorCode.STATE_UNAVAILABLE)
        likely = next(fact for fact in records if (fact.zone, fact.surface) in common)
        return PlanningDecision(Disposition.ANSWER, reply=f"在 {best} 个有记录的日期，位置指向{self._label(likely)}。当前位置需现场确认。")

    @staticmethod
    def _clarify(reply: str, code: ErrorCode) -> PlanningDecision:
        return PlanningDecision(Disposition.CLARIFY, code, reply)
