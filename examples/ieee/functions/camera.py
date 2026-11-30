"""
Camera control over gRPC, via the `grpcurl` CLI (brew install grpcurl).

Set CAMERA_GRPC_ADDR to point at a different camera (default 192.168.144.1:3032).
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
    call fails or the device answers success=false; when a tool raises, the agent sends the
    error back to the model.
    """
    cmd = [
        "grpcurl", "-plaintext", "-emit-defaults",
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
        response = json.loads(output)
    except json.JSONDecodeError:
        return output

    # The device answered but refused or failed the command
    if isinstance(response, dict) and response.get("success") is False:
        raise RuntimeError(f"{method} failed on the device: {response.get('msg') or 'no reason given'}")
    return response


@function(
    "Take a picture"
)
def take_picture(
) -> dict:
    request = {}
    response = grpcurl("flyby.camera.CameraControl/TakePicture", request)
    return {"sent": request, "response": response}

@function(
    "Start video recording"
)
def start_video_recording(
) -> dict:
    request = {}
    response = grpcurl("flyby.camera.CameraControl/StartVideoRecording", request)
    return {"sent": request, "response": response,
            "note": "Recording continues until stop_video_recording is called."}

@function(
    "Stop video recording"
)
def stop_video_recording(
) -> dict:
    request = {}
    response = grpcurl("flyby.camera.CameraControl/StopVideoRecording", request)
    return {"sent": request, "response": response}
