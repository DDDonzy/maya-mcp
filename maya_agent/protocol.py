"""Shared protocol definitions for maya_agent (server + client).

Pure standard library only. Imported by BOTH runtimes (Maya's bundled Python
and the client Python), so it MUST NOT import ``maya.*`` or third-party.
"""

from __future__ import annotations

import json
import math
import os
import threading
from enum import IntEnum


class MessageType(IntEnum):
    """Maya ``MCommandMessage`` output types (values are load-bearing)."""

    HISTORY = 0
    DISPLAY = 1
    INFO = 2
    WARNING = 3
    ERROR = 4
    RESULT = 5
    STACK_TRACE = 6


# Protocol/system-level error codes (carried in non-200 responses).
ERR_BAD_REQUEST = "bad_request"
ERR_NOT_FOUND = "not_found"
ERR_METHOD = "method_not_allowed"
ERR_TIMEOUT = "timeout"
ERR_INTERNAL = "internal"
ERR_BUSY = "busy"
ERR_SESSION = "session_mismatch"
ERR_VERSION = "version_mismatch"
ERR_MODE = "wrong_mode"
ERR_UNSAVED = "unsaved_changes"
ERR_EXECUTION = "execution_error"

# Default per-request execution timeout, in seconds.
DEFAULT_TIMEOUT = 30.0

VIEW_PRESETS = (
    "front", "back", "left", "right", "top", "bottom",
    "three_quarter", "front_right", "front_left", "back_right", "back_left",
)
SHADING_MODES = ("smooth", "wireframe", "wireframe_on_shaded", "xray")
HIDE_CATEGORIES = (
    "ui", "meshes", "nurbs_surfaces", "curves", "joints",
    "ik_handles", "locators", "lights", "cameras", "deformers",
    "dynamics", "image_planes",
)
MAX_VIEWS = 6
MAX_FRAMES = 12

# MCommandMessage type int -> log level string. DISPLAY (1) is deliberately
# absent: it is aggregated into ``stdout`` instead of the leveled ``logs``.
LEVEL_NAME: dict[int, str] = {
    0: "history",
    2: "info",
    3: "warning",
    4: "error",
    5: "result",
    6: "stack",
}


class BadRequest(ValueError):
    """Raised when an incoming request is malformed (maps to HTTP 400)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def encode_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8", errors="backslashreplace"
    )


def version_error(session_id, client_version, bridge_version):
    """Both sides must run the exact same product release, independent of Maya's year."""
    if not isinstance(client_version, str) or not client_version:
        client_version = None
    if not isinstance(bridge_version, str) or not bridge_version:
        bridge_version = None
    if client_version is not None and client_version == bridge_version:
        return None
    return dict(
        error_code=ERR_VERSION, execution_state="not_started", session_id=session_id,
        client_version=client_version, bridge_version=bridge_version,
        error=("Maya MCP version mismatch (client %s, Bridge %s). Save your work, load the same "
               "release on both sides and reconnect to get a new session_id."
               % (client_version or "missing", bridge_version or "missing")),
    )


def parse_timeout(value):
    if type(value) not in (int, float) or not 0 < value <= threading.TIMEOUT_MAX - 15:
        raise BadRequest("'timeout' must be a positive finite number of seconds")
    return float(value)


def parse_port(value):
    """A registered endpoint must already have a real, nonzero port."""
    if type(value) is not int or not 1 <= value <= 65535:
        raise BadRequest("invalid TCP port")
    return value


def parse_exec_request(body) -> tuple[str, str, list[str], float, bool]:
    """Validate a POST /exec body -> ``(code, filename, argv, timeout, undo_chunk)``.

    ``filename`` and ``argv`` are required execution-context fields and must
    be a non-empty string and a list containing only strings, respectively.
    """
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")

    code = body.get("code")
    if not isinstance(code, str) or not code:
        raise BadRequest("missing or empty 'code' (non-empty string required)")

    filename = body.get("filename")
    if not isinstance(filename, str) or not filename:
        raise BadRequest("'filename' must be a non-empty string")

    argv = body.get("argv")
    if not isinstance(argv, list) or any(not isinstance(arg, str) for arg in argv):
        raise BadRequest("'argv' must be a list of strings")
    if filename == "<agent>" and argv:
        raise BadRequest("'argv' is only allowed with file code")

    timeout = parse_timeout(body.get("timeout", DEFAULT_TIMEOUT))
    if not isinstance(body.get("profile", False), bool):
        raise BadRequest("'profile' must be a boolean")
    raw_undo = body.get("undo_chunk", True)
    if not isinstance(raw_undo, bool):
        raise BadRequest("'undo_chunk' must be a boolean")

    return code, filename, argv, timeout, raw_undo


def _parse_view(item):
    if isinstance(item, str):
        name = item.strip().lower()
        if name not in VIEW_PRESETS:
            raise BadRequest("unsupported view preset %r" % item)
        return name
    if isinstance(item, list) and len(item) == 3:
        vec = []
        for coord in item:
            if type(coord) not in (int, float) or not math.isfinite(coord):
                raise BadRequest("view vector must contain 3 finite numbers")
            vec.append(float(coord))
        if vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2] <= 1e-12:
            raise BadRequest("view vector must be non-zero")
        return vec
    raise BadRequest("each view must be a preset name or a 3-number [x, y, z] vector")


def capture_grid(count):
    """Columns and rows for a validated tile count, in wire order."""
    if count <= 3:
        return [count, 1]
    if count == 4:
        return [2, 2]
    if count <= 6:
        return [3, 2]
    if count <= 9:
        return [3, 3]
    return [4, 3]


def _fmt_num(val):
    rounded = round(float(val), 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return "%g" % rounded


def capture_labels(views, frames):
    if frames:
        return ["f" + str(int(f) if float(f).is_integer() else f) for f in frames]
    if views and len(views) > 1:
        return [v if isinstance(v, str) else "[%s]" % ",".join(_fmt_num(c) for c in v) for v in views]
    return [None]


def validate_isolate(isolate, target):
    if type(isolate) is not bool:
        raise BadRequest("'isolate' must be a boolean")
    if isolate:
        if not isinstance(target, list) or not target:
            raise BadRequest("'isolate' requires a non-empty 'target' list")
        for name in target:
            if not isinstance(name, str) or not name.strip() or any(c in name for c in ".*?[]"):
                raise BadRequest("'isolate' requires literal DAG names or paths, not patterns or components")


def parse_capture_request(body) -> dict:
    """Validate a POST /capture_viewport body and return normalized options."""
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")

    output_path = body.get("output_path")
    if output_path is not None:
        if not isinstance(output_path, str) or not output_path.strip():
            raise BadRequest("'output_path' must be a non-empty string or null")
        output_path = output_path.strip()
        ext = os.path.splitext(output_path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".png"):
            raise BadRequest("'output_path' must end with .jpg, .jpeg, or .png")

    width = body.get("width", 1280)
    height = body.get("height", 720)
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise BadRequest("'width' and 'height' must be positive integers")

    camera = body.get("camera")
    if camera is not None:
        if not isinstance(camera, str) or not camera.strip():
            raise BadRequest("'camera' must be a non-empty string or null")
        camera = camera.strip()

    raw_frame = body.get("frame")
    if raw_frame is None:
        frame = None
    elif type(raw_frame) not in (int, float) or not math.isfinite(raw_frame):
        raise BadRequest("'frame' must be a number or null")
    else:
        frame = float(raw_frame)

    raw_views = body.get("views")
    views = None
    if raw_views is not None:
        if not isinstance(raw_views, list) or not 1 <= len(raw_views) <= MAX_VIEWS:
            raise BadRequest("'views' must be a list of 1 to %d items" % MAX_VIEWS)
        views = [_parse_view(item) for item in raw_views]

    raw_frames = body.get("frames")
    frames = None
    if raw_frames is not None:
        if not isinstance(raw_frames, list) or not 2 <= len(raw_frames) <= MAX_FRAMES:
            raise BadRequest("'frames' must be a list of 2 to %d frame numbers" % MAX_FRAMES)
        frames = []
        for item in raw_frames:
            if type(item) not in (int, float) or not math.isfinite(item):
                raise BadRequest("'frames' items must be finite numbers")
            frames.append(float(item))

    raw_target = body.get("target")
    target = None
    if raw_target is not None:
        if not isinstance(raw_target, list) or not raw_target:
            raise BadRequest("'target' must be a non-empty list of node names")
        target = []
        for item in raw_target:
            if not isinstance(item, str) or not item.strip():
                raise BadRequest("'target' items must be non-empty strings")
            target.append(item.strip())

    isolate = body.get("isolate", False)
    validate_isolate(isolate, target)

    raw_distance = body.get("distance")
    distance = None
    if raw_distance is not None:
        if type(raw_distance) not in (int, float) or not math.isfinite(raw_distance) or raw_distance <= 0:
            raise BadRequest("'distance' must be a positive finite number")
        distance = float(raw_distance)

    raw_shading = body.get("shading")
    shading = None
    if raw_shading is not None:
        if not isinstance(raw_shading, str) or raw_shading.strip().lower() not in SHADING_MODES:
            raise BadRequest("'shading' must be one of: %s" % ", ".join(SHADING_MODES))
        shading = raw_shading.strip().lower()

    raw_hide = body.get("hide")
    hide = None
    if raw_hide is not None:
        if not isinstance(raw_hide, list) or not raw_hide:
            raise BadRequest("'hide' must be a non-empty list of object categories")
        hide = []
        for item in raw_hide:
            if not isinstance(item, str) or item.strip().lower() not in HIDE_CATEGORIES:
                raise BadRequest("'hide' items must be one of: %s" % ", ".join(HIDE_CATEGORIES))
            cat = item.strip().lower()
            if cat not in hide:
                hide.append(cat)

    if frame is not None and frames is not None:
        raise BadRequest("specify either 'frame' or 'frames', not both")
    if camera is not None and views is not None:
        raise BadRequest("specify either 'camera' or 'views', not both")
    if frames is not None and views is not None and len(views) > 1:
        raise BadRequest("'frames' can be combined with at most one view")

    timeout = parse_timeout(body.get("timeout", DEFAULT_TIMEOUT))
    return {
        "output_path": output_path,
        "width": width,
        "height": height,
        "camera": camera,
        "frame": frame,
        "views": views,
        "frames": frames,
        "target": target,
        "isolate": isolate,
        "distance": distance,
        "shading": shading,
        "hide": hide,
        "timeout": timeout,
    }
