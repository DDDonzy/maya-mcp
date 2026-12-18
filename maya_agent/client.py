"""Standard-library client for local Maya Bridges. Never starts or replays work."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait as wait_futures
from http.client import HTTPException
from pathlib import Path

from . import __version__, config, protocol, registry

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


def _pid_alive(pid):
    """Return True if ``pid`` exists, False if definitely gone, or None if unknown."""
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                err = ctypes.get_last_error()
                if err == 87:  # ERROR_INVALID_PARAMETER
                    return False
                if err == 5:  # ERROR_ACCESS_DENIED
                    return True
                return None
            try:
                code = wintypes.DWORD()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return None
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None


def _is_connection_refused(exc):
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ConnectionRefusedError):
            return True
        cur = getattr(cur, "reason", None) or getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _probe(port, timeout):
    """Check only an endpoint obtained from the local registry.

    Returns ``(status, body)`` where ``status`` is ``"live"``, ``"dead"``,
    or ``"unreachable"``.
    """
    try:
        code, body = request("GET", "/health", port, timeout=timeout)
    except (OSError, HTTPException) as exc:
        return ("dead" if _is_connection_refused(exc) else "unreachable"), None
    if code == 200 and isinstance(body, dict):
        if body.get("ok") is True and isinstance(body.get("busy"), bool):
            return "live", body
        if body.get("ok") is False:
            return "dead", None
        return "unreachable", None
    return "dead", None


def _discover(session_id=None, *, launch_id=None, timeout=0.5):
    """Resolve live and unreachable records within one shared discovery budget."""
    records = []
    for record in registry.entries(session_id):
        if launch_id is not None and record.get("launch_id") != launch_id:
            continue
        if _pid_alive(record.get("pid")) is False:
            continue
        records.append(record)
    if not records:
        return [], []

    budget = max(0.001, float(timeout))
    ports = list(dict.fromkeys(record["port"] for record in records))
    checked = {}
    if len(ports) == 1:
        checked[ports[0]] = _probe(ports[0], budget)
    else:
        pool = ThreadPoolExecutor(max_workers=min(8, len(ports)))
        try:
            futures = {pool.submit(_probe, port, budget): port for port in ports}
            done, not_done = wait_futures(futures, timeout=budget)
            for future in done:
                port = futures[future]
                try:
                    checked[port] = future.result()
                except Exception:
                    checked[port] = ("unreachable", None)
            for future in not_done:
                checked[futures[future]] = ("unreachable", None)
        finally:
            pool.shutdown(wait=False)

    found = []
    unreachable = []
    keys = ("session_id", "port", "mode", "pid", "maya_version")
    for record in records:
        status, live = checked[record["port"]]
        if status == "dead":
            continue
        if status == "unreachable":
            unreachable.append(dict(session_id=record["session_id"], mode=record["mode"],
                                    version=record["maya_version"], pid=record["pid"]))
            continue
        if any(live.get(k) != record.get(k) for k in keys):
            if session_id is not None:
                raise MayaExecError("Bridge identity changed", error_code=protocol.ERR_SESSION,
                                    execution_state="not_started")
            continue
        # Keep incompatible sessions in the candidate set: dropping one could select a different window.
        route = dict(session_id=live["session_id"], mode=live["mode"],
                     version=live["maya_version"], bridge_version=live.get("server_version"),
                     busy=live["busy"], pid=live["pid"], port=live["port"])
        if route["bridge_version"] == __version__ and isinstance(live.get("scene"), dict):
            route["scene"] = live["scene"]
        found.append(route)
    return found, unreachable


def _routes(session_id=None, *, launch_id=None, timeout=0.5):
    """Resolve live transport records; never select a target by address alone."""
    found, _ = _discover(session_id, launch_id=launch_id, timeout=timeout)
    return found


def _session_info(route):
    info = {key: route[key] for key in ("session_id", "mode", "version", "bridge_version", "busy", "pid")}
    mismatch = protocol.version_error(route["session_id"], __version__, route["bridge_version"])
    if mismatch:
        info.update(mismatch)
    elif isinstance(route.get("scene"), dict):
        info["scene"] = route["scene"]
    return info


def _require_version(target):
    mismatch = protocol.version_error(target["session_id"], __version__, target.get("bridge_version"))
    if mismatch:
        raise MayaExecError(**mismatch)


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


def _target(session_id, *, implicit_gui=False, timeout=0.5):
    matches, unreachable = _discover(session_id, timeout=timeout)
    if session_id is not None:
        if not matches and unreachable:
            raise MayaExecError("Bridge did not respond during discovery",
                                session_id=session_id, error_code="session_unreachable",
                                execution_state="not_started")
        return single_session(matches)

    if implicit_gui:
        gui_sessions = [item for item in matches if item["mode"] == "gui"]
        gui_unreachable = [item for item in unreachable if item["mode"] == "gui"]
        if matches and not gui_sessions and not gui_unreachable:
            raise MayaExecError("Specify session_id to capture a headless Maya scene", error_code=protocol.ERR_MODE,
                                execution_state="not_started")
        matches, unreachable = gui_sessions, gui_unreachable

    if unreachable:
        choices = [{k: item[k] for k in ("session_id", "mode", "version")} for item in matches]
        unknown = [{k: item[k] for k in ("session_id", "mode", "version")} for item in unreachable]
        raise MayaExecError("discovery incomplete; specify session_id",
                            error_code="ambiguous_session", execution_state="not_started",
                            incomplete=True, candidates=choices, unreachable=unknown)
    return single_session(matches)


def _post(target, path, data):
    """Never fall back to port-only requests or retry uncertain mutations."""
    _require_version(target)
    payload = dict(data, session_id=target["session_id"], client_version=__version__)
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


def list_sessions(session_id=None, *, timeout=protocol.DEFAULT_TIMEOUT):
    """Discover live Bridge summaries or inspect one target without touching Maya's scene."""
    timeout = protocol.parse_timeout(timeout)
    probe_timeout = min(0.5, timeout)
    if session_id is None:
        live, unreachable = _discover(timeout=probe_timeout)
        result = {"sessions": [_session_info(route) for route in live]}
        if unreachable:
            result["incomplete"] = True
            result["unreachable_count"] = len(unreachable)
            result["unreachable"] = unreachable
        return result
    return _session_info(_target(session_id, timeout=probe_timeout))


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
        try:
            code = file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise protocol.BadRequest("code file must be valid UTF-8: %s (%s)" % (file, exc)) from exc
    data = dict(code=code, filename=filename, argv=list(args or []),
                timeout=timeout, undo_chunk=undo_chunk, profile=profile)
    protocol.parse_exec_request(data)
    target = _target(session_id)
    result = _post(target, "/exec", data)
    # Keep the original Python client contract. MCP omits empty fields.
    result["session_id"] = target["session_id"]
    result.setdefault("stdout", "")
    result.setdefault("logs", [])
    result.setdefault("error", None)
    return result


def capture_viewport(output_path=None, *, width=1280, height=720, camera=None, frame=None,
                     views=None, frames=None, target=None, isolate=False, distance=None, shading=None,
                     hide=None, session_id=None, timeout=protocol.DEFAULT_TIMEOUT):
    """Capture the specified Bridge, or the unique GUI if no ID was given."""
    data = dict(output_path=str(output_path) if isinstance(output_path, Path) else output_path,
                width=width, height=height, camera=camera, frame=frame, timeout=timeout)
    if isolate is not False:
        data["isolate"] = isolate
    for key, value in (("views", views), ("frames", frames), ("target", target),
                       ("distance", distance), ("shading", shading), ("hide", hide)):
        if value is not None:
            data[key] = value
    opts = protocol.parse_capture_request(data)
    if output_path is not None:
        data["output_path"] = str(Path(output_path).absolute())
    route = _target(session_id, implicit_gui=True)
    result = _post(route, "/capture_viewport", data)
    if isolate and result.get("isolate") is not True:
        raise MayaExecError("Bridge did not confirm isolation; refusing the image",
                            error_code="isolation_unconfirmed", execution_state="completed")
    labels = protocol.capture_labels(opts["views"], opts["frames"])
    if len(labels) > 1:
        expected = dict(grid=protocol.capture_grid(len(labels)), tiles=labels)
        if opts["frames"]:
            expected["frames"] = opts["frames"]
        else:
            expected["views"] = opts["views"]
            if opts["frame"] is not None:
                expected["frame"] = opts["frame"]
        mismatched = [key for key, value in expected.items() if result.get(key) != value]
        if mismatched:
            raise MayaExecError("Bridge contact sheet mismatch: " + ", ".join(mismatched),
                                error_code="invalid_response", execution_state="completed",
                                session_id=route["session_id"])
    result["session_id"] = route["session_id"]
    return result
