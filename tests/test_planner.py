import json
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch

from anyu_brain.contracts import ContractError, ErrorCode, Outcome
from anyu_brain.mock import MockBackend
from anyu_brain.mock_runtime_backend import MockRuntimeBackend
from anyu_brain.model_provider import ChatCompletionsProvider, ModelPrompt, ProviderConfig
from anyu_brain.plan_validator import build_planner_schema, default_draft
from anyu_brain.planner import DeterministicPlanner, LLMPlanner
from anyu_brain.planning_domain import MOCK_OBJECTS, Disposition, Intent, KnownObject, PlanningLimits
from anyu_brain.registry import SkillRegistry
from anyu_brain.runtime import Runtime
from anyu_brain.safety import MOCK_POLICY


ROOT = Path(__file__).resolve().parents[1]
TRANSFER = "请把客厅桌上的玩具拿到书房桌上"
TASK = "planner-test"


class ScriptedProvider:
    def __init__(self, *responses):
        self._responses = iter(responses)
        self.prompts = []

    async def complete(self, prompt):
        self.prompts.append(json.loads(prompt.data))
        reply = next(self._responses)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)


def nav_draft(target="study"):
    return {
        "schema_version": "1.0", "task_id": TASK, "disposition": "plan", "clarification": None,
        "subgoals": [{"goal_id": "travel", "kind": "navigate", "target": target, "object_ref": None}],
        "steps": [{"step_id": "nav-1", "goal_id": "travel", "skill": "navigate_to",
                   "depends_on": [], "timeout_ms": 1000, "parameters": {"target_zone": target}}],
    }


def transfer_draft():
    return default_draft(TASK, Intent("study_table", MOCK_OBJECTS[0]), MOCK_POLICY)


def replacement(draft, index, step_id):
    suffix = deepcopy(draft["steps"][index:])
    old = suffix[0]["step_id"]
    suffix[0]["step_id"] = step_id
    for step in suffix[1:]:
        step["depends_on"] = [step_id if dependency == old else dependency for dependency in step["depends_on"]]
    return {**draft, "steps": suffix}


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_chinese_instruction_dataset_and_no_offline_model_calls(self):
        items = json.loads((ROOT / "tests/fixtures/planner_zh.json").read_text(encoding="utf-8"))
        state = MockBackend().snapshot()["robot"]
        for item in items:
            with self.subTest(instruction=item["instruction"]):
                planner = DeterministicPlanner(
                    TASK, item["instruction"], objects=MOCK_OBJECTS,
                    unreachable_zones=frozenset(item.get("unreachable_zones", ())),
                )
                decision = await planner.decide(state)
                self.assertEqual((decision.disposition, decision.error_code), (item["disposition"], item["code"]))
                steps = decision.plan["steps"] if decision.plan is not None else []
                self.assertEqual([step["skill"] for step in steps], item.get("skills", []))
                self.assertEqual(planner.model_calls, 0)

    async def test_deterministic_plan_is_executed_only_by_runtime(self):
        mock = MockBackend()
        planner = DeterministicPlanner(TASK, TRANSFER, objects=MOCK_OBJECTS)
        decision = await planner.decide(mock.snapshot()["robot"])
        self.assertEqual(mock.events(), [])
        self.assertEqual(decision.plan["steps"][2]["parameters"], {"observation_step_id": "find"})
        report = await Runtime(MockRuntimeBackend(mock)).run(TASK, planner, replan=planner.replan)
        self.assertEqual((report.status, len(report.verified_steps)), (Outcome.COMPLETED, 6))
        self.assertEqual(mock.snapshot()["object_surfaces"]["toy-1"], "study_table")
        self.assertEqual(mock.snapshot()["robot"]["gripper"], "empty")

    async def test_deterministic_plan_uses_the_observed_starting_zone(self):
        state = {**MockBackend().snapshot()["robot"], "zone": "living_room"}
        plan = await DeterministicPlanner(TASK, TRANSFER, objects=MOCK_OBJECTS).propose(state)
        self.assertEqual(plan["steps"][0]["skill"], "find_object")
        self.assertEqual(plan["steps"][0]["depends_on"], [])
        self.assertEqual(len(plan["steps"]), 5)

    async def test_valid_mock_model_reply_and_registry_filtered_prompt(self):
        mock = MockBackend()
        provider = ScriptedProvider(nav_draft())
        registry = SkillRegistry()
        registry.register("navigate_to")
        planner = LLMPlanner(TASK, "去书房", provider, objects=MOCK_OBJECTS, registry=registry)
        report = await Runtime(MockRuntimeBackend(mock)).run(TASK, planner)
        self.assertEqual(report.status, Outcome.COMPLETED)
        self.assertEqual(mock.snapshot()["robot"]["zone"], "study")
        self.assertEqual(set(provider.prompts[0]["schema"]["$defs"]), {"navigate_to_step", "Identifier"})
        self.assertEqual(provider.prompts[0]["current_state"]["zone"], "charging_area")
        self.assertEqual(provider.prompts[0]["known_objects"][0]["reference"], "toy-1")
        self.assertNotIn("pose_3d", json.dumps(provider.prompts[0]))
        await planner.decide(mock.snapshot()["robot"])
        self.assertEqual(planner.model_calls, 1)

    async def test_non_task_inputs_never_reach_provider_or_dispatch(self):
        for instruction in ("你好", "把它拿到书房桌", "帮我算 1 加 1", "直接控制电机"):
            with self.subTest(instruction=instruction):
                provider = ScriptedProvider(nav_draft())
                planner = LLMPlanner(TASK, instruction, provider, objects=MOCK_OBJECTS)
                self.assertIsNone((await planner.decide()).plan)
                self.assertEqual(provider.prompts, [])
        mock = MockBackend()
        chat = LLMPlanner(TASK, "你好", ScriptedProvider(nav_draft()))
        report = await Runtime(MockRuntimeBackend(mock)).run(TASK, chat)
        self.assertEqual(report.verified_steps, ())
        self.assertTrue(all(event["diagnostic"] for event in mock.events()))

    async def test_ambiguous_object_and_unavailable_state_are_non_actions(self):
        objects = (*MOCK_OBJECTS, KnownObject("another-toy", "玩具", "study"))
        planner = DeterministicPlanner(TASK, TRANSFER, objects=objects)
        self.assertEqual((await planner.decide()).disposition, Disposition.CLARIFY)
        state = MockBackend().snapshot()["robot"]
        for observed in (None, {**state, "estop": True}, {**state, "state_consistency": "conflicting"}):
            provider = ScriptedProvider(nav_draft())
            self.assertIsNone((await LLMPlanner(TASK, "去书房", provider).decide(observed)).plan)
            self.assertEqual(provider.prompts, [])

    async def test_malformed_and_unsafe_model_replies_cannot_dispatch(self):
        def edit(draft, index=0, **changes):
            draft["steps"][index].update(changes)
            return draft

        valid = json.dumps(nav_draft())
        cases = [
            ("{", ErrorCode.INVALID_PLAN, False),
            ("```json\n" + valid + "\n```", ErrorCode.INVALID_PLAN, False),
            (valid.replace('"task_id":', '"task_id": "duplicate", "task_id":'), ErrorCode.INVALID_PLAN, False),
            (valid.replace("1000", "NaN"), ErrorCode.INVALID_PLAN, False),
            ({**nav_draft(), "task_id": "other"}, ErrorCode.INVALID_PLAN, False),
            (edit(nav_draft(), skill="move_motor"), ErrorCode.UNKNOWN_SKILL, False),
            (edit(nav_draft(), parameters={"target_zone": "study", "topic": "/cmd_vel"}), ErrorCode.INVALID_ARGUMENT, False),
            (edit(nav_draft(), parameters={"target_zone": "outside"}), ErrorCode.ZONE_NOT_ALLOWED, False),
            (edit(nav_draft(), parameters={"target_zone": "living_room"}), ErrorCode.INVALID_PLAN, False),
            (nav_draft("living_room"), ErrorCode.INVALID_PLAN, False),
            (edit(nav_draft(), goal_id="missing-goal"), ErrorCode.INVALID_PLAN, False),
            (edit(nav_draft(), depends_on=["nav-1"]), ErrorCode.INVALID_PLAN, False),
            (edit(transfer_draft(), 1, depends_on=["pick"]), ErrorCode.INVALID_PLAN, True),
            (edit(transfer_draft(), 1, parameters={"object_ref": "unknown-object"}), ErrorCode.OBJECT_NOT_ALLOWED, True),
            (edit(transfer_draft(), 2, parameters={"object_ref": "toy-2", "observation_step_id": "find"}), ErrorCode.INVALID_PLAN, True),
            (edit(transfer_draft(), 2, parameters={"object_ref": "toy-1", "pose_3d": [1, 0, 0]}), ErrorCode.INVALID_ARGUMENT, True),
            (edit(transfer_draft(), 2, parameters={"object_ref": "toy-1", "observation_step_id": "missing"}), ErrorCode.INVALID_PLAN, True),
        ]
        for reply, expected, transfer in cases:
            with self.subTest(reply=reply):
                mock = MockBackend()
                planner = LLMPlanner(TASK, TRANSFER if transfer else "去书房", ScriptedProvider(reply),
                                     objects=MOCK_OBJECTS, limits=PlanningLimits(max_repairs=0))
                report = await Runtime(MockRuntimeBackend(mock)).run(TASK, planner)
                self.assertEqual(report.error_code, expected)
                self.assertEqual(planner.latest_decision.disposition, Disposition.CLARIFY)
                self.assertTrue(all(event["diagnostic"] for event in mock.events()))

    async def test_step_limit_and_permissions_reject_the_draft(self):
        state = MockBackend().snapshot()["robot"]
        planner = LLMPlanner(TASK, TRANSFER, ScriptedProvider(transfer_draft()), objects=MOCK_OBJECTS,
                             limits=PlanningLimits(max_steps=2, max_repairs=0))
        self.assertEqual((await planner.decide(state)).error_code, ErrorCode.INVALID_PLAN)
        restricted = LLMPlanner(TASK, "去书房", ScriptedProvider(nav_draft()), permissions=frozenset({"speak"}),
                                limits=PlanningLimits(max_repairs=0))
        self.assertEqual((await restricted.decide(state)).error_code, ErrorCode.FORBIDDEN)

    async def test_structured_clarification_is_non_executable(self):
        reply = {"schema_version": "1.0", "task_id": TASK, "disposition": "clarify",
                 "subgoals": [], "steps": [], "clarification": {"reason": "target_unclear"}}
        provider = ScriptedProvider(reply)
        decision = await LLMPlanner(TASK, "去书房", provider).decide(MockBackend().snapshot()["robot"])
        self.assertEqual(decision.disposition, Disposition.CLARIFY)
        self.assertIsNone(decision.plan)
        self.assertEqual(len(provider.prompts), 1)

    async def test_repair_and_transport_failure_are_bounded_and_sanitized(self):
        state = MockBackend().snapshot()["robot"]
        provider = ScriptedProvider("PRIVATE_INVALID_REPLY", nav_draft())
        planner = LLMPlanner(TASK, "去书房", provider)
        self.assertEqual((await planner.decide(state)).disposition, Disposition.PLAN)
        self.assertEqual([item["repair_code"] for item in provider.prompts], [None, "INVALID_PLAN"])
        self.assertNotIn("PRIVATE_INVALID_REPLY", str(provider.prompts))
        self.assertEqual([record.disposition for record in planner.history], [Disposition.REJECTED, Disposition.PLAN])

        exhausted = LLMPlanner(TASK, "去书房", ScriptedProvider("{", "{", nav_draft()),
                               limits=PlanningLimits(max_calls=2, max_repairs=3))
        self.assertIsNone((await exhausted.decide(state)).plan)
        self.assertIsNone((await exhausted.decide(state)).plan)
        self.assertEqual(exhausted.model_calls, 2)
        broken = LLMPlanner(TASK, "去书房", ScriptedProvider(RuntimeError("secret-test-detail")))
        failure = await broken.decide(state)
        self.assertEqual(failure.error_code, ErrorCode.BACKEND_FAILURE)
        self.assertNotIn("secret-test-detail", repr(failure))
        self.assertEqual(broken.model_calls, 1)

    async def test_replan_uses_recent_state_and_preserves_verified_prefix(self):
        mock = MockBackend()
        draft = transfer_draft()
        provider = ScriptedProvider(draft, replacement(draft, 3, "new-study-step"))
        planner = LLMPlanner(TASK, TRANSFER, provider, objects=MOCK_OBJECTS)
        plan = await planner.propose(mock.snapshot()["robot"])
        suffix = tuple(plan["steps"][3:])
        self.assertIsNone(await planner.replan(suffix, ErrorCode.TIMEOUT, mock.snapshot()["robot"]))
        latest = {**mock.snapshot()["robot"], "zone": "living_room", "holding": "toy-1",
                  "gripper": "holding", "observed_at": "2026-11-29T06:00:01Z"}
        revised = await planner.replan(suffix, ErrorCode.PATH_BLOCKED, latest)
        self.assertEqual([item["step_id"] for item in revised], ["new-study-step", "place", "speak"])
        self.assertEqual(planner.latest_decision.plan["steps"][:3], plan["steps"][:3])
        self.assertEqual(planner.history[-1].completed_steps, ("to-living-room", "find", "pick"))
        self.assertEqual(planner.history[-1].failure_reason, ErrorCode.PATH_BLOCKED)
        prompt = provider.prompts[-1]
        self.assertEqual(prompt["failure"], {"error_code": "PATH_BLOCKED", "step_id": "to-study"})
        self.assertEqual(prompt["current_state"]["observed_at"], latest["observed_at"])
        self.assertTrue(prompt["current_state"]["holding"])
        self.assertIsNone(await planner.replan(tuple(revised), ErrorCode.PATH_BLOCKED, latest))
        self.assertEqual(planner.model_calls, 2)

    async def test_replan_rejects_prefix_replay_and_goal_changes(self):
        for move_goal in (False, True):
            mock = MockBackend()
            draft = transfer_draft()
            revised = replacement(draft, 3, "new-study-step")
            if move_goal:
                revised["subgoals"] = deepcopy(revised["subgoals"])
                revised["subgoals"][1]["target"] = "living_room_table"
            else:
                revised["steps"].insert(0, draft["steps"][0])
            planner = LLMPlanner(TASK, TRANSFER, ScriptedProvider(draft, revised), objects=MOCK_OBJECTS,
                                 limits=PlanningLimits(max_repairs=0))
            state = mock.snapshot()["robot"]
            plan = await planner.propose(state)
            self.assertIsNone(await planner.replan(tuple(plan["steps"][3:]), ErrorCode.PATH_BLOCKED, state))
            self.assertEqual(planner.latest_decision.error_code, ErrorCode.INVALID_PLAN)

    async def test_runtime_invokes_model_replan_on_confirmed_path_blocked(self):
        mock = MockBackend("path_blocked")
        draft = transfer_draft()
        provider = ScriptedProvider(draft, replacement(draft, 0, "new-source-approach"))
        planner = LLMPlanner(TASK, TRANSFER, provider, objects=MOCK_OBJECTS)
        report = await Runtime(MockRuntimeBackend(mock)).run(TASK, planner, replan=planner.replan)
        self.assertEqual((report.status, report.recoveries_used), (Outcome.COMPLETED, 1))
        self.assertIn("new-source-approach", report.verified_steps)
        self.assertNotIn("to-living-room", report.verified_steps)
        self.assertEqual(planner.model_calls, 2)

    def test_planner_schema_artifact_matches_generator(self):
        exported = json.loads((ROOT / "docs/planner.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(exported, build_planner_schema())


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    ENV = {
        "ANYU_LLM_ALLOW_NETWORK": "1", "ANYU_LLM_PROVIDER": "openai", "ANYU_LLM_MODEL": "mock-model",
        "ANYU_LLM_API_URL": "https://example.invalid/v1/chat/completions", "ANYU_LLM_API_KEY": "synthetic-test-token",
    }

    async def test_network_and_credential_checks_precede_transport(self):
        with patch("anyu_brain.model_provider.build_opener") as build:
            for variables in ({}, {**self.ENV, "ANYU_LLM_API_KEY": ""}):
                with self.assertRaises(ContractError) as error:
                    ProviderConfig.from_env(variables)
                self.assertEqual(error.exception.error_code, ErrorCode.FORBIDDEN)
            config = ProviderConfig("openai", "mock-model", self.ENV["ANYU_LLM_API_URL"], "synthetic-test-token")
            with self.assertRaises(ContractError):
                await ChatCompletionsProvider(config).complete(ModelPrompt("json", "{}"))
            build.assert_not_called()
        self.assertNotIn("synthetic-test-token", repr(config))

    async def test_http_envelope_with_stub_transport(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}],
        }).encode()
        with patch("anyu_brain.model_provider.build_opener") as build:
            build.return_value.open.return_value = response
            model = ChatCompletionsProvider(ProviderConfig.from_env(self.ENV))
            self.assertEqual(await model.complete(ModelPrompt("Return JSON", "{}")), "{}")
            request = build.return_value.open.call_args.args[0]
            payload = json.loads(request.data)
            self.assertEqual((request.get_method(), request.full_url), ("POST", self.ENV["ANYU_LLM_API_URL"]))
            self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-test-token")
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertEqual([message["role"] for message in payload["messages"]], ["developer", "user"])
            self.assertNotIn("tools", payload)
            self.assertIsNone(build.call_args.args[0].redirect_request(None, None, 302, None, None, "https://other.invalid"))

    async def test_provider_rejects_truncated_or_tool_replies(self):
        for reason, details in (("length", {}), ("stop", {"tool_calls": [{"id": "tool"}]})):
            response = MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({
                "choices": [{"finish_reason": reason, "message": {"role": "assistant", "content": "{}", **details}}],
            }).encode()
            with patch("anyu_brain.model_provider.build_opener") as build:
                build.return_value.open.return_value = response
                with self.assertRaises(ContractError) as error:
                    await ChatCompletionsProvider(ProviderConfig.from_env(self.ENV)).complete(ModelPrompt("", ""))
                self.assertEqual(error.exception.error_code, ErrorCode.INVALID_PLAN)
