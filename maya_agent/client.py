"""Pure HTTP client for maya_agent: talk to a running in-Maya server.

Standard library only -- usable from any Python (no ``maya.*``). Owns the
request plumbing, server discovery, and :func:`exec_code`.
"""

from __future__ import annotations

import json
import socket
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config, protocol

# Loopback only; never route through a system/env proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class MayaExecError(RuntimeError):
    """Code executed inside Maya raised.

    ``stdout`` is output produced before the error, ``maya_traceback`` is the
    Maya-side trace, and ``logs`` contains captured leveled Maya output.
    """

    def __init__(self, error: str, traceback: str | None = None, logs=None, stdout=None):
        super().__init__(error)
        self.maya_traceback = traceback
        self.logs = logs or []
        self.stdout = stdout or ""


class ServerNotRunning(RuntimeError):
    """No reachable maya_agent server. ``exec_code`` never auto-starts one."""


# -- HTTP plumbing --------------------------------------------------------

def request(method, path, port, payload=None, timeout=15.0):
    """Send one JSON request; return ``(status, body_dict)``. Raises
    :class:`ConnectionError` if unreachable or the reply is not JSON."""
    url = "http://%s:%s%s" % (config.DEFAULT_HOST, port, path)
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read() or b"{}"
        try:
            return e.code, json.loads(raw.decode("utf-8"))
        except (TypeError, ValueError, UnicodeDecodeError) as pe:
            raise ConnectionError("non-JSON error from port %s" % port) from pe
    except urllib.error.URLError as e:
        raise ConnectionError(str(getattr(e, "reason", e)))
    except (ValueError, UnicodeDecodeError) as e:
        raise ConnectionError("non-JSON response from port %s" % port) from e


def health(port, timeout=3.0) -> bool:
    """True iff a healthy maya_agent server answers ``GET /health``."""
    return bool(status(port=port, timeout=timeout).get("running"))


def status(port: int | None = None, timeout: float = 3.0) -> dict:
    """Return full server status from ``GET /health`` or unreachable summary."""
    port = int(port or config.get_host_port()[1])
    try:
        code, body = request("GET", "/health", port, timeout=timeout)
        if code == 200 and isinstance(body, dict) and body.get("ok") and "server_version" in body:
            out = dict(body)
            out["running"] = True
            return out
    except (ConnectionError, OSError, TimeoutError):
        pass
    return {"ok": False, "running": False, "port": port}


def _tcp_busy(host, port, timeout=0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def probe_port(host, port) -> str:
    """Classify a port: ``"ours"`` (our healthy server) | ``"foreign"`` (socket
    busy, not our protocol) | ``"free"`` (nothing listening)."""
    if health(port):
        return "ours"
    if _tcp_busy(host, port):
        return "foreign"
    return "free"


# -- exec_code ------------------------------------------------------------

def exec_code(port: int | None = None, code_file=None, *, code: str | None = None,
              timeout: float = protocol.DEFAULT_TIMEOUT, args=None,
              undo_chunk: bool = True) -> dict:
    """Run Python source in a RUNNING Maya server; return a structured result.

    Exactly one source is required: ``code`` for inline Python, or ``code_file``
    for a UTF-8 script. ``args`` is an optional iterable of string arguments
    accepted only with ``code_file``. Returns ``{"stdout", "logs", "error"}``:

    * ``stdout`` -- the script's ``print`` output.
    * ``logs``   -- leveled Maya output ``[{"level", "text"}, ...]``
      (warnings/errors/results) for debugging.
    * ``error``  -- always ``None`` here; a Maya-side exception raises
      :class:`MayaExecError` (``.maya_traceback`` and ``.logs`` for debugging).

    Raises :class:`ServerNotRunning` if no server answers -- it NEVER starts one.
    """
    if (code_file is None) == (code is None):
        raise ValueError("provide exactly one of code or code_file")
    if code is not None and args is not None:
        raise ValueError("args may only be provided with code_file")

    argv = [] if args is None else list(args)
    if any(not isinstance(arg, str) for arg in argv):
        raise TypeError("args must contain only strings")

    host = config.DEFAULT_HOST
    port = int(port or config.get_host_port()[1])
    if code_file is not None:
        cf = Path(code_file)
        if not cf.is_file():
            raise FileNotFoundError("code file not found: %s" % cf)
        cf = cf.resolve()
        code = cf.read_text(encoding="utf-8")
        filename = str(cf)
    else:
        filename = "<agent>"

    if not health(port):
        raise ServerNotRunning(
            "no maya_agent server on %s:%s -- start one first: "
            "agent_server() inside Maya, or run_maya() for headless" % (host, port)
        )

    _status, body = request(
        "POST", "/exec", port,
        {
            "code": code,
            "filename": filename,
            "argv": argv,
            "timeout": timeout,
            "undo_chunk": bool(undo_chunk),
        },
        timeout=timeout + 15,
    )

    if body.get("error"):
        raise MayaExecError(body["error"], body.get("traceback"), body.get("logs"),
                            body.get("stdout"))

    return {"stdout": body.get("stdout") or "", "logs": body.get("logs") or [], "error": None}


def capture_viewport(
    output_path: str | None = None,
    *,
    width: int = 1280,
    height: int = 720,
    camera: str | None = None,
    frame: float | None = None,
    port: int | None = None,
    timeout: float = 30.0,
) -> dict:
    """Capture a PNG screenshot of the active Maya viewport and return metadata.

    Uses the dedicated ``POST /capture_viewport`` endpoint so nothing is
    executed in or leaked into Maya's ``__main__`` namespace.
    """
    host = config.DEFAULT_HOST
    port = int(port or config.get_host_port()[1])
    if not health(port):
        raise ServerNotRunning(
            "no maya_agent server on %s:%s -- start one first: "
            "agent_server() inside Maya, or run_maya(gui=True)" % (host, port)
        )

    if output_path is None:
        out_dir = Path(tempfile.gettempdir()) / "maya-agent"
        out_dir.mkdir(parents=True, exist_ok=True)
        target_str = str(out_dir / ("viewport_%d.png" % int(time.time() * 1000)))
    else:
        target = Path(output_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target_str = str(target)

    status_code, body = request(
        "POST",
        "/capture_viewport",
        port,
        {
            "output_path": target_str,
            "width": int(width),
            "height": int(height),
            "camera": camera,
            "frame": frame,
            "timeout": timeout,
        },
        timeout=timeout + 15,
    )

    # Graceful compatibility fallback if talking to an already-running v1.1 server
    # that has not been restarted yet (still avoids leaking any names into __main__).
    if status_code == 404:
        marker = "__MAYA_CAPTURE_JSON__:"
        expr = (
            "print(%r + __import__('json').dumps("
            "__import__('maya_agent.viewport', fromlist=['capture_active_viewport']).capture_active_viewport("
            "output_path=%r, width=%d, height=%d, camera=%r, frame=%r), ensure_ascii=False))"
            % (marker, target_str, int(width), int(height), camera, frame)
        )
        res = exec_code(port=port, code=expr, timeout=timeout, undo_chunk=False)
        for line in reversed(res.get("stdout", "").splitlines()):
            if line.startswith(marker):
                return json.loads(line[len(marker):])
        raise RuntimeError("capture_viewport returned no metadata: %s" % res.get("stdout", ""))

    if status_code != 200 or not body.get("ok"):
        raise RuntimeError(body.get("error") or ("capture_viewport failed (HTTP %s)" % status_code))

    return {
        "path": body["path"],
        "width": body["width"],
        "height": body["height"],
        "frame": body["frame"],
    }
