"""Local Bridge. HTTP workers never run Maya commands; the host main thread does."""

from __future__ import annotations

import inspect
import json
import math
import os
import queue
import socket
import threading
import time
import traceback
from contextlib import redirect_stderr, redirect_stdout
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from runpy import run_path
from socketserver import TCPServer

from . import __version__, _bridge_listeners, config, protocol, registry, viewport
from .capture import CommandOutputCapture
from .executor import run_user_code

# Confine interrupts to active requests. The idle standalone pump stays interruptible.
_REQUEST_ERRORS = (Exception, SystemExit, KeyboardInterrupt)


class BridgeHTTPServer(ThreadingHTTPServer):
    # HTTPServer otherwise enables SO_REUSEADDR, unsafe for live Windows listeners.
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # HTTPServer resolves the hostname synchronously. This listener is loopback only.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Busy(Exception):
    pass


class DispatchTimeout(TimeoutError):
    def __init__(self, state):
        self.execution_state = state
        super().__init__("timed out before execution" if state == "not_started"
                         else "timed out during execution; verify changes before retrying")


class UnsavedChanges(Exception):
    pass


class SchedulingError(RuntimeError):
    def __init__(self, cause, state):
        self.execution_state = state
        super().__init__(str(cause))


def _error(status, code, message, state="not_started", **extra):
    if isinstance(message, _REQUEST_ERRORS):
        extra.setdefault("error_type", type(message).__name__)
        message = str(message) or type(message).__name__
    return status, dict(ok=False, error_code=code, error=str(message)[:1024],
                        execution_state=state, **extra)


def _targeted(handler):
    """Check identity on the actual operation, not only on the earlier health GET."""
    @wraps(handler)
    def checked(self, body=None):
        try:
            if not isinstance(body, dict) or not body.get("session_id"):
                raise protocol.BadRequest("session_id is required")
            if body["session_id"] != self.session_id:
                return _error(409, protocol.ERR_SESSION, "session_id does not match this Bridge")
            return handler(self, body)
        except protocol.BadRequest as exc:
            return _error(400, protocol.ERR_BAD_REQUEST, exc)
        except Busy as exc:
            return _error(503, protocol.ERR_BUSY, exc)
        except UnsavedChanges as exc:
            return _error(409, protocol.ERR_UNSAVED, exc)
        except DispatchTimeout as exc:
            return _error(504, protocol.ERR_TIMEOUT, exc, exc.execution_state)
        except _REQUEST_ERRORS as exc:
            state = exc.execution_state if isinstance(exc, SchedulingError) else "unknown"
            return _error(500, protocol.ERR_INTERNAL, exc, state, traceback=traceback.format_exc()[-4096:])
    return checked


_SCENE_EVENTS = (
    "NewSceneOpened",
    "SceneOpened",
    "SceneSaved",
    "SetModified",
    "linearUnitChanged",
    "timeUnitChanged",
    "axisAtOriginChanged",
)

_TIME_UNIT_FPS = {
    "game": 15.0, "film": 24.0, "pal": 25.0, "ntsc": 30.0,
    "show": 48.0, "palf": 50.0, "ntscf": 60.0,
    "23.976fps": 23.976, "29.97fps": 29.97, "29.97df": 29.97,
    "47.952fps": 47.952, "59.94fps": 59.94, "59.94df": 59.94,
}


def _read_fps(cmds) -> float | None:
    try:
        import maya.api.OpenMaya as om2

        unit = om2.MTime.uiUnit()
        val = om2.MTime(1.0, om2.MTime.kSeconds).asUnits(unit)
        if type(val) in (int, float) and math.isfinite(val) and val > 0:
            return round(float(val), 4)
    except Exception:
        pass
    try:
        unit_name = cmds.currentUnit(query=True, time=True)
        if isinstance(unit_name, str):
            key = unit_name.strip().lower()
            if key in _TIME_UNIT_FPS:
                return _TIME_UNIT_FPS[key]
            if key.endswith("fps"):
                val = float(key[:-3])
                if math.isfinite(val) and val > 0:
                    return round(val, 4)
    except Exception:
        pass
    return None


def _read_scene_snapshot() -> dict | None:
    """Read minimal scalar scene environment on Maya's main thread."""
    try:
        import maya.cmds as cmds

        raw_file = cmds.file(query=True, sceneName=True)
        modified = cmds.file(query=True, modified=True)
        up_axis = cmds.upAxis(query=True, axis=True)
        linear_unit = cmds.currentUnit(query=True, linear=True)
        fps = _read_fps(cmds)
    except Exception:
        return None
    if (not isinstance(modified, bool)
            or not isinstance(up_axis, str) or not up_axis
            or not isinstance(linear_unit, str) or not linear_unit
            or fps is None):
        return None
    scene_file = raw_file if isinstance(raw_file, str) and raw_file else None
    return {
        "file": scene_file,
        "modified": modified,
        "up_axis": up_axis,
        "linear_unit": linear_unit,
        "fps": fps,
    }


class MayaAgentServer:
    def __init__(self, *, dispatch=None):
        self.port = None
        self.session_id = registry.new_id()
        self._exec_lock = threading.Lock()
        self._job_queue = queue.Queue()
        self._httpd = None
        self._closing = False
        self._failed = False
        self._dispatch = dispatch
        self._scene_snapshot = None
        self._scene_callbacks = []
        if dispatch is not None:  # synchronous adapter for tests outside Maya
            if len(inspect.signature(dispatch).parameters) < 5:
                self._dispatch = lambda code, fn, argv, to, undo: dispatch(code, fn, argv, to)
            self._maya_version, self._mode, self._headless = None, "unknown", False
        else:
            import maya.cmds as cmds

            self._maya_version = cmds.about(version=True)
            self._headless = bool(cmds.about(batch=True))
            self._mode = "headless" if self._headless else "gui"

    def _identity(self):
        return dict(session_id=self.session_id, port=self.port, pid=os.getpid(),
                    mode=self._mode, maya_version=self._maya_version)

    @property
    def state(self):
        if self._failed:
            return "error"
        if self._httpd is None:
            return "stopped"
        if self._closing or self._exec_lock.locked():
            return "busy"
        return "running"

    def _changed(self):
        if self is not _active_server or self._headless or not _bridge_listeners:
            return
        # Shutdown can finish on an HTTP thread. Observers read the latest state
        # on the main thread, never a stale snapshot from an earlier session.
        try:
            if threading.current_thread() is threading.main_thread():
                _notify_listeners()
            else:
                self._schedule(_notify_listeners)
        except Exception:
            traceback.print_exc()

    def _refresh_scene_snapshot(self):
        if self._dispatch is not None:
            return
        snap = _read_scene_snapshot()
        if snap is not None:
            self._scene_snapshot = snap

    def _install_scene_watchers(self):
        if self._dispatch is not None:
            return
        self._refresh_scene_snapshot()
        if self._headless or self._scene_callbacks:
            return
        try:
            import maya.api.OpenMaya as om2
        except Exception:
            return
        callbacks = []
        on_event = lambda *_args: self._refresh_scene_snapshot()  # noqa: E731
        for event in _SCENE_EVENTS:
            try:
                cid = om2.MEventMessage.addEventCallback(event, on_event)
                if type(cid) is int:
                    callbacks.append(cid)
            except Exception:
                pass
        self._scene_callbacks = callbacks

    def _remove_scene_watchers(self):
        callbacks = self._scene_callbacks
        if not callbacks:
            return
        self._scene_callbacks = []

        def cleanup():
            try:
                import maya.api.OpenMaya as om2
            except Exception:
                return
            for cid in callbacks:
                try:
                    om2.MMessage.removeCallback(cid)
                except Exception:
                    pass

        if threading.current_thread() is threading.main_thread():
            cleanup()
        else:
            try:
                self._schedule(cleanup)
            except Exception:
                pass

    def start(self, *, launch_id=None) -> bool:
        if self._httpd is not None:
            raise RuntimeError("Bridge already running")
        # Let the OS allocate and bind in one step, including on restart.
        httpd = BridgeHTTPServer((config.DEFAULT_HOST, 0), Handler)
        self.port = httpd.server_address[1]
        self.session_id = registry.new_id()
        self._closing = False
        self._failed = False
        self._httpd = httpd
        httpd.agent = self
        self._unregister = None
        if self._dispatch is None:
            if threading.current_thread() is threading.main_thread():
                self._install_scene_watchers()
            else:
                try:
                    self._schedule(self._install_scene_watchers)
                except Exception:
                    pass
        try:
            self._unregister = registry.register(self._identity(), launch_id)
            threading.Thread(target=self._serve, args=(httpd,), daemon=True).start()
        except Exception:
            self._remove_scene_watchers()
            if self._unregister:
                self._unregister()
            httpd.server_close()
            self._httpd = None
            self.port = None
            raise
        self._changed()
        print("[maya_agent] ready session_id=%s" % self.session_id)
        return True

    def _serve(self, httpd):
        try:
            httpd.serve_forever()
        except Exception:
            # The listener has already exited. Don't call shutdown on this thread.
            self._failed = True
            self._closing = True
            with self._exec_lock:
                if self._httpd is httpd:
                    self._close_listener()
            self._changed()
            raise

    def _close_listener(self):
        self._remove_scene_watchers()
        self._httpd.server_close()
        self._unregister()
        self._httpd = None
        self.port = None

    def stop(self):
        """Close this listener only. The standalone owner handles Maya cleanup."""
        if not self._exec_lock.acquire(blocking=self._closing):
            raise Busy("cannot stop a busy Bridge")
        try:
            if self._httpd is not None:
                self._closing = True
                self._httpd.shutdown()
                self._close_listener()
        finally:
            self._exec_lock.release()
        self._changed()

    def wait_closed(self, poll=0.2):
        """Main-thread pump for the thread that called standalone.initialize()."""
        while self._httpd is not None:
            try:
                job = self._job_queue.get(timeout=poll)
            except queue.Empty:
                continue
            job()

    def _schedule(self, callback):
        if self._dispatch is not None:
            callback()
        elif self._headless:
            self._job_queue.put(callback)
        else:
            import maya.utils
            maya.utils.executeDeferred(callback)

    def _run_callable_on_main(self, schedule_fn, fn, timeout, *, profile=None, closing=False):
        if not self._exec_lock.acquire(blocking=False):
            raise Busy("Bridge is busy")
        if self._closing:
            self._exec_lock.release()
            raise Busy("Bridge is stopping")

        # Exactly one side releases admission: the waiter if still pending,
        # otherwise the main thread, even if the HTTP caller has gone away.
        guard = threading.Lock()
        done = threading.Event()
        state = "pending"
        holder = {}
        queued = time.perf_counter()
        deadline = queued + timeout

        def abandon():
            nonlocal state
            with guard:
                if state == "pending":
                    state = "cancelled"
                    self._exec_lock.release()
                    return "not_started"
                if state == "running":
                    state = "abandoned"
                    return "running"
                return None  # completion won the race

        def run():
            nonlocal state
            with guard:
                if state != "pending":
                    return
                state = "running"
            started = time.perf_counter()
            try:
                if started >= deadline:
                    raise DispatchTimeout("not_started")
                self._changed()
                holder["result"] = fn()
            except _REQUEST_ERRORS as exc:
                holder["exc"] = exc
            finally:
                if profile is not None:
                    profile["queue_ms"] = round((started - queued) * 1000, 3)
                    profile["execute_ms"] = round((time.perf_counter() - started) * 1000, 3)
                with guard:
                    if closing and state == "running" and "result" in holder:
                        self._closing = True  # no gap between the dirty check and shutdown
                    state = "done"
                    self._exec_lock.release()
                    done.set()
                self._changed()

        try:
            schedule_fn(run)
        except _REQUEST_ERRORS as exc:
            abandoned = abandon()
            if abandoned:
                raise SchedulingError(exc, abandoned) from exc
        if not done.wait(max(0, deadline - time.perf_counter())):
            timed_out = abandon()
            if timed_out:
                raise DispatchTimeout(timed_out)
        if "exc" in holder:
            raise holder["exc"]
        return holder["result"]

    @staticmethod
    def _execute_captured(code, filename, argv, *, undo_chunk, is_gui):
        with CommandOutputCapture() as capture:
            with redirect_stdout(capture), redirect_stderr(capture):
                outcome = run_user_code(code, filename, argv, undo_chunk=undo_chunk, is_gui=is_gui)
            capture.record_error(outcome)
        return capture.result(outcome)

    @_targeted
    def handle_exec(self, body):
        code, filename, argv, timeout, undo = protocol.parse_exec_request(body)
        profile = {} if body.get("profile") else None

        def execute():
            if self._dispatch is not None:
                result = self._dispatch(code, filename, argv, timeout, undo)
                result.setdefault("ok", not result.get("error"))
                return result
            try:
                return self._execute_captured(code, filename, argv, undo_chunk=undo, is_gui=not self._headless)
            finally:
                self._refresh_scene_snapshot()

        result = self._run_callable_on_main(self._schedule, execute, timeout, profile=profile)
        if profile is not None:
            start = time.perf_counter()
            try:
                profile["result_bytes"] = len(protocol.encode_json(result))
            except (ValueError, TypeError) as exc:
                return _error(500, protocol.ERR_INTERNAL, exc, "completed")
            profile["serialize_ms"] = round((time.perf_counter() - start) * 1000, 3)
            result["performance"] = profile
        return 200, result

    @_targeted
    def handle_capture_viewport(self, body):
        opts = protocol.parse_capture_request(body)
        timeout = opts.pop("timeout")
        if self._headless:
            return _error(409, protocol.ERR_MODE, "capture requires GUI Maya")

        def capture():
            if not any(opts[k] is not None for k in ("views", "frames", "target", "distance", "shading")):
                return viewport.capture_active_viewport(
                    output_path=opts["output_path"], width=opts["width"], height=opts["height"],
                    camera=opts["camera"], frame=opts["frame"],
                )
            return viewport.capture_active_viewport(**opts)

        return 200, dict(ok=True, **self._run_callable_on_main(self._schedule, capture, timeout))

    def handle_health(self):
        payload = dict(self._identity(), ok=not self._closing, server_version=__version__,
                       busy=self._exec_lock.locked())
        if self._scene_snapshot is not None:
            payload["scene"] = dict(self._scene_snapshot)
        return 200, payload

    @_targeted
    def handle_shutdown(self, body):
        timeout = protocol.parse_timeout(body.get("timeout", protocol.DEFAULT_TIMEOUT))

        def check():
            import maya.cmds as cmds
            modified = bool(cmds.file(query=True, modified=True))
            if modified and self._headless:
                raise UnsavedChanges("headless scene has unsaved changes")
            return modified

        modified = self._run_callable_on_main(self._schedule, check, timeout, closing=True)
        return 202, dict(ok=True, status="accepted", session_id=self.session_id, modified=modified,
                         scope="standalone" if self._headless else "bridge")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    routes = {"/exec": "handle_exec", "/capture_viewport": "handle_capture_viewport",
              "/shutdown": "handle_shutdown"}

    def _send(self, status, obj):
        try:
            data = protocol.encode_json(obj)
        except (TypeError, ValueError) as exc:
            status, error = _error(500, protocol.ERR_INTERNAL, exc, "completed")
            data = protocol.encode_json(error)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send(*self.server.agent.handle_health())
        elif path in self.routes:
            self._send(*_error(405, protocol.ERR_METHOD, "method not allowed"))
        else:
            self._send(*_error(404, protocol.ERR_NOT_FOUND, "not found"))

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in self.routes:
            self._send(*_error(404, protocol.ERR_NOT_FOUND, "not found"))
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(max(0, length)).decode("utf-8"))
        except ValueError:
            self._send(*_error(400, protocol.ERR_BAD_REQUEST, "invalid JSON body"))
            return
        agent = self.server.agent
        status, result = getattr(agent, self.routes[path])(body)
        try:
            self._send(status, result)
        finally:
            if path == "/shutdown" and status == 202 and result.get("ok"):
                agent.stop()

    def log_message(self, *args):
        pass


_active_server = None


def _notify_listeners():
    for callback in tuple(_bridge_listeners):
        try:
            callback()
        except Exception:
            traceback.print_exc()


def _install_gui_plugin():
    try:
        installer = Path(__file__).resolve().parents[1] / "plug-ins" / "ui_installer.py"
        run_path(str(installer))["install"]()
    except Exception as exc:
        print("[maya_agent] optional UI unavailable: %s" % exc)


def agent_server(*, force=False, _launch_id=None):
    """Attach a local Bridge to this Maya and register its session."""
    global _active_server
    if force:
        raise ValueError("Bridge takeover is disabled; shut down the intended session explicitly")
    if _active_server is not None and _active_server._httpd is not None:
        raise RuntimeError("Bridge already running: %s" % _active_server.session_id)
    server = MayaAgentServer()
    _active_server = server
    try:
        server.start(launch_id=_launch_id)
    except Exception:
        server._failed = True
        server._changed()
        raise
    if not server._headless and not _bridge_listeners:
        try:
            server._schedule(_install_gui_plugin)
        except Exception as exc:
            print("[maya_agent] could not schedule optional UI: %s" % exc)
    return server


def _run_standalone(launch_id):
    """Run the headless Bridge on the thread that initialized Maya."""
    import maya.standalone as standalone

    standalone.initialize(name="python")
    try:
        agent_server(_launch_id=launch_id).wait_closed()
    finally:
        standalone.uninitialize()
