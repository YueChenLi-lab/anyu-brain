"""Shared launch isolation for the two optional local ROS Mock entry points."""

import os
from contextlib import contextmanager

MOCK_RMW = "rmw_fastrtps_cpp"
_FORCED = {
    "ROS_AUTOMATIC_DISCOVERY_RANGE": "LOCALHOST",
    "RMW_IMPLEMENTATION": MOCK_RMW,
    "SKIP_DEFAULT_XML": "1",
}
_REMOVED = {
    "ROS_LOCALHOST_ONLY", "ROS_STATIC_PEERS", "ROS_DISCOVERY_SERVER", "ROS_SUPER_CLIENT", "ROS2_EASY_MODE",
    "FASTDDS_DEFAULT_PROFILES_FILE", "FASTRTPS_DEFAULT_PROFILES_FILE", "FASTDDS_ENVIRONMENT_FILE",
    "FASTDDS_BUILTIN_TRANSPORTS", "RMW_FASTRTPS_USE_QOS_FROM_XML",
}
_TOUCHED = _FORCED.keys() | _REMOVED | {"ROS_DOMAIN_ID"}


def mock_ros_environment(domain_id: int) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _REMOVED}
    return {**env, **_FORCED, "ROS_DOMAIN_ID": str(domain_id)}


@contextmanager
def scoped_mock_ros_environment(domain_id: int):
    previous = {key: os.environ.get(key) for key in _TOUCHED}
    target = mock_ros_environment(domain_id)
    try:
        for key in _TOUCHED:
            if key in target:
                os.environ[key] = target[key]
            else:
                os.environ.pop(key, None)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
