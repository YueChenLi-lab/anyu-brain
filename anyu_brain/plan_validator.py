"""Validate model drafts and compile them to the existing P01 TaskPlan."""

import json
from dataclasses import dataclass

from .contracts import SCHEMA_VERSION, ContractError, ErrorCode, TaskPlan
from .planning_domain import CLARIFICATIONS, Intent, KnownObject
from .registry import SkillRegistry
from .safety import SafetyPolicy, require
from .schema import SKILL_SPECS, _array, _enum, _nullable, _object, _ref, build_schema, validate_document, validate_shape

PLANNER_VERSION = "1.0"
_MAX_RESPONSE_CHARS = 65536


def build_planner_schema(skills: tuple[str, ...] = tuple(SKILL_SPECS), max_steps: int = 16) -> dict:
    base = build_schema()["$defs"]
    identifier = _ref("Identifier")
    definitions = {"Identifier": base["Identifier"]}
    overrides = {
        "find_object": _object({"object_ref": identifier}),
        "pick_object": _object({"object_ref": identifier, "observation_step_id": identifier}),
        "speak": _object({"message_id": _enum(("task_finished",)), "tone": _enum(("friendly", "neutral"))}),
    }
    for skill in skills:
        fields = base[f"{skill}_step"]["properties"]
        definitions[f"{skill}_step"] = _object({
            **fields, "goal_id": identifier, "parameters": overrides.get(skill, fields["parameters"]),
            "depends_on": {**fields["depends_on"], "maxItems": max_steps},
        })
    goal = _object({
        "goal_id": identifier, "kind": _enum(("navigate", "acquire", "deliver")),
        "target": identifier, "object_ref": _nullable(identifier),
    })
    header = {"schema_version": _enum((PLANNER_VERSION,)), "task_id": identifier}
    plan_steps = {"items": {"oneOf": [_ref(f"{skill}_step") for skill in skills]}, "type": "array",
                  "minItems": 1, "maxItems": max_steps}
    branches = [_object({
        **header, "disposition": _enum(("clarify",)), "clarification": _object({"reason": _enum(CLARIFICATIONS)}),
        "subgoals": {**_array(goal), "maxItems": 0}, "steps": {**_array({"type": "object"}), "maxItems": 0},
    })]
    if skills:
        branches.insert(0, _object({
            **header, "disposition": _enum(("plan",)), "clarification": {"type": "null"},
            "subgoals": {**_array(goal, minimum=1), "maxItems": 2}, "steps": plan_steps,
        }))
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Anyu Brain planner draft 1.0",
        "$defs": definitions, "oneOf": branches,
    }


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value: str):
    raise ValueError("non-JSON numeric value")


def decode_draft(text: str) -> dict:
    require(type(text) is str and len(text) <= _MAX_RESPONSE_CHARS,
            ErrorCode.INVALID_PLAN, "planner response has invalid type or size")
    try:
        document = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (ValueError, RecursionError) as error:
        raise ContractError(ErrorCode.INVALID_PLAN, "planner response is not strict JSON") from error
    require(type(document) is dict, ErrorCode.INVALID_PLAN, "planner response is not a JSON object")
    return document


@dataclass(frozen=True)
class _Action:
    goal: str
    step_id: str
    skill: str
    parameters: dict[str, str]


def _goals(intent: Intent) -> tuple[tuple[str, str, str | None], ...]:
    if intent.object is None:
        return (("navigate", intent.target, None),)
    return (("acquire", intent.object.zone, intent.object.reference),
            ("deliver", intent.target, intent.object.reference))


def _actions(intent: Intent, policy: SafetyPolicy) -> tuple[_Action, ...]:
    if intent.object is None:
        return (_Action("navigate", "navigate", "navigate_to", {"target_zone": intent.target}),)
    item = intent.object
    return (
        _Action("acquire", "to-living-room", "navigate_to", {"target_zone": item.zone}),
        _Action("acquire", "find", "find_object", {"object_ref": item.reference}),
        _Action("acquire", "pick", "pick_object", {"object_ref": item.reference, "observation_step_id": "find"}),
        _Action("deliver", "to-study", "navigate_to", {"target_zone": policy.surface_zones[intent.target]}),
        _Action("deliver", "place", "place_object", {"target_surface": intent.target}),
        _Action("deliver", "speak", "speak", {"message_id": "task_finished", "tone": "friendly"}),
    )


def default_draft(task_id: str, intent: Intent, policy: SafetyPolicy, *, include_speech: bool = True) -> dict:
    steps = []
    for action in _actions(intent, policy):
        if action.skill == "speak" and not include_speech:
            continue
        steps.append({
            "step_id": action.step_id, "goal_id": action.goal, "skill": action.skill,
            "timeout_ms": 1000, "depends_on": [steps[-1]["step_id"]] if steps else [],
            "parameters": action.parameters,
        })
    return {
        "schema_version": PLANNER_VERSION, "task_id": task_id, "disposition": "plan", "clarification": None,
        "subgoals": [{"goal_id": kind, "kind": kind, "target": target, "object_ref": reference}
                     for kind, target, reference in _goals(intent)],
        "steps": steps,
    }


class PlanValidator:
    def __init__(self, registry: SkillRegistry, policy: SafetyPolicy, objects: tuple[KnownObject, ...],
                 max_steps: int, permissions: frozenset[str]):
        self.registry = registry
        self.policy = policy
        self.objects = {item.reference: item for item in objects}
        require(len(self.objects) == len(objects), ErrorCode.INVALID_ARGUMENT, "duplicate local object reference")
        for item in objects:
            validate_shape("Identifier", item.reference)
            validate_shape("Name", item.name)
            require(item.name in policy.object_names and item.zone in policy.zones,
                    ErrorCode.INVALID_ARGUMENT, "local object is outside the planning allowlist")
        self.skills = tuple(spec.name for spec in registry.export_metadata() if spec.name in permissions)
        self.schema = build_planner_schema(self.skills, max_steps)
        self.max_steps = max_steps

    def check_draft(self, value: dict, task_id: str) -> None:
        steps = value.get("steps")
        if type(steps) is list:
            require(len(steps) <= self.max_steps, ErrorCode.INVALID_PLAN, "step limit exceeded")
            for step in steps:
                if type(step) is dict and type(step.get("skill")) is str:
                    self.registry.lookup(step["skill"])
                    require(step["skill"] in self.skills, ErrorCode.FORBIDDEN, "skill permission is missing")
        validate_document(self.schema, value)
        require(value["task_id"] == task_id, ErrorCode.INVALID_PLAN, "planner changed task ID")

    def compile(self, value: dict, task_id: str, timestamp: str, intent: Intent,
                initial_zone: str | None) -> TaskPlan:
        self.check_draft(value, task_id)
        require(value["disposition"] == "plan", ErrorCode.INVALID_PLAN, "planner did not supply a plan")
        goals = {}
        for goal in value["subgoals"]:
            require(goal["goal_id"] not in goals, ErrorCode.INVALID_PLAN, "duplicate subgoal ID")
            goals[goal["goal_id"]] = goal["kind"]
            self._check_object(goal["object_ref"])
        supplied_goals = tuple((goal["kind"], goal["target"], goal["object_ref"]) for goal in value["subgoals"])
        require(supplied_goals == _goals(intent), ErrorCode.INVALID_PLAN, "subgoals differ from the resolved request")

        steps = []
        actions = []
        for step in value["steps"]:
            kind = goals.get(step["goal_id"])
            require(kind is not None, ErrorCode.INVALID_PLAN, "unresolved subgoal reference")
            skill, params = step["skill"], step["parameters"]
            self._check_object(params.get("object_ref"))
            if skill == "speak":
                require(step is value["steps"][-1] and kind == supplied_goals[-1][0],
                        ErrorCode.INVALID_PLAN, "completion speech must follow the requested action")
            elif skill != "get_robot_state":
                actions.append(self._signature(kind, skill, params))
            compiled = {key: step[key] for key in ("step_id", "skill", "timeout_ms", "depends_on")}
            compiled["parameters"] = self._parameters(skill, params)
            steps.append(compiled)

        plan = self.registry.validate_plan({
            "schema_version": SCHEMA_VERSION, "task_id": task_id, "timestamp": timestamp, "steps": steps,
        })
        expected = [
            self._signature(action.goal, action.skill, action.parameters)
            for action in _actions(intent, self.policy) if action.skill != "speak"
        ]
        can_skip_source = intent.object is not None and initial_zone == intent.object.zone
        require(actions == expected or (can_skip_source and actions == expected[1:]),
                ErrorCode.INVALID_PLAN, "steps change the requested object, route or operation")
        return plan

    def _check_object(self, reference: str | None) -> None:
        require(reference is None or reference in self.objects, ErrorCode.OBJECT_NOT_ALLOWED,
                "unknown model object reference")

    @staticmethod
    def _signature(goal: str, skill: str, params: dict) -> tuple:
        return goal, skill, {key: value for key, value in params.items() if key != "observation_step_id"}

    def _parameters(self, skill: str, params: dict) -> dict:
        if skill == "find_object":
            return {"object_name": self.objects[params["object_ref"]].name}
        if skill == "pick_object":
            return {"observation_step_id": params["observation_step_id"]}
        if skill == "speak":
            return {"text": "任务已完成。", "tone": params["tone"]}
        return params


if __name__ == "__main__":
    print(json.dumps(build_planner_schema(), indent=2))
