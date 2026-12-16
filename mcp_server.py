#!/usr/bin/env python
"""Maya MCP: one compact UTF-8 JSON-RPC frame per line on stdio."""

from __future__ import annotations

import base64
import json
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

_SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _build_instructions():
    return (
        "Use a known session_id directly; it identifies a Bridge, not a scene. Ask if ambiguous. "
        "Batch checks, work and verification in native Maya Python. Print concise findings, counts "
        "and up to 5 examples. Timeouts are in seconds. Never replay uncertain writes without verification. "
        "Save as .ma unless asked otherwise.\n"
        "Before first launch inspect maya_manage(action='config'); if uninitialized ask for a default version. "
        "Attach open Maya in Script Editor (Python):\n"
        f"import sys; sys.path.insert(0, {_PACKAGE_ROOT!r}); from maya_agent import agent_server; agent_server()"
    )


def _tool(name, description, properties, **schema):
    return {"name": name, "description": description, "inputSchema": dict(
        type="object", properties=properties, additionalProperties=False, **schema
    )}


_STRING = {"type": "string"}
_BOOL = {"type": "boolean"}
_TIMEOUT = {"type": "number", "exclusiveMinimum": 0}
_TARGET = {"session_id": _STRING, "timeout": _TIMEOUT}

TOOLS = [
    _tool("maya_context", "Discover live sessions. Include scene details only for one target.", {
        **_TARGET,
        "include": {"type": "array", "items": {"type": "string", "enum": protocol.CONTEXT_FIELDS}},
    }),
    _tool("maya_manage",
          "Config: get/set default version ('auto' or year). Start needs mode, returns session_id; "
          "new unless reuse=true and mode/version match. Shutdown needs session_id; GUI stays open.", {
              "action": {"type": "string", "enum": ["config", "start", "shutdown"]},
              **_TARGET, "mode": {"type": "string", "enum": ["gui", "headless"]},
              "version": _STRING,
              "reuse": _BOOL, "maya_path": _STRING, "mayapy_path": _STRING, "sync_mcp_config": _BOOL,
          }, required=["action"]),
    _tool("maya_exec", "Run exactly one of code or UTF-8 file_path on Maya's main thread. "
          "args only with file_path; profile adds timings and bytes.", {
              **_TARGET, "code": _STRING, "file_path": _STRING,
              "args": {"type": "array", "items": _STRING},
              "undo_chunk": {"type": "boolean", "default": True}, "profile": _BOOL,
          }),
    _tool("maya_capture_viewport", "One GUI PNG. Returns metadata; request return_image for inline viewing.", {
        **_TARGET, "output_path": _STRING, "camera": _STRING, "frame": {"type": "number"},
        "width": {"type": "integer", "default": 1280}, "height": {"type": "integer", "default": 720},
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


def _manage(action, **params):
    allowed = {
        "config": {"version", "sync_mcp_config"},
        "start": {"mode", "version", "reuse", "maya_path", "mayapy_path", "timeout"},
        "shutdown": {"session_id", "timeout"},
    }
    if params.keys() - allowed[action]:
        raise protocol.BadRequest("unexpected arguments for " + action)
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
                                   "configured_mayapy_path", "configured_maya_path", "mcp_config_synced")
              if info.get(k) is not None}
    result["installed_versions"] = [item["version"] for item in info["installed_versions"]]
    return result


def _exec(file_path=None, **params):
    result = client.exec_code(code_file=file_path, **params)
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
            result["content"].append({"type": "image", "mimeType": "image/png",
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
                or (isinstance(value, str) and not value.strip())):
            raise protocol.BadRequest("invalid " + key)


def _call_tool(name, arguments):
    tool = next((item for item in TOOLS if item["name"] == name), None)
    if tool is None:
        raise _UnknownToolError("Unknown tool: %s" % name)
    try:
        _validate(tool["inputSchema"], arguments)
        if name == "maya_capture_viewport":
            return _capture(**arguments)
        handler = {"maya_context": client.context, "maya_manage": _manage, "maya_exec": _exec}[name]
        return _text_result(handler(**arguments))
    except client.MayaExecError as exc:
        return _text_result(exc.details, is_error=True)
    except Exception as exc:
        error = {"error": str(exc)[:1024], "error_type": type(exc).__name__, "execution_state": "unknown"}
        if isinstance(exc, (protocol.BadRequest, FileNotFoundError)):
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
            "protocolVersion": req_ver if req_ver in _SUPPORTED_PROTOCOLS else "2024-11-05",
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
