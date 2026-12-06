"""Shared protocol definitions for maya_agent (server + client).

Pure standard library only. Imported by BOTH runtimes (Maya's bundled Python
and the client Python), so it MUST NOT import ``maya.*`` or third-party.
"""

from __future__ import annotations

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

# Default per-request execution timeout, in seconds.
DEFAULT_TIMEOUT = 30.0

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


class BadRequest(Exception):
    """Raised when an incoming request is malformed (maps to HTTP 400)."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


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

    raw_timeout = body.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(raw_timeout, bool):
        raise BadRequest("'timeout' must be a positive number")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise BadRequest("'timeout' must be a positive number")
    if timeout <= 0:
        raise BadRequest("'timeout' must be a positive number")

    raw_undo = body.get("undo_chunk", True)
    if not isinstance(raw_undo, bool):
        raise BadRequest("'undo_chunk' must be a boolean")

    return code, filename, argv, timeout, raw_undo


def parse_capture_request(body) -> tuple[str | None, int, int, str | None, float | None, float]:
    """Validate a POST /capture_viewport body."""
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")

    output_path = body.get("output_path")
    if output_path is not None and (not isinstance(output_path, str) or not output_path.strip()):
        raise BadRequest("'output_path' must be a non-empty string or null")

    raw_w = body.get("width", 1280)
    raw_h = body.get("height", 720)
    if isinstance(raw_w, bool) or isinstance(raw_h, bool):
        raise BadRequest("'width' and 'height' must be positive integers")
    try:
        width = int(raw_w)
        height = int(raw_h)
    except (TypeError, ValueError):
        raise BadRequest("'width' and 'height' must be positive integers")
    if width <= 0 or height <= 0:
        raise BadRequest("'width' and 'height' must be positive integers")

    camera = body.get("camera")
    if camera is not None and (not isinstance(camera, str) or not camera.strip()):
        raise BadRequest("'camera' must be a non-empty string or null")

    raw_frame = body.get("frame")
    if raw_frame is None:
        frame = None
    elif isinstance(raw_frame, bool):
        raise BadRequest("'frame' must be a number or null")
    else:
        try:
            frame = float(raw_frame)
        except (TypeError, ValueError):
            raise BadRequest("'frame' must be a number or null")

    raw_timeout = body.get("timeout", DEFAULT_TIMEOUT)
    if isinstance(raw_timeout, bool):
        raise BadRequest("'timeout' must be a positive number")
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        raise BadRequest("'timeout' must be a positive number")
    if timeout <= 0:
        raise BadRequest("'timeout' must be a positive number")

    return output_path, width, height, camera, frame, timeout
