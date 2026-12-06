#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Stdio JSON-RPC 2.0 MCP server for Autodesk Maya.

Pure Python standard library implementation with zero stdout pollution:
all protocol frames are written as single-line UTF-8 JSON-RPC 2.0 messages
directly to the underlying stdout byte stream, while ``sys.stdout`` is
redirected to ``sys.stderr`` for the lifetime of the server process.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import traceback
from typing import Any

_PACKAGE_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

# Keep binary stdio streams for MCP framing and redirect print() to stderr.
_RAW_IN = getattr(sys.stdin, "buffer", sys.stdin)
_RAW_OUT = getattr(sys.stdout, "buffer", sys.stdout)
sys.stdout = sys.stderr

from maya_agent import __version__, client, config, launcher, protocol  # noqa: E402
from maya_agent.client import MayaExecError, ServerNotRunning  # noqa: E402

_SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _build_instructions() -> str:
    return (
        "Maya Agent controls Autodesk Maya over a local HTTP bridge (default 127.0.0.1:45719).\n"
        "- First-time setup: Before launching Maya for the first time, call maya_config with no arguments. "
        "If initialized is false, list installed_versions and ask the user which Maya version to use as the default "
        "(recommend the newest version, or 'auto' to always track the latest), then persist it via maya_config(maya_version=...).\n"
        "- Connect an already-open Maya: When the user asks how to let you control an open Maya session, "
        "reply directly with this snippet to run in Maya's Script Editor (Python tab):\n"
        "```python\n"
        "import sys\n"
        f'maya_agent_dir = r"{_PACKAGE_ROOT}"\n'
        "if maya_agent_dir not in sys.path:\n"
        "    sys.path.insert(0, maya_agent_dir)\n"
        "from maya_agent import agent_server\n"
        "agent_server()  # optional: agent_server(port=45720)\n"
        "```\n"
        "- Do not read or inspect maya-agent internal source files during Maya tasks; use the MCP tools directly "
        "and diagnose errors from the returned error, maya_traceback, and logs.\n"
        "- Check maya_status before maya_start. maya_start(gui=true) cleanly upgrades a running headless instance; "
        "pass version (e.g. '2024') for a one-off launch in a specific Maya version.\n"
        "- Save modified Maya scenes as .ma (mayaAscii) unless the user explicitly asks for .mb.\n"
        "- maya_capture_viewport returns file path metadata only by default (return_image=false); "
        "pass return_image=true only when inline image inspection is needed."
    )


class _UnknownToolError(Exception):
    pass


TOOLS: list[dict[str, Any]] = [
    {
        "name": "maya_config",
        "description": (
            "Inspect all locally installed Autodesk Maya versions and current maya-agent "
            "defaults (reports initialized=false until a default version is chosen), or "
            "persist the default Maya version ('auto' for latest, or a specific year like "
            "'2024') and port in config.json. On first use when initialized is false, call "
            "with no arguments and ask the user which installed Maya version to set as default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "maya_version": {
                    "type": "string",
                    "description": (
                        "Default Maya version to save (e.g. '2024', '2027', or 'auto' "
                        "to always pick the newest installed Maya). Omit to only inspect."
                    ),
                },
                "port": {
                    "type": "integer",
                    "description": "Default TCP port to save in config.json (1-65535).",
                },
                "sync_mcp_config": {
                    "type": "boolean",
                    "description": "Also update mcp_config.json to launch with the selected version's mayapy.exe (default true).",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_status",
        "description": (
            "Check whether the Maya agent server is running, and return port, "
            "mode (gui/headless), busy state, Maya version, and PID."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port": {
                    "type": "integer",
                    "description": "TCP port of agent_server (default from config.json, 45719).",
                },
                "timeout": {
                    "type": "number",
                    "description": "HTTP status check timeout in seconds (default 3.0).",
                    "default": 3.0,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_start",
        "description": (
            "Launch Autodesk Maya + agent_server (headless mayapy.exe by default, or "
            "interactive GUI maya.exe on WinSta0\\Default when gui=true). Reuses an "
            "already-running compatible server; switching from headless to GUI shuts down "
            "the headless instance cleanly before launching GUI Maya."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "gui": {
                    "type": "boolean",
                    "description": "Launch interactive GUI Maya (maya.exe) instead of headless mayapy.",
                    "default": False,
                },
                "port": {
                    "type": "integer",
                    "description": "TCP port for agent_server (default from config.json, 45719).",
                },
                "version": {
                    "type": "string",
                    "description": "Specific Maya version year to launch (e.g. '2024', '2027'). Defaults to config.json or latest installed Maya.",
                },
                "mayapy_path": {
                    "type": "string",
                    "description": "Custom path to mayapy.exe (headless mode only).",
                },
                "maya_path": {
                    "type": "string",
                    "description": "Custom path to maya.exe (GUI mode only).",
                },
                "timeout": {
                    "type": "number",
                    "description": "Seconds to wait for server startup (default 120.0).",
                    "default": 120.0,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_shutdown",
        "description": (
            "Stop a running Maya agent_server (exits headless mayapy; in GUI mode, stops "
            "the embedded agent_server listener cleanly)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port": {
                    "type": "integer",
                    "description": "TCP port of the running Maya server (default from config.json).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_exec_code",
        "description": (
            "Execute inline Python inside the running Maya instance on the main thread "
            "with thread-lock serialization, stdout + Script Editor log capture, and "
            "atomic cmds.undoInfo wrapping in GUI mode."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "UTF-8 Python source code to execute inside Maya.",
                },
                "undo_chunk": {
                    "type": "boolean",
                    "description": "Wrap execution in one Maya undo chunk in GUI mode (default true).",
                    "default": True,
                },
                "timeout": {
                    "type": "number",
                    "description": "Execution timeout in seconds.",
                    "default": protocol.DEFAULT_TIMEOUT,
                },
                "port": {
                    "type": "integer",
                    "description": "TCP port (default from config.json).",
                },
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_exec_file",
        "description": (
            "Execute a UTF-8 Python script file inside the running Maya instance with "
            "optional sys.argv[1:] arguments, thread-lock serialization, and undo chunking."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Absolute path to the UTF-8 Python script to execute in Maya.",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional arguments passed to the script as sys.argv[1:].",
                },
                "undo_chunk": {
                    "type": "boolean",
                    "description": "Wrap execution in one Maya undo chunk in GUI mode (default true).",
                    "default": True,
                },
                "timeout": {
                    "type": "number",
                    "description": "Execution timeout in seconds.",
                    "default": protocol.DEFAULT_TIMEOUT,
                },
                "port": {
                    "type": "integer",
                    "description": "TCP port (default from config.json).",
                },
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "maya_capture_viewport",
        "description": (
            "Capture a PNG screenshot of the active Maya GUI viewport (requires GUI mode; "
            "returns a clear error in headless mayapy). Returns JSON metadata "
            "({path, width, height, frame}) by default; set return_image=true to also "
            "embed the PNG image in the response."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "output_path": {
                    "type": "string",
                    "description": "Output PNG path (defaults to a unique file under OS temp maya-agent).",
                },
                "width": {
                    "type": "integer",
                    "description": "Screenshot width in pixels (default 1280).",
                    "default": 1280,
                },
                "height": {
                    "type": "integer",
                    "description": "Screenshot height in pixels (default 720).",
                    "default": 720,
                },
                "camera": {
                    "type": "string",
                    "description": "Optional camera transform/shape name to look through.",
                },
                "frame": {
                    "type": "number",
                    "description": "Optional frame number to evaluate (defaults to current frame).",
                },
                "return_image": {
                    "type": "boolean",
                    "description": "Embed base64 PNG image in the MCP response (default false; returns file path metadata only when false).",
                    "default": False,
                },
                "port": {
                    "type": "integer",
                    "description": "TCP port (default from config.json).",
                },
                "timeout": {
                    "type": "number",
                    "description": "Capture timeout in seconds.",
                    "default": 30.0,
                },
            },
            "additionalProperties": False,
        },
    },
]


def _opt_int(val: Any) -> int | None:
    return None if val is None else int(val)


def _opt_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    return float(val)


def _text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    res: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        res["isError"] = True
    return res


def _handle_maya_config(args: dict[str, Any]) -> dict[str, Any]:
    maya_version = args.get("maya_version")
    port = _opt_int(args.get("port"))
    if maya_version is None and port is None:
        return _text_result(config.get_config_summary())
    sync_mcp = bool(args.get("sync_mcp_config", True))
    summary = config.update_config(
        maya_version=str(maya_version) if maya_version is not None else None,
        port=port,
        sync_mcp_config=sync_mcp,
    )
    return _text_result(summary)


def _handle_maya_status(args: dict[str, Any]) -> dict[str, Any]:
    port = _opt_int(args.get("port"))
    timeout = float(args.get("timeout", 3.0) if args.get("timeout") is not None else 3.0)
    info = client.status(port=port, timeout=timeout)
    return _text_result(info)


def _handle_maya_start(args: dict[str, Any]) -> dict[str, Any]:
    gui = bool(args.get("gui", False))
    port = _opt_int(args.get("port"))
    version = args.get("version")
    mayapy_path = args.get("mayapy_path")
    maya_path = args.get("maya_path")
    timeout = float(args.get("timeout", 120.0) if args.get("timeout") is not None else 120.0)
    bound_port = launcher.run_maya(
        mayapy_path=mayapy_path,
        port=port,
        timeout=timeout,
        gui=gui,
        maya_path=maya_path,
        version=str(version) if version is not None else None,
    )
    info = client.status(port=bound_port, timeout=3.0)
    info.setdefault("port", bound_port)
    info.setdefault("mode", "gui" if gui else "headless")
    return _text_result(info)


def _handle_maya_shutdown(args: dict[str, Any]) -> dict[str, Any]:
    port = _opt_int(args.get("port"))
    target_port = port if port is not None else config.get_host_port()[1]
    client.request("POST", "/shutdown", target_port, timeout=3.0)
    return _text_result({"shutdown": True, "port": target_port})


def _handle_maya_exec_code(args: dict[str, Any]) -> dict[str, Any]:
    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("'code' must be a non-empty Python string")
    undo_chunk = bool(args.get("undo_chunk", True))
    timeout = float(args.get("timeout", protocol.DEFAULT_TIMEOUT) if args.get("timeout") is not None else protocol.DEFAULT_TIMEOUT)
    port = _opt_int(args.get("port"))
    result = client.exec_code(
        port=port,
        code=code,
        timeout=timeout,
        undo_chunk=undo_chunk,
    )
    return _text_result(result)


def _handle_maya_exec_file(args: dict[str, Any]) -> dict[str, Any]:
    file_path = args.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("'file_path' must be a non-empty file path string")
    script_args = args.get("args")
    if script_args is not None and not isinstance(script_args, list):
        raise ValueError("'args' must be an array of strings")
    undo_chunk = bool(args.get("undo_chunk", True))
    timeout = float(args.get("timeout", protocol.DEFAULT_TIMEOUT) if args.get("timeout") is not None else protocol.DEFAULT_TIMEOUT)
    port = _opt_int(args.get("port"))
    result = client.exec_code(
        port=port,
        code_file=file_path,
        args=[str(a) for a in script_args] if script_args is not None else None,
        timeout=timeout,
        undo_chunk=undo_chunk,
    )
    return _text_result(result)


def _handle_maya_capture_viewport(args: dict[str, Any]) -> dict[str, Any]:
    output_path = args.get("output_path")
    width = int(args.get("width", 1280) if args.get("width") is not None else 1280)
    height = int(args.get("height", 720) if args.get("height") is not None else 720)
    camera = args.get("camera")
    frame = _opt_float(args.get("frame"))
    return_image = bool(args.get("return_image", False))
    port = _opt_int(args.get("port"))
    timeout = float(args.get("timeout", 30.0) if args.get("timeout") is not None else 30.0)

    info = client.capture_viewport(
        output_path=output_path,
        width=width,
        height=height,
        camera=camera,
        frame=frame,
        port=port,
        timeout=timeout,
    )
    img_path = info.get("path")
    if not img_path or not os.path.isfile(img_path):
        raise RuntimeError(f"Viewport capture succeeded but PNG file not found: {img_path!r}")
    if not return_image:
        return _text_result(info)
    with open(img_path, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode("ascii")
    return {
        "content": [
            {"type": "text", "text": json.dumps(info, ensure_ascii=False, indent=2)},
            {"type": "image", "data": img_b64, "mimeType": "image/png"},
        ]
    }


_TOOL_HANDLERS = {
    "maya_config": _handle_maya_config,
    "maya_status": _handle_maya_status,
    "maya_start": _handle_maya_start,
    "maya_shutdown": _handle_maya_shutdown,
    "maya_exec_code": _handle_maya_exec_code,
    "maya_exec_file": _handle_maya_exec_file,
    "maya_capture_viewport": _handle_maya_capture_viewport,
}


def _call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        raise _UnknownToolError(f"Unknown tool: {name}")
    try:
        return handler(arguments)
    except ServerNotRunning as e:
        return _text_result({"error": str(e), "error_type": "ServerNotRunning"}, is_error=True)
    except MayaExecError as e:
        return _text_result(
            {
                "error": str(e),
                "error_type": "MayaExecError",
                "stdout": e.stdout,
                "logs": e.logs,
                "maya_traceback": e.maya_traceback,
            },
            is_error=True,
        )
    except Exception as e:  # noqa: BLE001 - surface runtime failures to caller
        return _text_result(
            {
                "error": str(e),
                "error_type": type(e).__name__,
                "traceback": traceback.format_exc(),
            },
            is_error=True,
        )


def _write_message(msg: dict[str, Any]) -> None:
    line = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
    _RAW_OUT.write(line)
    _RAW_OUT.flush()


def _success(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")

    # Notifications have no "id" (and must not receive a response).
    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None
    if not isinstance(method, str):
        if req_id is None:
            return None
        return _error(req_id, -32600, "Invalid Request: missing method")

    if method == "initialize":
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto_ver = req_ver if req_ver in _SUPPORTED_PROTOCOLS else "2024-11-05"
        res = {
            "protocolVersion": proto_ver,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": "maya-agent",
                "version": __version__,
            },
            "instructions": _build_instructions(),
        }
        return _success(req_id, res) if req_id is not None else None

    if method == "ping":
        return _success(req_id, {}) if req_id is not None else None

    if method == "tools/list":
        return _success(req_id, {"tools": TOOLS}) if req_id is not None else None

    if method == "resources/list":
        return _success(req_id, {"resources": []}) if req_id is not None else None

    if method == "prompts/list":
        return _success(req_id, {"prompts": []}) if req_id is not None else None

    if method == "tools/call":
        if not isinstance(params, dict):
            return _error(req_id, -32602, "Invalid params: expected object")
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _error(req_id, -32602, "Invalid params: 'name' must be string and 'arguments' object")
        try:
            tool_res = _call_tool(name, arguments)
        except _UnknownToolError as e:
            return _error(req_id, -32602, str(e))
        return _success(req_id, tool_res) if req_id is not None else None

    if req_id is None:
        return None
    return _error(req_id, -32601, f"Method not found: {method}")


def main() -> int:
    while True:
        raw_line = _RAW_IN.readline()
        if not raw_line:
            break
        text = raw_line.decode("utf-8-sig", errors="replace").strip()
        if not text:
            continue
        try:
            req = json.loads(text)
        except json.JSONDecodeError as e:
            _write_message(_error(None, -32700, f"Parse error: {e}"))
            continue
        if not isinstance(req, dict):
            _write_message(_error(None, -32600, "Invalid Request: expected JSON object"))
            continue
        resp = _handle_request(req)
        if resp is not None:
            _write_message(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
