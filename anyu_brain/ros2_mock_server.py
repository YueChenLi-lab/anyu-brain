"""Run only the P08 mock Action and Service server in the isolated Jazzy graph."""

import argparse
import json
from threading import Event

from .ros2_mock_endpoint import MockEndpoint, WireFault
from .ros2_native import open_mock_server
from .ros2_protocol import mock_namespace


def main() -> int:
    parser = argparse.ArgumentParser(description="P08 Mock-only ROS 2 server")
    parser.add_argument("--mock-id", required=True)
    parser.add_argument("--fault", choices=WireFault, type=WireFault, default=WireFault.NONE)
    args = parser.parse_args()
    try:
        endpoint = MockEndpoint(args.mock_id, args.fault)
        with open_mock_server(endpoint):
            print(json.dumps({"mode": "ros2_mock", "namespace": mock_namespace(args.mock_id),
                              "fault": args.fault}), flush=True)
            Event().wait()
    except KeyboardInterrupt:
        return 0
    except (ImportError, OSError, RuntimeError, LookupError, ValueError) as error:
        print(json.dumps({"status": "unavailable", "type": type(error).__name__, "detail": str(error)}))
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
