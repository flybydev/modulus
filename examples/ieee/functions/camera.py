"""
Gimbal control over gRPC, via the `grpcurl` CLI (brew install grpcurl).

Set CAMERA_GRPC_ADDR to point at a different gimbal (default 192.168.144.1:3032).
"""
import json
import os
import subprocess
from typing import Annotated, Any, Dict

from modulus.core.resources.tool import function

CAMERA_ADDR = os.environ.get("CAMERA_GRPC_ADDR", "192.168.144.1:3032")
GRPC_TIMEOUT_SECONDS = 5


def grpcurl(method: str, data: Dict[str, Any], address: str = CAMERA_ADDR) -> Any:
    """
    Call a gRPC method with grpcurl, e.g.
        grpcurl("flyby.camera.CameraControl/TakePicture", {"roll": 0, "pitch": 0, "yaw": 0})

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
    "Take a picture"
)
def take_picture(
) -> dict:
    request = {}
    response = grpcurl("flyby.camera.CameraControl/TakePicture", request)
    return {"sent": request, "response": response}
