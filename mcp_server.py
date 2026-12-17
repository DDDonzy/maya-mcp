#!/usr/bin/env python
"""Maya MCP: one compact UTF-8 JSON-RPC frame per line on stdio."""

from __future__ import annotations

import base64
import json
import math
import os
import sys
import traceback
from pathlib import Path

_PACKAGE_ROOT = os.path.dirname(os.path.abspath(__file__))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)

_RAW_IN = getattr(sys.stdin, "buffer", sys.stdin)
_RAW_OUT = getattr(sys.stdout, "buffer", sys.stdout)
if __name__ == "__main__":
    sys.stdout = sys.stderr  # only _write_message may write to protocol stdout

from maya_agent import __version__, client, config, launcher, protocol  # noqa: E402

_SUPPORTED_PROTOCOLS = ("2025-06-18", "2024-11-05")


def _build_instructions():
    return (
        "Find live Maya Bridges with maya_session(action='list'), or ask the user to right-click the plug button "
        "when multiple windows are open. session_id identifies a Bridge, not a scene; before editing, verify the "
        "target scene/nodes in the same maya_exec call. Batch checks and work in Maya Python, print concise "
        "counts/samples, and prefer .ma when saving new files. After a timeout or cancellation, verify scene state "
        "before retrying writes. Before first launch check maya_session(action='config'); if uninitialized, ask "
        "which default version to use. To attach an already-open Maya, have the user run in Script Editor (Python):\n"
        f"import sys; sys.path.insert(0, {_PACKAGE_ROOT!r}); from maya_agent import agent_server; agent_server()"
    )


def _tool(name, description, properties, **schema):
    return {"name": name, "description": description, "inputSchema": dict(
        type="object", properties=properties, additionalProperties=False, **schema
    )}


_STRING = {"type": "string"}
_NONEMPTY = {"type": "string", "minLength": 1}
_BOOL = {"type": "boolean"}
_TIMEOUT = {"type": "number", "exclusiveMinimum": 0, "description": "Timeout in seconds."}
_TARGET = {"session_id": _NONEMPTY, "timeout": _TIMEOUT}

TOOLS = [
    _tool("maya_session",
          "Manage Maya sessions. list: find running Bridges (optional session_id). "
          "config: inspect installed Maya versions or set default ('auto' or year). "
          "start: launch Maya (mode required, returns session_id; pass version OR maya_path/mayapy_path, not both). "
          "shutdown: stop a Bridge by session_id (GUI stays open; headless exits if saved).", {
              "action": {"type": "string", "enum": ["list", "config", "start", "shutdown"]},
              **_TARGET, "mode": {"type": "string", "enum": ["gui", "headless"]},
              "version": _NONEMPTY,
              "reuse": {"type": "boolean", "description": "Start only: reuse one matching live session (may keep its scene)."},
              "maya_path": _NONEMPTY, "mayapy_path": _NONEMPTY,
              "sync_mcp_config": {"type": "boolean", "description": "Config only: update repo mcp_config.json if present, not global client config."},
          }, required=["action"]),
    _tool("maya_exec",
          "Run code or a UTF-8 file_path (not both) on Maya's main thread for scene queries or edits. "
          "GUI auto-wraps in one undo chunk—never call undoInfo(openChunk/closeChunk). "
          "args require file_path; profile adds timing metrics.", {
              **_TARGET, "code": _NONEMPTY, "file_path": _NONEMPTY,
              "args": {"type": "array", "items": _STRING}, "profile": _BOOL,
          }, required=["session_id"]),
    _tool("maya_capture_viewport",
          "Capture one GUI viewport image (JPEG default; PNG via .png output_path). "
          "Returns metadata; set return_image=true to view inline.", {
              **_TARGET,
              "output_path": {"type": "string", "minLength": 1,
                              "description": "Optional .jpg/.jpeg or .png path (overwritten on success; other extensions rejected). Defaults to a unique temp .jpg."},
              "camera": _NONEMPTY, "frame": {"type": "number"},
              "width": {"type": "integer", "minimum": 1, "default": 1280},
              "height": {"type": "integer", "minimum": 1, "default": 720},
              "return_image": _BOOL,
          }),
]


def _text_result(payload, *, is_error=False):
    try:
        text = protocol.encode_json(payload)
    except (TypeError, ValueError) as exc:
        # Encoding the response is *after* the operation. Do not invite a replay.
        text = protocol.encode_json(dict(error_code="serialization_error", error_type=type(exc).__name__,
                                         error=str(exc), execution_state="unknown" if is_error else "completed"))
        is_error = True
    result = {"content": [{"type": "text", "text": text.decode("utf-8")}]}
    if is_error:
        result["isError"] = True
    return result


def _session(action, **params):
    allowed = {
        "list": {"session_id", "timeout"},
        "config": {"version", "sync_mcp_config"},
        "start": {"mode", "version", "reuse", "maya_path", "mayapy_path", "timeout"},
        "shutdown": {"session_id", "timeout"},
    }
    if params.keys() - allowed[action]:
        raise protocol.BadRequest("unexpected arguments for " + action)
    if action == "list":
        return client.list_sessions(session_id=params.get("session_id"),
                                    timeout=params.get("timeout", protocol.DEFAULT_TIMEOUT))
    if action == "shutdown":
        return client.shutdown(params.get("session_id"), timeout=params.get("timeout", protocol.DEFAULT_TIMEOUT))
    if action == "start":
        if "mode" not in params:
            raise protocol.BadRequest("start requires mode: gui or headless")
        return launcher.run_maya(gui=params.pop("mode") == "gui", **params)
    if "version" in params:
        info = config.update_config(maya_version=params.pop("version"), **params)
    else:
        info = config.get_config_summary()
    result = {k: info[k] for k in ("initialized", "configured_version", "effective_version",
                                   "configured_mayapy_path", "configured_maya_path",
                                   "config_saved", "mcp_config_synced", "sync_error", "resolution_error")
              if info.get(k) is not None}
    result["installed_versions"] = [item["version"] for item in info["installed_versions"]]
    return result


def _exec(file_path=None, **params):
    result = client.exec_code(code_file=file_path, undo_chunk=True, **params)
    # Keep print and diagnostic samples; omit only empty envelope fields.
    data = {key: value for key, value in result.items()
            if key not in ("stdout", "logs", "error", "traceback") or value}
    if not params.get("profile"):
        data.pop("performance", None)
    return {"ok": True, **data}


def _capture(return_image=False, **params):
    info = client.capture_viewport(**params)
    path = Path(info["path"])
    result = _text_result(info)
    try:
        if not path.is_file():
            raise FileNotFoundError(str(path))
        if return_image:
            mime = "image/png" if info.get("format") == "png" or path.suffix.lower() == ".png" else "image/jpeg"
            result["content"].append({"type": "image", "mimeType": mime,
                                      "data": base64.b64encode(path.read_bytes()).decode("ascii")})
    except OSError as exc:
        raise client.MayaExecError(str(exc), error_code="image_unavailable",
                                   execution_state="completed", path=str(path)) from exc
    return result


class _UnknownToolError(Exception):
    pass


def _validate(schema, arguments):
    # Don't rely on clients to reject e.g. null IDs, string booleans or misspelled targets.
    types = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,), "array": (list,)}
    for key in schema.get("required", []):
        if key not in arguments:
            raise protocol.BadRequest("missing " + key)
    for key, value in arguments.items():
        field = schema["properties"].get(key)
        if (not field or type(value) not in types[field["type"]]
                or ("enum" in field and value not in field["enum"])
                or (isinstance(value, str) and not value.strip())
                or (field["type"] in ("integer", "number") and not math.isfinite(value))
                or ("minimum" in field and value < field["minimum"])
                or ("exclusiveMinimum" in field and value <= field["exclusiveMinimum"])):
            raise protocol.BadRequest("invalid " + key)


def _call_tool(name, arguments):
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if tool is None:
        raise _UnknownToolError("Unknown tool: %s" % name)
    try:
        _validate(tool["inputSchema"], arguments)
        if name == "maya_capture_viewport":
            return _capture(**arguments)
        handler = {"maya_session": _session, "maya_exec": _exec}[name]
        return _text_result(handler(**arguments))
    except client.MayaExecError as exc:
        return _text_result(exc.details, is_error=True)
    except Exception as exc:
        error = {"error": str(exc)[:1024], "error_type": type(exc).__name__, "execution_state": "unknown"}
        if isinstance(exc, config.ConfigError):
            error.update(error_code="config_error", execution_state="not_started")
        elif isinstance(exc, (protocol.BadRequest, FileNotFoundError)):
            error.update(error_code=protocol.ERR_BAD_REQUEST, execution_state="not_started")
        elif isinstance(exc, TimeoutError):
            error["error_code"] = protocol.ERR_TIMEOUT
        else:
            error.update(error_code=protocol.ERR_INTERNAL, traceback=traceback.format_exc()[-2048:])
        return _text_result(error, is_error=True)


def _write_message(msg):
    _RAW_OUT.write(protocol.encode_json(msg) + b"\n")
    _RAW_OUT.flush()


def _success(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _handle_request(req):
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params")
    if req_id is None:  # notifications have no response
        return None
    if not isinstance(method, str):
        return _error(req_id, -32600, "Invalid Request: missing method")
    if method == "initialize":
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        return _success(req_id, {
            "protocolVersion": req_ver if req_ver in _SUPPORTED_PROTOCOLS else _SUPPORTED_PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "maya-agent", "version": __version__},
            "instructions": _build_instructions(),
        })
    if method == "ping":
        return _success(req_id, {})
    if method == "tools/list":
        return _success(req_id, {"tools": TOOLS})
    if method in ("resources/list", "prompts/list"):
        return _success(req_id, {method.split("/")[0]: []})
    if method == "tools/call":
        if not isinstance(params, dict):
            return _error(req_id, -32602, "Invalid params: expected object")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _error(req_id, -32602, "Invalid tool name or arguments")
        try:
            return _success(req_id, _call_tool(name, arguments))
        except _UnknownToolError as exc:
            return _error(req_id, -32602, str(exc))
    return _error(req_id, -32601, "Method not found: %s" % method)


def main():
    for raw_line in _RAW_IN:
        text = raw_line.decode("utf-8-sig", errors="replace").strip()
        if not text:
            continue
        try:
            req = json.loads(text)
        except json.JSONDecodeError as exc:
            _write_message(_error(None, -32700, "Parse error: %s" % exc))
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
