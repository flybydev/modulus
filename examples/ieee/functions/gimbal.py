"""
Gimbal control over gRPC, via the `grpcurl` CLI (brew install grpcurl).

Set GIMBAL_GRPC_ADDR to point at a different gimbal (default 192.168.144.1:3032).
"""
import json
import os
import subprocess
from typing import Annotated, Any, Dict, Literal, Optional
import time

from modulus.core.resources.tool import function

GIMBAL_ADDR = os.environ.get("GIMBAL_GRPC_ADDR", "192.168.144.1:3032")
CAMERA_ADDR = os.environ.get("CAMERA_GRPC_ADDR", "192.168.144.1:3032")  # to check if a sweep is being recorded
GRPC_TIMEOUT_SECONDS = 5


def grpcurl(method: str, data: Dict[str, Any], address: str = GIMBAL_ADDR) -> Any:
    """
    Call a gRPC method with grpcurl, e.g.
        grpcurl("flyby.gimbal.GimbalControl/SetGimbalPosition", {"roll": 0, "pitch": 0, "yaw": 0})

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


# Gimbal limits, used to explain why a move came up short
PITCH_MIN, PITCH_MAX = -90, 45
YAW_MIN, YAW_MAX = -180, 180


def _attitude() -> Optional[Dict[str, float]]:
    """Current gimbal angles in degrees, or None if they can't be read (a move shouldn't fail over it)."""
    try:
        response = grpcurl("flyby.gimbal.GimbalControl/GetGimbalAttitude", {})
        return {axis: round(response[axis], 1) for axis in ("yaw", "pitch", "roll")}
    except Exception:
        return None


def _settled_attitude(timeout: float = 4.0, interval: float = 0.3) -> Optional[Dict[str, float]]:
    """Wait until the gimbal stops moving (two readings within 0.5 degrees), then return its angles."""
    deadline = time.monotonic() + timeout
    last = _attitude()
    while last is not None and time.monotonic() < deadline:
        time.sleep(interval)
        current = _attitude()
        if current is None:
            return last
        if all(abs(current[a] - last[a]) < 0.5 for a in ("yaw", "pitch")):
            return current
        last = current
    return last


def _movement_report(before, after, expected: Dict[str, float]) -> dict:
    """
    Before/after angles and how far each axis moved. `expected` is how far each moving axis was
    asked to go (signed degrees). Adds a note when an axis stopped well short, e.g. at a limit.
    """
    if before is None or after is None:
        return {"note": "Couldn't read the gimbal's angles, so the movement wasn't confirmed."}

    moved = {a: round(after[a] - before[a], 1) for a in ("yaw", "pitch")}
    report = {"before": before, "after": after, "moved": moved}

    limits = {"pitch": (PITCH_MIN, PITCH_MAX), "yaw": (YAW_MIN, YAW_MAX)}
    notes = []
    for axis, want in expected.items():
        if abs(want) < 2 or abs(moved[axis]) >= 0.75 * abs(want):
            continue  # nothing much asked for, or it got (close to) there
        limit = min(limits[axis], key=lambda lim: abs(after[axis] - lim))
        if abs(after[axis] - limit) < 5:
            notes.append(f"{axis} stopped at its limit ({after[axis]} deg) after moving {moved[axis]} deg "
                         f"of the ~{round(want)} deg asked for")
        elif abs(moved[axis]) < 0.25 * abs(want):
            notes.append(f"{axis} barely moved ({moved[axis]} deg of the ~{round(want)} deg asked for); "
                         "the gimbal may be blocked or not accepting commands")
    if notes:
        report["note"] = "; ".join(notes) + "."
    return report


@function(
    "Read where the camera gimbal is pointing right now: yaw (direction, + right / - left), "
    f"pitch (tilt, + up / - down, range {PITCH_MIN} to {PITCH_MAX}) and roll, in degrees. "
    "Use this when asked where the camera is pointing, or before a move that depends on the current position."
)
def get_gimbal_attitude() -> dict:
    response = grpcurl("flyby.gimbal.GimbalControl/GetGimbalAttitude", {})
    return {axis: round(response[axis], 1) for axis in ("yaw", "pitch", "roll")}


@function(
    "Point the camera gimbal. Sets its yaw (direction) and pitch; roll is held level at 0. "
    "Neutral is yaw=0, pitch=0, roll=0. "
    "Yaw is relative so right: 0 to 180 and left: (-0) to (-180). "
    f"Pitch is relative so up: 0 to {PITCH_MAX} and down: (-0) to ({PITCH_MIN}). "
    "Use this when asked to point in a direction. "
    "If a direction isn't given, assume neutral. "
    "Returns the angles before and after the move."
)
def set_gimbal_position(
    yaw: Annotated[float, "Direction to point the gimbal, in degrees; + right, - left, 0 straight ahead"] = 0,
    pitch: Annotated[float, "Pitch (up/down tilt) of the gimbal, in degrees; + up, - down, 0 level"] = 0,
) -> dict:
    before = _attitude()
    request = {"roll": 0, "pitch": pitch, "yaw": yaw}
    response = grpcurl("flyby.gimbal.GimbalControl/SetGimbalPosition", request)
    time.sleep(0.5)
    after = _settled_attitude()

    expected = {} if before is None else {"yaw": yaw - before["yaw"], "pitch": pitch - before["pitch"]}
    return {"sent": request, "response": response, **_movement_report(before, after, expected)}


# SetGimbalSpeed takes int32 speeds, roughly degrees per second (measured on the F11: 20 moves
# ~16 deg/s; higher speeds a bit less than their value because of acceleration).
# Sign matches set_gimbal_position: +yaw right, +pitch up. The tool takes directions as words
# because small models often get the sign of a speed wrong.
MAX_SPEED = 100
MAX_SWEEP_SECONDS = 30


def _set_speed(yaw: int, pitch: int) -> Any:
    return grpcurl("flyby.gimbal.GimbalControl/SetGimbalSpeed", {"roll": 0, "pitch": pitch, "yaw": yaw})


def _is_recording() -> bool:
    try:
        return bool(grpcurl("flyby.camera.CameraControl/IsRecording", {}, address=CAMERA_ADDR).get("recording"))
    except Exception:
        return False


YAW_SIGN = {"left": -1, "right": 1, "none": 0}
PITCH_SIGN = {"up": 1, "down": -1, "none": 0}


@function(
    "Sweep the camera gimbal smoothly: rotate it at a constant speed for a number of seconds, "
    "then stop it automatically. "
    "Give the direction as words: yaw is left/right, pitch is up/down; leave out an axis that shouldn't move. "
    "Use this when asked to sweep, pan, scan, tilt, or move the camera slowly or smoothly. "
    "Use set_gimbal_position instead to point at a specific angle. "
    "Returns the angles before and after the sweep; the gimbal stops early at its limits."
)
def set_gimbal_speed(
    yaw: Annotated[Literal["left", "right", "none"], "Which way to turn, or none"] = "none",
    pitch: Annotated[Literal["up", "down", "none"], "Which way to tilt, or none"] = "none",
    speed: Annotated[int, f"Speed, roughly degrees per second, 1 to {MAX_SPEED}: "
                          "10 = slow, 20 = normal, 50 = fast. Use the number the user gives, without a sign"] = 20,
    duration_seconds: Annotated[float, f"How long to move before stopping, 0.5 to {MAX_SWEEP_SECONDS}"] = 3.0,
) -> dict:
    if yaw == "none" and pitch == "none":
        raise ValueError("yaw and pitch are both none, so the gimbal wouldn't move; give a direction")

    speed = max(1, min(MAX_SPEED, abs(speed)))
    duration_seconds = max(0.5, min(MAX_SWEEP_SECONDS, duration_seconds))
    yaw_speed = YAW_SIGN[yaw] * speed
    pitch_speed = PITCH_SIGN[pitch] * speed

    sent = {"yaw": yaw, "pitch": pitch, "speed": speed, "duration_seconds": duration_seconds}
    result = {"sent": sent}
    before = _attitude()

    try:
        result["start_response"] = _set_speed(yaw_speed, pitch_speed)
        time.sleep(duration_seconds)
    finally:
        # Always stop, even if starting failed or we were interrupted mid-sweep
        result["stop_response"] = _set_speed(0, 0)

    # Speeds are only roughly degrees/second, so this is an estimate; the 75% threshold allows for it
    expected = {"yaw": yaw_speed * duration_seconds, "pitch": pitch_speed * duration_seconds}
    result.update(_movement_report(before, _settled_attitude(), expected))

    # Small models often start a recording, sweep, and forget to stop it: remind them here.
    # (Read-only: this tool never starts or stops recording itself.)
    if _is_recording():
        result["camera_recording"] = True
        result["reminder"] = ("The camera is still recording. If the user asked you to record or film this "
                              "movement, the movement is done: call stop_video_recording now. Only leave it "
                              "recording if the recording was already running before this request.")
    return result
