"""Jazzy-only ROS plumbing. Imports rclpy solely when opening the P08 sandbox."""

import asyncio
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Event, Lock, Thread
from xml.etree import ElementTree

from .ros2_mock_endpoint import MockEndpoint, WireFault
from .ros2_protocol import ACTION_SKILLS, STATE_SKILL, Invocation, Progress, Reply, SampleCall, SampleReply, Terminal, mock_namespace
from .ros_environment import MOCK_RMW, scoped_mock_ros_environment

DOMAIN_ID = 78
PACKAGE_VERSIONS = {"rclpy": "7.1.13", "anyu_mock_interfaces": "0.1.0"}


def check_stack() -> dict[str, str]:
    import rclpy
    from ament_index_python.packages import get_package_share_directory
    from anyu_mock_interfaces.action import RunSkill
    from anyu_mock_interfaces.srv import Observe, QueryState
    from rclpy.type_support import check_for_type_support

    if sys.platform != "linux" or os.environ.get("ROS_DISTRO") != "jazzy":
        raise RuntimeError("P08 native Mock requires a sourced Linux ROS 2 Jazzy overlay")
    versions = {}
    for package, expected in PACKAGE_VERSIONS.items():
        manifest = Path(get_package_share_directory(package)) / "package.xml"
        actual = ElementTree.parse(manifest).getroot().findtext("version")
        if actual != expected:
            raise RuntimeError(f"{package}: expected {expected}, found {actual}")
        versions[package] = actual
    for interface in (RunSkill, Observe, QueryState):
        check_for_type_support(interface)
    return versions


@contextmanager
def _node(role: str, mock_id: str):
    namespace = mock_namespace(mock_id)
    with scoped_mock_ros_environment(DOMAIN_ID):
        check_stack()
        import rclpy
        from rclpy.context import Context

        context = Context()
        rclpy.init(args=[], context=context, domain_id=DOMAIN_ID)
        try:
            if rclpy.get_rmw_implementation_identifier() != MOCK_RMW:
                raise RuntimeError("P08 Mock loaded the wrong RMW implementation")
            node = rclpy.create_node(f"p08_mock_{role}", namespace=namespace, context=context,
                                    use_global_arguments=False, enable_rosout=False, start_parameter_services=False)
            try:
                yield node
            finally:
                node.destroy_node()
        finally:
            context.try_shutdown()


@contextmanager
def _spinning(node):
    from rclpy.executors import MultiThreadedExecutor

    executor = MultiThreadedExecutor(num_threads=4, context=node.context)
    executor.add_node(node)
    thread = Thread(target=executor.spin, name="p08-ros-executor", daemon=True)
    thread.start()
    try:
        yield
    finally:
        executor.shutdown()
        thread.join()


async def _await_ros(future):
    # Stop waiting locally without calling rclpy 7.1.13 Future.cancel().
    # A local wait cancellation never proves the remote goal has stopped.
    while not future.done():
        if future.cancelled():
            raise RuntimeError("ROS future canceled before a response")
        await asyncio.sleep(0.005)
    return future.result()


async def _call_service(client, request):
    future = client.call_async(request)
    try:
        return await _await_ros(future)
    except asyncio.CancelledError:
        client.remove_pending_request(future)
        raise


def _invocation(message) -> Invocation:
    return Invocation(message.mock_id, message.execution_id, message.request_json)


def _sample_call(message) -> SampleCall:
    return SampleCall(message.mock_id, message.call_id, message.task_id, message.execution_id)


class _NativeGoal:
    def __init__(self, handle):
        self._handle = handle

    async def result(self) -> Reply:
        from action_msgs.msg import GoalStatus

        response = await _await_ros(self._handle.get_result_async())
        message = response.result
        phase = {
            GoalStatus.STATUS_SUCCEEDED: Terminal.SUCCEEDED, GoalStatus.STATUS_CANCELED: Terminal.CANCELED,
            GoalStatus.STATUS_ABORTED: Terminal.ABORTED,
        }.get(response.status, Terminal.UNKNOWN)
        return Reply(message.mock_id, message.execution_id, message.result_json, phase, message.stopped)

    async def request_cancel(self) -> bool:
        from action_msgs.srv import CancelGoal

        reply = await _await_ros(self._handle.cancel_goal_async())
        identity = bytes(self._handle.goal_id.uuid)
        return reply.return_code == CancelGoal.Response.ERROR_NONE and any(
            bytes(item.goal_id.uuid) == identity for item in reply.goals_canceling
        )


class NativeTransport:
    def __init__(self, node):
        from anyu_mock_interfaces.action import RunSkill
        from anyu_mock_interfaces.srv import Observe, QueryState
        from rclpy.action import ActionClient

        self._run_type, self._sample_type, self._query_type = RunSkill, Observe, QueryState
        self.action = ActionClient(node, RunSkill, "run_skill")
        self._sample = node.create_client(Observe, "observe")
        self._query = node.create_client(QueryState, "query_state")

    def observe_ready(self) -> bool:
        return self._sample.service_is_ready()

    def connected_skills(self) -> frozenset[str]:
        skills = ACTION_SKILLS if self.action.server_is_ready() else frozenset()
        return skills | {STATE_SKILL} if self._query.service_is_ready() else skills

    async def observe(self, call: SampleCall) -> SampleReply:
        reply = await _call_service(self._sample, self._sample_type.Request(**asdict(call)))
        return SampleReply(_sample_call(reply), reply.sent_at, reply.snapshot_json)

    async def query(self, call: Invocation) -> Reply:
        reply = await _call_service(self._query, self._query_type.Request(**asdict(call)))
        return Reply(reply.mock_id, reply.execution_id, reply.result_json, Terminal.SERVICE)

    async def start(self, call: Invocation, feedback) -> _NativeGoal | None:
        from unique_identifier_msgs.msg import UUID
        from uuid import uuid4

        identity = UUID(uuid=list(uuid4().bytes))
        loop = asyncio.get_running_loop()

        def received(packet):
            message = packet.feedback
            if bytes(packet.goal_id.uuid) == bytes(identity.uuid) and not loop.is_closed():
                loop.call_soon_threadsafe(feedback, Progress(message.mock_id, message.execution_id, message.phase))

        handle = await _await_ros(self.action.send_goal_async(
            self._run_type.Goal(**asdict(call)), goal_uuid=identity, feedback_callback=received,
        ))
        if bytes(handle.goal_id.uuid) != bytes(identity.uuid):
            raise RuntimeError("unexpected ROS action UUID")
        return _NativeGoal(handle) if handle.accepted else None


class _NativeMockServer:
    def __init__(self, node, endpoint: MockEndpoint):
        from anyu_mock_interfaces.action import RunSkill
        from anyu_mock_interfaces.srv import Observe, QueryState
        from rclpy.action import ActionServer
        from rclpy.callback_groups import ReentrantCallbackGroup

        self._endpoint = endpoint
        self._gate = Lock()
        self.started = Event()
        self._action_type = RunSkill
        group = ReentrantCallbackGroup()
        self.group = group
        self.action = ActionServer(node, RunSkill, "run_skill", execute_callback=self._execute, callback_group=group,
                                   goal_callback=self._admit, cancel_callback=self._cancel, result_timeout=10)
        self._query = node.create_service(QueryState, "query_state", self._query_state, callback_group=group)
        if endpoint.fault != WireFault.MISSING_OBSERVE:
            self._sample = node.create_service(Observe, "observe", self._observe, callback_group=group)

    def _admit(self, message):
        from rclpy.action import GoalResponse

        if not self._gate.acquire(blocking=False):
            return GoalResponse.REJECT
        try:
            if self._endpoint.admit(_invocation(message)):
                return GoalResponse.ACCEPT
        except (ValueError, RecursionError):
            pass
        self._gate.release()
        return GoalResponse.REJECT

    def _cancel(self, _request):
        from rclpy.action import CancelResponse

        return CancelResponse.REJECT if self._endpoint.fault == WireFault.CANCEL_UNCONFIRMED else CancelResponse.ACCEPT

    def _execute(self, handle):
        call = _invocation(handle.request)
        reply = self._action_type.Result(mock_id=call.mock_id, execution_id=call.execution_id)
        try:
            self.started.set()
            if self._endpoint.feedback_enabled:
                handle.publish_feedback(self._action_type.Feedback(
                    mock_id=call.mock_id, execution_id=call.execution_id, phase="running",
                ))
            deadline = time.monotonic() + self._endpoint.delay
            while time.monotonic() < deadline and not handle.is_cancel_requested:
                time.sleep(0.01)
            if handle.is_cancel_requested:
                result = self._endpoint.stopped(call)
                handle.canceled()
            else:
                result = self._endpoint.run(call)
                if result.terminal == Terminal.SUCCEEDED:
                    handle.succeed()
                else:
                    handle.abort()
            reply.result_json, reply.stopped = result.result_json, result.stopped
        except (ValueError, RecursionError):
            handle.abort()
        finally:
            self._gate.release()
        return reply

    def _query_state(self, request, response):
        response.mock_id, response.execution_id = request.mock_id, request.execution_id
        if not self._gate.acquire(blocking=False):
            return response
        try:
            response.result_json = self._endpoint.query(_invocation(request)).result_json
        except (ValueError, RecursionError):
            pass
        finally:
            self._gate.release()
        return response

    def _observe(self, request, response):
        call = _sample_call(request)
        for field, value in asdict(call).items():
            setattr(response, field, value)
        try:
            reply = self._endpoint.observe(call)
            response.sent_at, response.snapshot_json = reply.sent_at, reply.snapshot_json
        except (ValueError, RecursionError):
            pass
        return response


@contextmanager
def open_transport(mock_id: str):
    with _node("client", mock_id) as node:
        transport = NativeTransport(node)
        try:
            with _spinning(node):
                yield transport
        finally:
            transport.action.destroy()


@contextmanager
def open_mock_server(endpoint: MockEndpoint):
    with _node("server", endpoint.mock_id) as node:
        server = _NativeMockServer(node, endpoint)
        try:
            with _spinning(node):
                yield server
        finally:
            server.action.destroy()
