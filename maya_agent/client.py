"""Standard-library client for local Maya Bridges. Never starts or replays work."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

from . import config, protocol, registry

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class MayaExecError(RuntimeError):
    """Bridge error with one lossless payload shared by MCP and the CLI."""

    def __init__(self, error, traceback=None, logs=None, stdout=None, *,
                 error_code="http_error", execution_state="unknown",
                 error_type=None, http_status=None, **details):
        super().__init__(error)
        self.maya_traceback = traceback
        self.logs = logs or []
        self.stdout = stdout or ""
        self.error_code = error_code
        self.http_status = http_status
        self.execution_state = execution_state
        self.details = dict(details, error=str(error), error_type=error_type or type(self).__name__,
                            error_code=error_code, execution_state=execution_state)
        if http_status is not None:
            self.details["http_status"] = http_status
        if traceback:
            self.details["traceback"] = traceback
        if logs:
            self.details["logs"] = logs
        if stdout:
            self.details["stdout"] = stdout


class ServerNotRunning(MayaExecError):
    def __init__(self, error):
        super().__init__(error, error_code="session_not_found", execution_state="not_started")


def request(method, path, port, payload=None, timeout=15.0):
    """Return (HTTP status, JSON) even on non-2xx replies."""
    url = "http://%s:%s%s" % (config.DEFAULT_HOST, protocol.parse_port(port), path)
    data = protocol.encode_json(payload) if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        try:
            response = _OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.loads(response.read().decode("utf-8"))
    except (OSError, HTTPException, ValueError) as exc:
        raise ConnectionError("Bridge on port %s: %s" % (port, exc)) from exc


def _probe(port, timeout):
    """Check only an endpoint obtained from the local registry."""
    try:
        code, body = request("GET", "/health", port, timeout=timeout)
        if code == 200 and isinstance(body, dict) and body.get("ok") is True and "server_version" in body:
            return body
    except (OSError, HTTPException):
        pass
    return None


def _routes(session_id=None, *, launch_id=None, timeout=0.5):
    """Resolve live transport records; never select a target by address alone."""
    found = []
    checked = {}
    for record in registry.entries(session_id):
        if launch_id is not None and record.get("launch_id") != launch_id:
            continue
        # Multiple stale registrations can refer to the same reused port.
        port = record["port"]
        if port not in checked:
            checked[port] = _probe(port, timeout)
        live = checked[port]
        if not live or not isinstance(live.get("busy"), bool):
            continue
        keys = ("session_id", "port", "mode", "pid", "maya_version")
        if any(live.get(k) != record.get(k) for k in keys):
            if session_id is not None:
                raise MayaExecError("Bridge identity changed", error_code=protocol.ERR_SESSION,
                                    execution_state="not_started")
            continue
        found.append(dict(session_id=live["session_id"], mode=live["mode"],
                          version=live["maya_version"], busy=live["busy"],
                          pid=live["pid"], port=live["port"]))
    return found


def _session_info(route):
    return {key: route[key] for key in ("session_id", "mode", "version", "busy", "pid")}


def sessions(session_id=None, *, launch_id=None, timeout=0.5):
    """Return verified session summaries without exposing transport details."""
    routes = _routes(session_id, launch_id=launch_id, timeout=timeout)
    return [_session_info(route) for route in routes]


def single_session(candidates):
    if not candidates:
        raise ServerNotRunning("no matching live Bridge")
    if len(candidates) > 1:
        choices = [{k: item[k] for k in ("session_id", "mode", "version")} for item in candidates]
        raise MayaExecError("specify session_id", error_code="ambiguous_session",
                            execution_state="not_started", candidates=choices)
    return candidates[0]


def _target(session_id, *, gui=False, timeout=0.5):
    matches = _routes(session_id, timeout=timeout)
    if gui:
        gui_sessions = [item for item in matches if item["mode"] == "gui"]
        if matches and not gui_sessions:
            raise MayaExecError("capture requires GUI Maya", error_code=protocol.ERR_MODE,
                                execution_state="not_started")
        matches = gui_sessions
    return single_session(matches)


def _post(target, path, data):
    """Never fall back to port-only requests or retry uncertain mutations."""
    payload = dict(data, session_id=target["session_id"])
    try:
        code, body = request("POST", path, target["port"], payload, timeout=data["timeout"] + 15)
    except (OSError, HTTPException) as exc:
        raise MayaExecError("Bridge request failed", session_id=target["session_id"],
                            error_type=type(exc.__cause__ or exc).__name__,
                            error_code="connection_error", execution_state="unknown") from exc
    if not isinstance(body, dict):
        raise MayaExecError("invalid Bridge reply", http_status=code)
    result = dict(body)
    ok = result.pop("ok", False)
    if not data.get("profile"):
        result.pop("performance", None)
    status_ok = code == 200 or (path == "/shutdown" and code == 202)
    if not status_ok or ok is not True or result.get("error"):
        message = result.pop("error", None) or "Bridge request failed (HTTP %s)" % code
        result["http_status"] = code
        raise MayaExecError(message, **result)
    return result


def context(session_id=None, *, include=None, timeout=protocol.DEFAULT_TIMEOUT):
    """Discover summaries by default. Only explicitly requested fields touch Maya."""
    include = protocol.parse_include([] if include is None else include)
    timeout = protocol.parse_timeout(timeout)
    if not include and session_id is None:
        return {"sessions": sessions(timeout=min(0.5, timeout))}
    target = _target(session_id, timeout=min(0.5, timeout))
    result = _session_info(target)
    if include:
        details = _post(target, "/context", dict(include=include, timeout=timeout))
        result.update({key: details[key] for key in include if key in details})
    return result


def shutdown(session_id, *, timeout=protocol.DEFAULT_TIMEOUT):
    if not session_id:
        raise protocol.BadRequest("shutdown requires session_id")
    timeout = protocol.parse_timeout(timeout)
    target = _target(session_id)
    result = _post(target, "/shutdown", dict(timeout=timeout))
    if result.get("session_id") != session_id or result.get("status") not in ("accepted", "stopped"):
        raise MayaExecError("unconfirmed shutdown response", error_code="invalid_response")
    return result


def exec_code(*, code_file=None, code=None, session_id=None,
              timeout=protocol.DEFAULT_TIMEOUT, args=None, undo_chunk=True, profile=False):
    """Execute inline Python or a UTF-8 file in the selected live Bridge."""
    if (code_file is None) == (code is None):
        raise protocol.BadRequest("provide exactly one of code or file_path")
    if code is not None and args is not None:
        raise protocol.BadRequest("args require file_path")
    if args is not None and not isinstance(args, (list, tuple)):
        raise protocol.BadRequest("args must be a list of strings")
    filename = "<agent>"
    if code_file is not None:
        file = Path(code_file).resolve()
        if not file.is_file():
            raise FileNotFoundError("code file not found: %s" % file)
        filename = str(file)
        code = file.read_text(encoding="utf-8")
    data = dict(code=code, filename=filename, argv=list(args or []),
                timeout=timeout, undo_chunk=undo_chunk, profile=profile)
    protocol.parse_exec_request(data)
    result = _post(_target(session_id), "/exec", data)
    # Keep the original Python client contract. MCP omits empty fields.
    result.setdefault("stdout", "")
    result.setdefault("logs", [])
    result.setdefault("error", None)
    return result


def capture_viewport(output_path=None, *, width=1280, height=720, camera=None, frame=None,
                     session_id=None, timeout=protocol.DEFAULT_TIMEOUT):
    """One dedicated GUI capture; never replay a failed POST through /exec."""
    data = dict(output_path=str(output_path) if isinstance(output_path, Path) else output_path,
                width=width, height=height, camera=camera, frame=frame, timeout=timeout)
    protocol.parse_capture_request(data)
    if output_path is not None:
        data["output_path"] = str(Path(output_path).absolute())
    return _post(_target(session_id, gui=True), "/capture_viewport", data)
