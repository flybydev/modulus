"""
Gimbal control over gRPC, via the `grpcurl` CLI (brew install grpcurl).

Set GIMBAL_GRPC_ADDR to point at a different gimbal (default 192.168.144.1:3032).
"""
import json
import os
import subprocess
from typing import Annotated, Any, Dict
import time

from modulus.core.resources.tool import function

GIMBAL_ADDR = os.environ.get("GIMBAL_GRPC_ADDR", "192.168.144.1:3032")
GRPC_TIMEOUT_SECONDS = 5


def grpcurl(method: str, data: Dict[str, Any], address: str = GIMBAL_ADDR) -> Any:
    """
    Call a gRPC method with grpcurl, e.g.
        grpcurl("flyby.gimbal.GimbalControl/SetGimbalPosition", {"roll": 0, "pitch": 0, "yaw": 0})

    Returns the parsed JSON response ({} for an empty response). Raises RuntimeError if the
    call fails; when a tool raises, the agent sends the error back to the model.
    """
    cmd = [
        "grpcurl", "-plaintext",
        "-max-time", str(GRPC_TIMEOUT_SECONDS),
        "-d", json.dumps(data),
        address, method,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=GRPC_TIMEOUT_SECONDS + 5)
    except FileNotFoundError:
        raise RuntimeError("grpcurl is not installed (brew install grpcurl)")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{method} on {address} timed out")

    if result.returncode != 0:
        raise RuntimeError(f"{method} on {address} failed: {result.stderr.strip() or result.stdout.strip()}")

    output = result.stdout.strip()
    if not output:
        return {}
    try:
        return json.loads(output)
    except json.JSONDecodeError:
        return output


@function(
    "Point the camera gimbal. Sets its yaw (direction) and pitch; roll is held level at 0. "
    "Neutral is yaw=0, pitch=0, roll=0. "
    "Yaw is relative so right: 0 to 180 and left: (-0) to (-180). "
    "Pitch is relative so up: 0 to 45 and down: (-0) to (-90). "
    "Use this when asked to point in a direction. "
    "If a direction isn't given, assume neutral."
)
def set_gimbal_position(
    yaw: Annotated[float, "Direction to point the gimbal, in degrees"],
    pitch: Annotated[float, "Pitch (up/down tilt) of the gimbal, in degrees"],
) -> dict:
    request = {"roll": 0, "pitch": pitch, "yaw": yaw}
    response = grpcurl("flyby.gimbal.GimbalControl/SetGimbalPosition", request)
    time.sleep(1)
    return {"sent": request, "response": response}
