"""In-Maya HTTP service for maya_agent: routing + main-thread dispatch.

Standard-library only at import; ``maya.*`` is imported lazily inside the
methods that need it, so HTTP routing can be exercised without Maya by
injecting a synchronous ``dispatch``.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import queue
import threading
import time
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import client, config, protocol, viewport
from .capture import CommandOutputCapture
from .executor import run_user_code

__version__ = "1.2.0"


class Busy(Exception):
    """An execution is already in flight; the server cannot accept another."""


class MayaAgentServer:
    """Owns the HTTP server and dispatches ``/exec`` and ``/capture_viewport`` into Maya.

    GUI Maya: code runs via ``executeDeferred`` on the main thread. Headless
    (batch/standalone): code runs in a bounded daemon worker pump, since there
    is no idle loop to drive ``executeDeferred``.
    """

    def __init__(self, host=None, port=None, dispatch=None):
        h, p = config.get_host_port()
        self.host = host or h
        self.port = port or p
        self._exec_lock = threading.Lock()
        self._job_queue = queue.Queue()
        self._headless = False
        self._httpd = None
        self._maya_version = None
        self._mode = "unknown"
        self._custom_dispatch = dispatch is not None
        if dispatch is not None:
            sig = inspect.signature(dispatch)
            if len(sig.parameters) >= 5:
                self._dispatch = dispatch
            else:
                self._dispatch = lambda code, fn, argv, to, _undo=True: dispatch(code, fn, argv, to)
            return
        # Cache immutable Maya runtime info once on the main thread so HTTP
        # worker threads serving /health never touch maya.cmds.
        try:
            import maya.cmds

            self._maya_version = maya.cmds.about(version=True)
            batch = bool(maya.cmds.about(batch=True))
            self._headless = batch
            self._mode = "headless" if batch else "gui"
        except Exception:
            pass
        self._dispatch = self._dispatch_headless if self._headless else self._dispatch_on_main

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        """Bind and serve. True on success; False if the port stays busy."""
        try:
            httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        except OSError:
            # Port busy: maybe a previous instance. Ask it to stop, then retry.
            self._post_shutdown(self.host, self.port)
            httpd = None
            for _ in range(30):
                time.sleep(0.1)
                try:
                    httpd = ThreadingHTTPServer((self.host, self.port), Handler)
                    break
                except OSError:
                    continue
            if httpd is None:
                print("[maya_agent] \u274c port %s busy, takeover failed" % self.port)
                return False
        httpd.agent = self
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        print("[maya_agent] \u2705 listening on %s:%s" % (self.host, self.port))
        return True

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None

    def wait_closed(self, poll: float = 0.2) -> None:
        """Headless main-thread pump: run queued jobs until the server stops.

        Maya's ``cmds`` are only thread-safe on the thread that initialized
        ``maya.standalone`` -- the main thread that calls this. HTTP handlers
        run on worker threads and cannot touch ``cmds`` directly, so
        :meth:`_dispatch_headless` enqueues the work here and this loop runs
        it on the main thread.
        """
        while self._httpd is not None:
            try:
                job = self._job_queue.get(timeout=poll)
            except queue.Empty:
                continue
            try:
                job()
            except BaseException:  # noqa: BLE001 - the job captures its own errors
                pass

    @staticmethod
    def _post_shutdown(host, port) -> None:
        try:
            req = urllib.request.Request("http://%s:%s/shutdown" % (host, port), method="POST")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.open(req, timeout=2)
        except Exception:
            pass

    # -- dispatch ----------------------------------------------------------

    @staticmethod
    def _execute_captured(code, filename, argv, *, undo_chunk: bool, is_gui: bool) -> dict:
        """Run user code capturing both Maya command output and Python stdout."""
        buf = io.StringIO()
        with CommandOutputCapture() as cap:
            with redirect_stdout(buf):
                outcome = run_user_code(
                    code, filename, argv, undo_chunk=undo_chunk, is_gui=is_gui
                )
        cap_out, py_out = cap.stdout(), buf.getvalue().rstrip("\n")
        return {
            "outcome": outcome,
            "stdout": "\n".join(s for s in (cap_out, py_out) if s),
            "logs": list(cap.logs),
        }

    def _run_callable_on_main(self, schedule_fn, fn, timeout):
        """Acquire ``_exec_lock`` non-blocking, run ``fn`` via ``schedule_fn``, and wait."""
        if not self._exec_lock.acquire(blocking=False):
            raise Busy("a previous execution is still running (serializes one at a time)")

        holder = {}
        done = threading.Event()

        def _do():
            try:
                holder["result"] = fn()
            except BaseException as e:  # noqa: BLE001 - must not escape idle cb
                holder["exc"] = e
            finally:
                self._exec_lock.release()
                done.set()

        try:
            schedule_fn(_do)
        except Exception:
            self._exec_lock.release()
            raise

        if not done.wait(timeout):
            raise TimeoutError("execution did not complete within %ss" % timeout)
        if "exc" in holder:
            raise holder["exc"]
        return holder["result"]

    def _run_serialized(self, schedule_fn, code, filename, argv, timeout, *, undo_chunk: bool, is_gui: bool) -> dict:
        """Schedule user code execution on the main thread and build a response dict."""
        data = self._run_callable_on_main(
            schedule_fn,
            lambda: self._execute_captured(
                code, filename, argv, undo_chunk=undo_chunk, is_gui=is_gui
            ),
            timeout,
        )
        return self._response(data["outcome"], data["stdout"], data["logs"])

    def _dispatch_on_main(self, code, filename, argv, timeout, undo_chunk: bool = True) -> dict:
        """GUI Maya: serialized execution on the main thread via executeDeferred."""
        import maya.utils  # lazy: only reachable inside Maya

        return self._run_serialized(
            maya.utils.executeDeferred,
            code, filename, argv, timeout,
            undo_chunk=undo_chunk, is_gui=True,
        )

    def _dispatch_headless(self, code, filename, argv, timeout, undo_chunk: bool = True) -> dict:
        """Headless: serialized execution onto the main-thread queue pump."""
        return self._run_serialized(
            self._job_queue.put,
            code, filename, argv, timeout,
            undo_chunk=undo_chunk, is_gui=False,
        )

    @staticmethod
    def _response(outcome, stdout, logs) -> dict:
        return {
            "stdout": stdout,
            "logs": logs,
            "error": outcome.error,
            "traceback": outcome.traceback,
        }

    # -- request handlers (return (status, body) tuples) -------------------

    def handle_exec(self, body) -> tuple[int, dict]:
        try:
            code, filename, argv, timeout, undo_chunk = protocol.parse_exec_request(body)
            r = self._dispatch(code, filename, argv, timeout, undo_chunk)
            r["ok"] = r["error"] is None
            return 200, r
        except protocol.BadRequest as e:
            return 400, {"ok": False, "error_code": protocol.ERR_BAD_REQUEST, "error": e.message}
        except TimeoutError as e:
            return 504, {"ok": False, "error_code": protocol.ERR_TIMEOUT, "error": str(e)}
        except Busy as e:
            return 503, {"ok": False, "error_code": protocol.ERR_BUSY, "error": str(e)}
        except Exception as e:  # noqa: BLE001 - fatal internal error -> 500
            return 500, {"ok": False, "error_code": protocol.ERR_INTERNAL,
                         "error": "%s: %s" % (type(e).__name__, e)}

    def handle_capture_viewport(self, body) -> tuple[int, dict]:
        try:
            output_path, width, height, camera, frame, timeout = protocol.parse_capture_request(body)
            fn = lambda: viewport.capture_active_viewport(  # noqa: E731
                output_path=output_path,
                width=width,
                height=height,
                camera=camera,
                frame=frame,
            )
            if self._custom_dispatch:
                info = fn()
            elif self._headless:
                info = self._run_callable_on_main(self._job_queue.put, fn, timeout)
            else:
                import maya.utils  # lazy: only reachable inside Maya

                info = self._run_callable_on_main(maya.utils.executeDeferred, fn, timeout)
            payload = {"ok": True}
            payload.update(info)
            return 200, payload
        except protocol.BadRequest as e:
            return 400, {"ok": False, "error_code": protocol.ERR_BAD_REQUEST, "error": e.message}
        except TimeoutError as e:
            return 504, {"ok": False, "error_code": protocol.ERR_TIMEOUT, "error": str(e)}
        except Busy as e:
            return 503, {"ok": False, "error_code": protocol.ERR_BUSY, "error": str(e)}
        except Exception as e:  # noqa: BLE001 - surface capture failure cleanly
            return 500, {"ok": False, "error_code": protocol.ERR_INTERNAL, "error": str(e)}

    def handle_health(self) -> tuple[int, dict]:
        return 200, {
            "ok": True,
            "server_version": __version__,
            "maya_version": self._maya_version,
            "mode": self._mode,
            "busy": self._exec_lock.locked(),
            "pid": os.getpid(),
            "port": self.port,
        }

    def handle_shutdown(self) -> tuple[int, dict]:
        return 200, {"ok": True}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _agent(self) -> MayaAgentServer:
        return self.server.agent

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise protocol.BadRequest("invalid JSON body")

    def _send(self, status, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            self._send(*self._agent().handle_health())
        elif path in ("/exec", "/capture_viewport", "/shutdown"):
            self._send(405, {"ok": False, "error_code": protocol.ERR_METHOD, "error": "method not allowed"})
        else:
            self._send(404, {"ok": False, "error_code": protocol.ERR_NOT_FOUND, "error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/exec":
            try:
                body = self._read_json()
                self._send(*self._agent().handle_exec(body))
            except protocol.BadRequest as e:
                self._send(400, {"ok": False, "error_code": protocol.ERR_BAD_REQUEST, "error": e.message})
        elif path == "/capture_viewport":
            try:
                body = self._read_json()
                self._send(*self._agent().handle_capture_viewport(body))
            except protocol.BadRequest as e:
                self._send(400, {"ok": False, "error_code": protocol.ERR_BAD_REQUEST, "error": e.message})
        elif path == "/shutdown":
            agent = self._agent()
            self._send(*agent.handle_shutdown())
            if agent._headless:
                # Headless has no UI to keep alive: losing the service means the
                # mayapy is an unreachable zombie. Tear the engine down and
                # force-exit the process, not relying on the launcher's finally.
                def _kill():
                    time.sleep(0.1)
                    agent.stop()
                    try:
                        import maya.standalone
                        maya.standalone.uninitialize()
                    except Exception:  # noqa: BLE001 - best-effort teardown
                        pass
                    os._exit(0)
                threading.Thread(target=_kill, daemon=True).start()
            else:
                import maya.utils  # lazy
                maya.utils.executeDeferred(agent.stop)
        else:
            self._send(404, {"ok": False, "error_code": protocol.ERR_NOT_FOUND, "error": "not found"})

    def log_message(self, *args):
        pass


def agent_server(port: int | None = None, *, force: bool = True):
    """Start the in-Maya HTTP server and return it. MUST run inside a LIVE Maya.

    Opens the HTTP service only -- it does NOT start Maya. Bring Maya up first
    (a user-opened GUI Maya, or the headless mayapy that
    :func:`..launcher.run_maya` spawns), then call this. Returns the running
    :class:`MayaAgentServer` immediately; never blocks.

    Probes the port: free -> start; occupied by our own server -> restart if
    ``force`` (else raise); occupied by something else -> raise.
    """
    host = config.DEFAULT_HOST
    port = int(port or config.get_host_port()[1])

    state = client.probe_port(host, port)
    if state == "foreign":
        raise RuntimeError(
            "port %s is occupied by a non-maya_agent process; pick another "
            "port in config.json" % port
        )
    if state == "ours":
        if not force:
            raise RuntimeError("maya_agent already running on port %s "
                               "(pass force=True to restart)" % port)
        try:
            client.request("POST", "/shutdown", port, timeout=3.0)
        except ConnectionError:
            pass
        for _ in range(30):
            if client.probe_port(host, port) != "ours":
                break
            time.sleep(0.1)

    server = MayaAgentServer(host=host, port=port)
    if not server.start():
        raise RuntimeError("failed to bind maya_agent on port %s" % port)
    return server
