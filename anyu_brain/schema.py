"""Build and check the version 1.0 wire schema using the standard library."""

import json
import math
import re
from datetime import datetime, timezone
from types import MappingProxyType

from .contracts import (
    SCHEMA_VERSION,
    ContractError,
    ErrorCode,
    Outcome,
    Phase,
    Recoverability,
    SkillSpec,
    StateConsistency,
)


SKILL_SPECS = MappingProxyType({
    "navigate_to": SkillSpec(
        "navigate_to", True, False, True,
        ("navigation_available", "allowed_zone", "sufficient_battery"),
        ("robot_in_target_zone", "arrival_pose_observed"), Recoverability.MANUAL_REVIEW,
    ),
    "find_object": SkillSpec(
        "find_object", True, True, False,
        ("camera_online", "allowed_object"),
        ("object_identity_and_pose_observed", "confidence_checked"), Recoverability.READ_ONLY_RETRY,
    ),
    "pick_object": SkillSpec(
        "pick_object", True, False, True,
        ("gripper_empty", "trusted_fresh_observation", "sufficient_battery"),
        ("holding_requested_object",), Recoverability.MANUAL_REVIEW,
    ),
    "place_object": SkillSpec(
        "place_object", True, False, True,
        ("gripper_holding", "in_allowed_surface_zone", "sufficient_battery"),
        ("object_on_target_surface", "gripper_empty"), Recoverability.MANUAL_REVIEW,
    ),
    "speak": SkillSpec(
        "speak", True, False, False, ("speech_available",),
        ("speech_finished",), Recoverability.NONE,
    ),
    "get_robot_state": SkillSpec(
        "get_robot_state", False, True, False, ("state_query_available",),
        ("snapshot_timestamp_present", "state_consistency_reported"), Recoverability.READ_ONLY_RETRY,
    ),
})


def _ref(name):
    return {"$ref": f"#/$defs/{name}"}


def _object(properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


def _array(items, minimum=0):
    return {"type": "array", "items": items, "minItems": minimum}


def _enum(values):
    return {"type": "string", "enum": list(values)}


def _nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def _envelope(payload_schema):
    return _object({
        "schema_version": _enum((SCHEMA_VERSION,)),
        "request_id": _ref("Identifier"),
        "task_id": _ref("Identifier"),
        "step_id": _ref("Identifier"),
        "skill": _ref("Identifier"),
        "timestamp": _ref("Timestamp"),
        **payload_schema,
    })


def build_schema():
    """Return a detached JSON Schema document suitable for clients and handoff."""
    identifier = _ref("Identifier")
    name = _ref("Name")
    stamp = _ref("Timestamp")
    number = {"type": "number"}
    boolean = {"type": "boolean"}
    confidence = {"type": "number", "minimum": 0, "maximum": 1}
    percentage = {"type": "number", "minimum": 0, "maximum": 100}
    outcome = _enum(item.value for item in Outcome)
    consistency = _enum(item.value for item in StateConsistency)
    error = _enum(item.value for item in ErrorCode)
    recovery = _enum(item.value for item in Recoverability)
    timeout = {"type": "integer", "minimum": 1}
    message = {"type": "string"}
    evidence_list = _array(_ref("Evidence"))
    params = {
        "navigate_to": {"target_zone": identifier},
        "find_object": {"object_name": name},
        "pick_object": {"object_id": identifier, "pose_3d": _ref("Pose3D")},
        "place_object": {"target_surface": identifier},
        "speak": {"text": {"type": "string", "pattern": r"\S"}, "tone": name},
        "get_robot_state": {"category": _enum(("all", "battery", "zone", "holding", "status"))},
    }
    payloads = {
        "navigate_to": _object({"arrived": _nullable(boolean), "pose": _nullable(_ref("Pose3D"))}),
        "find_object": _object({
            "found": _nullable(boolean), "object_id": _nullable(identifier),
            "pose_3d": _nullable(_ref("Pose3D")), "confidence": _nullable(confidence),
        }),
        "pick_object": _object({"grasped": _nullable(boolean)}),
        "place_object": _object({"placed": _nullable(boolean)}),
        "speak": _object({"finished": _nullable(boolean)}),
        "get_robot_state": _ref("RobotState"),
    }
    definitions = {
        "Identifier": {
            "type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}(?![\s\S])",
        },
        "Name": {"type": "string", "pattern": r"\S"},
        "Timestamp": {
            "type": "string", "format": "date-time",
            "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$",
        },
        "Pose3D": _object({
            "x": number, "y": number, "z": number, "frame_id": identifier,
            "unit": _enum(("m",)), "observed_at": stamp,
        }),
        "ObjectObservation": _object({
            "object_id": identifier, "object_name": name, "zone": identifier,
            "pose_3d": _ref("Pose3D"), "confidence": confidence,
        }),
        "RobotState": _object({
            "battery": _nullable(percentage), "zone": _nullable(identifier),
            "holding": _nullable(identifier), "gripper": _enum(("empty", "holding", "unknown")),
            "estop": _nullable(boolean), "online": _nullable(boolean),
            "camera_online": _nullable(boolean), "observed_at": stamp,
            "state_consistency": consistency,
        }),
        "Evidence": _object({"source": name, "reference": identifier, "observed_at": stamp}),
        "ContractError": _object({"error_code": error, "message": message}),
        "TraceEvent": _object({
            "schema_version": _enum((SCHEMA_VERSION,)), "task_id": identifier,
            "step_id": _nullable(identifier), "request_id": _nullable(identifier),
            "timestamp": stamp, "phase": _enum(item.value for item in Phase),
            "status": _nullable(outcome), "error_code": error,
            "state_consistency": consistency, "evidence": evidence_list,
        }),
        "SkillSpec": _object({
            "name": _enum(SKILL_SPECS), "cancellable": boolean, "read_only": boolean, "motion": boolean,
            "preconditions": _array(name), "postconditions": _array(name), "recoverability": recovery,
        }),
    }
    request_fields = {"timeout_ms": timeout, "parameters": {"type": "object"}}
    result_fields = {
        "status": outcome, "error_code": error, "message": message, "evidence": evidence_list,
        "state_consistency": consistency, "recoverability": recovery,
        "data": _nullable({"type": "object"}),
    }
    step_fields = {"step_id": identifier, "skill": identifier, "depends_on": _array(identifier),
                   "timeout_ms": timeout, "parameters": {"type": "object"}}
    plan_fields = {"schema_version": _enum((SCHEMA_VERSION,)), "task_id": identifier,
                   "timestamp": stamp, "steps": _array(_ref("PlanStep"), minimum=1)}
    definitions["RequestEnvelope"] = _envelope(request_fields)
    definitions["ResultEnvelope"] = _envelope(result_fields)
    definitions["PlanEnvelope"] = _object({**plan_fields, "steps": _array(_object(step_fields), minimum=1)})
    for skill in SKILL_SPECS:
        request = _envelope({**request_fields, "parameters": _object(params[skill])})
        result = _envelope({**result_fields, "data": _nullable(payloads[skill])})
        request["properties"]["skill"] = _enum((skill,))
        result["properties"]["skill"] = _enum((skill,))
        plan_params = {"observation_step_id": identifier} if skill == "pick_object" else params[skill]
        definitions[f"{skill}_request"] = request
        definitions[f"{skill}_result"] = result
        definitions[f"{skill}_step"] = _object({
            **step_fields, "skill": _enum((skill,)), "parameters": _object(plan_params),
        })
    for name, suffix in (("SkillRequest", "request"), ("SkillResult", "result"), ("PlanStep", "step")):
        definitions[name] = {"oneOf": [_ref(f"{skill}_{suffix}") for skill in SKILL_SPECS]}
    definitions["TaskPlan"] = _object(plan_fields)
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": f"Anyu Brain skill contract {SCHEMA_VERSION}",
        "oneOf": [_ref(name) for name in (
            "SkillRequest", "SkillResult", "TaskPlan", "TraceEvent", "RobotState",
            "SkillSpec", "Pose3D", "ObjectObservation", "ContractError",
        )],
        "$defs": definitions,
    }


_DEFS = build_schema()["$defs"]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    whole_seconds, _, fraction = value[:-1].partition(".")
    microseconds = fraction.ljust(6, "0")
    return datetime.fromisoformat(f"{whole_seconds}.{microseconds}+00:00")


def validate_shape(name: str, value: object) -> None:
    """Check a named shape. Stateful and cross-field rules live in the registry."""
    _validate(_DEFS[name], value, "$", _DEFS)


def validate_document(schema: dict, value: object) -> None:
    """Validate a local schema using the same vocabulary as the skill contracts."""
    _validate(schema, value, "$", schema.get("$defs", {}))


def _invalid(path, reason):
    return ContractError(ErrorCode.INVALID_ARGUMENT, f"{path}: {reason}")


def _validate(schema, value, path, definitions):
    if "$ref" in schema:
        _validate(definitions[schema["$ref"].rsplit("/", 1)[1]], value, path, definitions)
        return
    if "anyOf" in schema:
        inner, _ = schema["anyOf"]
        if value is not None:
            _validate(inner, value, path, definitions)
        return
    if "oneOf" in schema:
        for candidate in schema["oneOf"]:
            try:
                _validate(candidate, value, path, definitions)
            except ContractError:
                continue
            return
        raise _invalid(path, "does not match a supported contract shape")

    expected = schema["type"]
    actual = type(value)
    matches = {
        "object": actual is dict, "array": actual is list, "string": actual is str,
        "boolean": actual is bool, "integer": actual is int, "null": value is None,
        "number": actual is int or (actual is float and math.isfinite(value)),
    }
    if not matches[expected]:
        raise _invalid(path, f"expected {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise _invalid(path, "value is outside the enumerated values")
    if "minimum" in schema and value < schema["minimum"]:
        raise _invalid(path, "value is below the minimum")
    if "maximum" in schema and value > schema["maximum"]:
        raise _invalid(path, "value is above the maximum")
    if "pattern" in schema and re.search(schema["pattern"], value) is None:
        raise _invalid(path, "value has an invalid format")
    if schema.get("format") == "date-time":
        try:
            parse_timestamp(value)
        except ValueError as error:
            raise _invalid(path, "expected a valid UTC timestamp") from error
    if "properties" in schema:
        properties = schema["properties"]
        if value.keys() - properties.keys():
            raise _invalid(path, "unexpected field")
        for field in schema["required"]:
            child = f"{path}.{field}"
            if field not in value:
                raise _invalid(child, "required field is missing")
            _validate(properties[field], value[field], child, definitions)
    if "items" in schema:
        if len(value) < schema.get("minItems", 0):
            raise _invalid(path, "array has too few elements")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise _invalid(path, "array has too many elements")
        for index, item in enumerate(value):
            _validate(schema["items"], item, f"{path}[{index}]", definitions)


if __name__ == "__main__":
    print(json.dumps(build_schema(), ensure_ascii=True, indent=2))
