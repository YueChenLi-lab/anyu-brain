import json
import re
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
from pathlib import Path

from anyu_brain.contracts import ContractError, ErrorCode
from anyu_brain.registry import SkillRegistry, build_default_registry
from anyu_brain.safety import MOCK_POLICY, SkillAccess, ValidationContext
from anyu_brain.schema import SKILL_SPECS, build_schema, validate_shape


ROOT = Path(__file__).resolve().parents[1]
START = "2026-11-29T06:00:00Z"
OBSERVED = "2026-11-29T06:00:01Z"
NOW = datetime(2026, 11, 29, 6, 0, 2, tzinfo=timezone.utc)
ALL_SKILLS = frozenset({
    "navigate_to", "find_object", "pick_object", "place_object", "speak", "get_robot_state",
})
ACCESS = SkillAccess(ALL_SKILLS, ALL_SKILLS)


def request(skill, **parameters):
    return {
        "schema_version": "1.0", "request_id": "request-1", "task_id": "task-1",
        "step_id": "step-1", "skill": skill, "timestamp": START,
        "timeout_ms": 1000, "parameters": parameters,
    }


def result_for(skill_request, status, code, **changes):
    return {
        "schema_version": skill_request["schema_version"],
        "request_id": skill_request["request_id"], "task_id": skill_request["task_id"],
        "step_id": skill_request["step_id"], "skill": skill_request["skill"],
        "timestamp": OBSERVED, "status": status, "error_code": code.value,
        "message": "", "evidence": [], "state_consistency": "unknown",
        "recoverability": "none", "data": None, **changes,
    }


def pose(**changes):
    return {
        "x": 0.4, "y": 0.1, "z": 0.2, "frame_id": "base_link", "unit": "m",
        "observed_at": OBSERVED, **changes,
    }


def state(**changes):
    return {
        "battery": 72, "zone": "living_room", "holding": None, "gripper": "empty",
        "estop": False, "online": True, "camera_online": True, "observed_at": OBSERVED,
        "state_consistency": "consistent", **changes,
    }


def observation(**changes):
    return {
        "object_id": "toy-1", "object_name": "玩具", "zone": "living_room",
        "pose_3d": pose(), "confidence": 0.91, **changes,
    }


def plan():
    return {
        "schema_version": "1.0", "task_id": "task-1", "timestamp": START,
        "steps": [
            {"step_id": "look", "skill": "find_object", "depends_on": [],
             "timeout_ms": 1000, "parameters": {"object_name": "玩具"}},
            {"step_id": "pick", "skill": "pick_object", "depends_on": ["look"],
             "timeout_ms": 1000, "parameters": {"observation_step_id": "look"}},
        ],
    }


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.registry = build_default_registry()
        self.context = ValidationContext(NOW, ACCESS, False, state(), observation())
        self.navigate = request("navigate_to", target_zone="study")
        self.pick = request("pick_object", object_id="toy-1", pose_3d=pose())

    def assert_code(self, code, action, *args):
        with self.assertRaises(ContractError) as rejected:
            action(*args)
        self.assertEqual(rejected.exception.error_code, code)
        reply = rejected.exception.to_dict()
        self.assertEqual(set(reply), {"error_code", "message"})
        self.assertEqual(reply["error_code"], code.value)
        self.assertTrue(reply["message"])

    def test_register_lookup_and_read_only_metadata(self):
        registry = SkillRegistry()
        self.assertEqual(registry.export_metadata(), ())
        self.assert_code(ErrorCode.UNKNOWN_SKILL, registry.lookup, "speak")
        for skill in ALL_SKILLS:
            spec = registry.register(skill)
            self.assertIs(registry.lookup(skill), spec)
            self.assertTrue(spec.preconditions)
            self.assertTrue(spec.postconditions)
        self.assertEqual({spec.name for spec in registry.export_metadata()}, ALL_SKILLS)
        self.assertEqual(set(SKILL_SPECS), ALL_SKILLS)
        self.assert_code(ErrorCode.DUPLICATE_SKILL, registry.register, "speak")
        self.assert_code(ErrorCode.UNKNOWN_SKILL, registry.register, "rotate_joint")
        with self.assertRaises(FrozenInstanceError):
            registry.lookup("speak").cancellable = False

    def test_all_six_requests_get_validated(self):
        held = replace(self.context, state=state(zone="study", holding="toy-1", gripper="holding"))
        cases = (
            (self.navigate, self.context),
            (request("find_object", object_name="玩具"), self.context),
            (self.pick, self.context),
            (request("place_object", target_surface="study_table"), held),
            (request("speak", text="你好", tone="friendly"), self.context),
            (request("get_robot_state", category="all"), self.context),
        )
        for value, context in cases:
            with self.subTest(skill=value["skill"]):
                checked = self.registry.validate_request(value, context)
                self.assertEqual(checked, value)
                self.assertIsNot(checked["parameters"], value["parameters"])

    def test_unknown_skill_from_request(self):
        self.assert_code(ErrorCode.UNKNOWN_SKILL, self.registry.validate_request,
                         request("control_motor"), self.context)

    def test_strict_request_envelope(self):
        for value in (
            {"skill": "navigate_to"},
            {**self.navigate, "timeout_ms": True},
            {**self.navigate, "timeout_ms": 0},
            {**self.navigate, "timeout_ms": 1.5},
            {**self.navigate, "timestamp": "2026-02-30T06:00:00Z"},
            {**self.navigate, "timestamp": "2026-11-29T06:00:00"},
            {**self.navigate, "timestamp": "2026-11-29T06:00:00+00:00"},
            {**self.navigate, "request_id": "request-1\n"},
            {**self.navigate, "policy": {"minimum_battery": 0}},
        ):
            with self.subTest(value=value):
                self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_request, value, self.context)
        self.assert_code(ErrorCode.UNSUPPORTED_VERSION, self.registry.validate_request,
                         {**self.navigate, "schema_version": "2.0"}, self.context)

    def test_strict_parameters(self):
        for value in (
            request("navigate_to"),
            request("navigate_to", target_zone=17),
            request("navigate_to", target_zone="study", velocity=0.3),
            request("get_robot_state", category="raw"),
            request("speak", text="   ", tone="friendly"),
            request("pick_object", object_id="toy-1", pose_3d=pose(x=True)),
            request("pick_object", object_id="toy-1", pose_3d=pose(x=float("inf"))),
            request("pick_object", object_id="toy-1", pose_3d=pose(x=float("nan"))),
            request("pick_object", object_id="toy-1", pose_3d=pose(unit="cm")),
            request("pick_object", object_id="toy-1", pose_3d={k: v for k, v in pose().items() if k != "frame_id"}),
            request("pick_object", object_id="toy-1", pose_3d={k: v for k, v in pose().items() if k != "observed_at"}),
        ):
            with self.subTest(value=value):
                self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_request, value, self.context)

    def test_allowlists(self):
        for code, value in (
            (ErrorCode.ZONE_NOT_ALLOWED, request("navigate_to", target_zone="outside")),
            (ErrorCode.OBJECT_NOT_ALLOWED, request("find_object", object_name="未登记")),
            (ErrorCode.SURFACE_NOT_ALLOWED, request("place_object", target_surface="outside_table")),
        ):
            self.assert_code(code, self.registry.validate_request, value, self.context)

    def test_capability_and_permissions(self):
        self.assertEqual(self.registry.check_availability("speak", ACCESS).name, "speak")
        restricted = replace(ACCESS, permitted_skills=ALL_SKILLS - {"navigate_to"})
        offline = replace(ACCESS, available_skills=ALL_SKILLS - {"navigate_to"})
        for code, access in ((ErrorCode.FORBIDDEN, restricted), (ErrorCode.CAPABILITY_UNAVAILABLE, offline)):
            self.assert_code(code, self.registry.check_availability, "navigate_to", access)
            self.assert_code(code, self.registry.validate_request, self.navigate, replace(self.context, access=access))

    def test_cancelled_and_estop_block_every_scheduled_skill(self):
        read = request("get_robot_state", category="status")
        speak = request("speak", text="你好", tone="friendly")
        for value in (self.navigate, read, speak, self.pick):
            for code, context in (
                (ErrorCode.CANCELLED, replace(self.context, cancelled=True)),
                (ErrorCode.ESTOP_ACTIVE, replace(self.context, state=state(estop=True))),
                (ErrorCode.STATE_UNAVAILABLE, replace(self.context, cancelled=None)),
            ):
                self.assert_code(code, self.registry.validate_request, value, context)

    def test_read_only_observation_can_bootstrap_state(self):
        query = request("get_robot_state", category="all")
        self.assertEqual(self.registry.validate_observation_request(query, ACCESS), query)
        self.assert_code(ErrorCode.FORBIDDEN, self.registry.validate_observation_request, self.navigate, ACCESS)
        self.assert_code(ErrorCode.FORBIDDEN, self.registry.validate_observation_request,
                         query, replace(ACCESS, permitted_skills=frozenset()))

    def test_missing_and_conflicting_state_fails_closed(self):
        missing_battery = state()
        del missing_battery["battery"]
        for code, snapshot in (
            (ErrorCode.STATE_UNAVAILABLE, None),
            (ErrorCode.STATE_UNAVAILABLE, missing_battery),
            (ErrorCode.STATE_UNAVAILABLE, state(estop=None)),
            (ErrorCode.STATE_UNAVAILABLE, state(online=None)),
            (ErrorCode.STATE_UNAVAILABLE, state(battery=None)),
            (ErrorCode.STATE_UNAVAILABLE, state(zone=None)),
            (ErrorCode.STATE_UNAVAILABLE, state(state_consistency="unverified")),
            (ErrorCode.STATE_CONFLICT, state(state_consistency="conflicting")),
            (ErrorCode.STATE_CONFLICT, state(holding="toy-1")),
            (ErrorCode.STATE_CONFLICT, state(gripper="holding")),
            (ErrorCode.ROBOT_OFFLINE, state(online=False)),
            (ErrorCode.LOW_BATTERY, state(battery=19)),
        ):
            self.assert_code(code, self.registry.validate_request,
                             self.navigate, replace(self.context, state=snapshot))

    def test_stale_and_future_state(self):
        for observed_at in ("2026-11-29T05:59:59Z", "2026-11-29T06:00:03Z"):
            self.assert_code(ErrorCode.STALE_STATE, self.registry.validate_request,
                             self.navigate, replace(self.context, state=state(observed_at=observed_at)))

    def test_inclusive_mock_thresholds_and_fractional_timestamp(self):
        trusted_pose = pose(observed_at="2026-11-29T05:59:59.0Z")
        context = replace(
            self.context, state=state(battery=20, observed_at=START),
            observation=observation(pose_3d=trusted_pose, confidence=0.80),
        )
        value = request("pick_object", object_id="toy-1", pose_3d=trusted_pose)
        self.assertEqual(self.registry.validate_request(value, context), value)

    def test_pose_age_and_frame(self):
        for code, target_pose in (
            (ErrorCode.POSE_STALE, pose(observed_at="2026-11-29T05:59:58Z")),
            (ErrorCode.POSE_STALE, pose(observed_at="2026-11-29T06:00:03Z")),
            (ErrorCode.FRAME_NOT_ALLOWED, pose(frame_id="unknown_frame")),
        ):
            self.assert_code(code, self.registry.validate_request,
                             request("pick_object", object_id="toy-1", pose_3d=target_pose), self.context)

    def test_pick_requires_independent_matching_observation(self):
        cases = (
            (ErrorCode.POSE_UNTRUSTED, None),
            (ErrorCode.POSE_UNTRUSTED, observation(object_id="different-id")),
            (ErrorCode.POSE_UNTRUSTED, observation(pose_3d=pose(x=0.8))),
            (ErrorCode.POSE_UNTRUSTED, observation(zone="study")),
            (ErrorCode.POSE_UNTRUSTED, {"object_id": "toy-1"}),
            (ErrorCode.OBJECT_NOT_ALLOWED, observation(object_name="未登记")),
            (ErrorCode.LOW_CONFIDENCE, observation(confidence=0.79)),
        )
        for code, trusted in cases:
            with self.subTest(code=code, observation=trusted):
                self.assert_code(code, self.registry.validate_request,
                                 self.pick, replace(self.context, observation=trusted))

    def test_pick_camera_gripper_and_place_preconditions(self):
        for code, snapshot in (
            (ErrorCode.CAPABILITY_UNAVAILABLE, state(camera_online=False)),
            (ErrorCode.STATE_UNAVAILABLE, state(camera_online=None)),
            (ErrorCode.STATE_UNAVAILABLE, state(gripper="unknown")),
            (ErrorCode.PRECONDITION_FAILED, state(gripper="holding", holding="toy-2")),
        ):
            self.assert_code(code, self.registry.validate_request,
                             self.pick, replace(self.context, state=snapshot))
        place = request("place_object", target_surface="study_table")
        for snapshot in (state(zone="study"), state(gripper="holding", holding="toy-1")):
            self.assert_code(ErrorCode.PRECONDITION_FAILED, self.registry.validate_request,
                             place, replace(self.context, state=snapshot))

    def test_policy_configuration_is_frozen_and_injected_locally(self):
        zones = {"study"}
        surfaces = {"study_table": "study"}
        policy = replace(MOCK_POLICY, zones=zones, surface_zones=surfaces, minimum_battery=85)
        zones.add("living_room")
        surfaces["shop_table"] = "shop"
        self.assertEqual(policy.zones, {"study"})
        self.assertEqual(dict(policy.surface_zones), {"study_table": "study"})
        with self.assertRaises(TypeError):
            policy.surface_zones["shop_table"] = "shop"
        with self.assertRaises(FrozenInstanceError):
            policy.minimum_battery = 0
        custom_registry = build_default_registry(policy)
        self.assert_code(ErrorCode.LOW_BATTERY, custom_registry.validate_request,
                         self.navigate, replace(self.context, state=state(zone="study")))
        self.assertEqual(self.registry.validate_request(self.navigate, self.context), self.navigate)

    def test_plan_validates_symbolic_grasp_reference(self):
        value = plan()
        self.assertEqual(self.registry.validate_plan(value), value)
        value["steps"][1]["parameters"]["pose_3d"] = pose()
        self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_plan, value)

    def test_plan_rejects_invalid_dependencies_and_wrong_sources(self):
        for dependencies in ([], ["pick"], ["missing"], ["look", "look"]):
            value = plan()
            value["steps"][1]["depends_on"] = dependencies
            self.assert_code(ErrorCode.INVALID_PLAN, self.registry.validate_plan, value)
        value = plan()
        value["steps"][0].update(skill="speak", parameters={"text": "你好", "tone": "friendly"})
        self.assert_code(ErrorCode.INVALID_PLAN, self.registry.validate_plan, value)
        value = plan()
        value["steps"].append(deepcopy(value["steps"][0]))
        self.assert_code(ErrorCode.INVALID_PLAN, self.registry.validate_plan, value)

    def test_result_terminal_statuses_are_distinct(self):
        for status, code, fields in (
            ("rejected", ErrorCode.FORBIDDEN, {}),
            ("failed", ErrorCode.PATH_BLOCKED, {"data": {"arrived": False, "pose": None}}),
            ("timed_out", ErrorCode.TIMEOUT, {"recoverability": "manual_review"}),
            ("cancelled", ErrorCode.CANCELLED, {}),
            ("unknown", ErrorCode.CANCEL_UNCONFIRMED, {"recoverability": "manual_review"}),
            ("unknown", ErrorCode.EXECUTION_UNKNOWN, {"recoverability": "manual_review"}),
        ):
            with self.subTest(status=status, error_code=code):
                value = result_for(self.navigate, status, code, **fields)
                self.assertEqual(self.registry.validate_result(value, self.navigate), value)

    def test_uncertain_and_cancelled_are_not_retriable_actions(self):
        for value in (
            result_for(self.navigate, "failed", ErrorCode.TIMEOUT),
            result_for(self.navigate, "timed_out", ErrorCode.TIMEOUT),
            result_for(self.navigate, "timed_out", ErrorCode.TIMEOUT,
                       state_consistency="consistent", recoverability="manual_review"),
            result_for(self.navigate, "timed_out", ErrorCode.TIMEOUT,
                       recoverability="manual_review", data={"arrived": False, "pose": None}),
            result_for(self.pick, "failed", ErrorCode.SLIP,
                       state_consistency="consistent", recoverability="read_only_retry"),
            result_for(self.navigate, "cancelled", ErrorCode.CANCELLED,
                       state_consistency="consistent", recoverability="read_only_retry"),
            result_for(self.navigate, "failed", ErrorCode.NOT_FOUND),
        ):
            corresponding = self.pick if value["skill"] == "pick_object" else self.navigate
            self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_result, value, corresponding)

    def test_only_confirmed_read_failure_may_offer_read_only_retry(self):
        find = request("find_object", object_name="toy")
        value = result_for(find, "failed", ErrorCode.NOT_FOUND,
                           state_consistency="consistent", recoverability="read_only_retry")
        self.assertEqual(self.registry.validate_result(value, find), value)
        value["state_consistency"] = "unverified"
        self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_result, value, find)

    def test_find_success_requires_pose_id_and_sufficient_confidence(self):
        find = request("find_object", object_name="toy")
        completed = result_for(
            find, "completed", ErrorCode.OK, state_consistency="unverified",
            evidence=[{"source": "mock", "reference": "detection-1", "observed_at": OBSERVED}],
            data={"found": True, "object_id": "toy-1", "pose_3d": pose(), "confidence": 0.80},
        )
        self.assertEqual(self.registry.validate_result(completed, find), completed)
        for field in ("object_id", "pose_3d", "confidence"):
            value = {**completed, "data": {**completed["data"], field: None}}
            self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_result, value, find)
        below = {**completed, "data": {**completed["data"], "confidence": 0.79}}
        self.assert_code(ErrorCode.LOW_CONFIDENCE, self.registry.validate_result, below, find)

    def test_result_success_checks_correlation_and_evidence(self):
        completed = result_for(
            self.navigate, "completed", ErrorCode.OK, state_consistency="unverified",
            evidence=[{"source": "mock", "reference": "nav-1", "observed_at": OBSERVED}],
            data={"arrived": True, "pose": pose()},
        )
        self.assertEqual(self.registry.validate_result(completed, self.navigate), completed)
        for change in (
            {"request_id": "other-request"},
            {"task_id": "other-task"},
            {"step_id": "other-step"},
            {"timestamp": "2026-11-29T05:59:00Z"},
            {"evidence": []},
            {"evidence": [{"source": "mock", "reference": "nav-1", "observed_at": "2026-11-29T06:01:00Z"}]},
            {"data": {"arrived": False, "pose": pose()}},
            {"data": {"arrived": True, "pose": None}},
            {"state_consistency": "conflicting"},
        ):
            self.assert_code(ErrorCode.INVALID_ARGUMENT, self.registry.validate_result,
                             {**completed, **change}, self.navigate)

    def test_trace_event_shape(self):
        event = {
            "schema_version": "1.0", "task_id": "task-1", "step_id": "step-1",
            "request_id": "request-1", "timestamp": OBSERVED, "phase": "Preflight",
            "status": "rejected", "error_code": "ESTOP_ACTIVE",
            "state_consistency": "consistent", "evidence": [],
        }
        validate_shape("TraceEvent", event)
        self.assert_code(ErrorCode.INVALID_ARGUMENT, validate_shape, "TraceEvent",
                         {**event, "phase": "MotorControl"})

    def test_schema_snapshot_matches_source(self):
        snapshot = json.loads((ROOT / "docs" / "skill_contract.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(snapshot, build_schema())

    def test_every_documented_json_request_and_result_is_valid(self):
        docs = (ROOT / "docs" / "SKILL_CONTRACT.md").read_text(encoding="utf-8")
        examples = [json.loads(example) for example in re.findall(r"^```json\n(.*?)\n```$", docs, re.M | re.S)]
        self.assertEqual(len(examples), len(ALL_SKILLS))
        self.assertEqual({example["request"]["skill"] for example in examples}, ALL_SKILLS)
        for example in examples:
            value, reported = example["request"], example["result"]
            with self.subTest(skill=value["skill"]):
                context = self.context
                if value["skill"] == "place_object":
                    context = replace(context, state=state(zone="study", gripper="holding", holding="toy-1"))
                self.registry.validate_request(value, context)
                self.registry.validate_result(reported, value)

    def test_documented_error_codes_cover_every_wire_code(self):
        docs = (ROOT / "docs" / "SKILL_CONTRACT.md").read_text(encoding="utf-8")
        documented = set(re.findall(r"^\| .(OK|[A-Z][A-Z_]+). \|", docs, re.M))
        self.assertEqual(documented, {code.value for code in ErrorCode})


if __name__ == "__main__":
    unittest.main()
