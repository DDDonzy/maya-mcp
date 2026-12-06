"""python -m maya_agent -- the single CLI for callers/AI.

Also reachable via the top-level ``cli.py`` shim, which forwards to :func:`main`.

Commands:

* ``help``      -- print usage.
* ``exec_code`` -- run a script inside a running Maya; print JSON result.
* ``run_maya``  -- spawn a headless (no-UI) Maya + server; print its port.
* ``shutdown``  -- stop a running Maya server (explicit; nothing auto-stops it).

``exec_code`` accepts either inline Python as a positional argument or a script
via ``--file``, sends it to a running server, and prints ``{stdout, logs, error}``
as JSON on stdout. Exit codes let a caller branch without parsing prose:

* ``0`` -- ok.
* ``3`` -- no reachable Maya server (start one: ``run_maya``, or paste
  ``agent_server()`` into a running Maya). Triggers the "ask the user" flow.
* ``4`` -- Maya ran the code and it raised (traceback on stderr + JSON).
* ``1`` -- any other failure.

``run_maya`` starts the server itself (inside the spawned headless mayapy);
callers never touch the server directly.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import config, protocol
from . import client
from .client import MayaExecError, ServerNotRunning, capture_viewport, exec_code, status
from .launcher import run_maya


def _exec_code_cli(args) -> int:
    """Run a script inside a running Maya; print JSON ``{stdout,logs,error}``."""
    try:
        result = exec_code(port=args.port, code_file=args.file, code=args.code,
                           timeout=args.timeout, args=args.arg,
                           undo_chunk=not args.no_undo)
    except ServerNotRunning as e:
        print("[exec_code] no Maya server: %s" % e, file=sys.stderr)
        return 3
    except MayaExecError as e:
        print("[exec_code] Maya raised: %s" % e, file=sys.stderr)
        if e.maya_traceback:
            print(e.maya_traceback, file=sys.stderr)
        for entry in e.logs:
            print("  [%s] %s" % (entry.get("level"), entry.get("text")), file=sys.stderr)
        print(json.dumps({"stdout": e.stdout, "logs": e.logs, "error": str(e),
                          "maya_traceback": e.maya_traceback}, ensure_ascii=False))
        return 4
    except Exception as e:  # noqa: BLE001 - any other failure -> generic
        print("[exec_code] %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


def _run_maya_cli(args) -> int:
    """Spawn a Maya + server (headless by default, or GUI with --gui); print port as JSON."""
    try:
        port = run_maya(mayapy_path=args.mayapy, port=args.port, timeout=args.timeout,
                        gui=args.gui, maya_path=args.maya, version=args.version)
    except Exception as e:  # noqa: BLE001 - surface spawn/timeout failures
        print("[run_maya] %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 1
    print(json.dumps({"port": port, "mode": "gui" if args.gui else "headless"}, ensure_ascii=False))
    return 0


def _config_cli(args) -> int:
    """Inspect installed Maya versions/defaults or update config.json."""
    try:
        if args.version is None and args.port is None:
            info = config.get_config_summary()
        else:
            info = config.update_config(
                maya_version=args.version,
                port=args.port,
                sync_mcp_config=not args.no_sync_mcp,
            )
    except Exception as e:  # noqa: BLE001
        print("[config] %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 1
    print(json.dumps(info, ensure_ascii=False))
    return 0


def _status_cli(args) -> int:
    """Check whether a Maya server is running and print status JSON."""
    info = status(port=args.port)
    print(json.dumps(info, ensure_ascii=False))
    return 0 if info.get("running") else 3


def _capture_viewport_cli(args) -> int:
    """Capture a viewport screenshot from a GUI Maya instance; print metadata JSON."""
    try:
        info = capture_viewport(
            output_path=args.output,
            width=args.width,
            height=args.height,
            camera=args.camera,
            frame=args.frame,
            port=args.port,
            timeout=args.timeout,
        )
    except ServerNotRunning as e:
        print("[capture_viewport] no Maya server: %s" % e, file=sys.stderr)
        return 3
    except MayaExecError as e:
        print("[capture_viewport] Maya raised: %s" % e, file=sys.stderr)
        if e.maya_traceback:
            print(e.maya_traceback, file=sys.stderr)
        return 4
    except Exception as e:  # noqa: BLE001 - surface capture failures
        print("[capture_viewport] %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 1
    print(json.dumps(info, ensure_ascii=False))
    return 0


def _shutdown_cli(args) -> int:
    """Stop a running server. The headless Maya stays up until this is called."""
    port = args.port if args.port is not None else config.get_host_port()[1]
    try:
        client.request("POST", "/shutdown", port, timeout=3.0)
    except ConnectionError as e:
        print("[shutdown] unreachable on port %s: %s" % (port, e), file=sys.stderr)
        return 1
    print(json.dumps({"shutdown": True, "port": port}, ensure_ascii=False))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="maya_agent")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("help", help="print usage")

    ec = sub.add_parser("exec_code", help="run Python inside a running Maya (JSON result)")
    source = ec.add_mutually_exclusive_group(required=True)
    source.add_argument("code", nargs="?", help="short inline Python source")
    source.add_argument("--file", help="UTF-8 Python script to run")
    ec.add_argument("--arg", action="append", metavar="VALUE",
                    help="script argument (repeatable; requires --file)")
    ec.add_argument("--port", type=int, help="port (default from config)")
    ec.add_argument("--timeout", type=float, default=protocol.DEFAULT_TIMEOUT,
                    help="per-exec timeout in seconds (default %(default)s)")
    ec.add_argument("--no-undo", action="store_true",
                    help="skip Maya undo chunk wrapping in GUI mode")

    rn = sub.add_parser("run_maya", help="spawn a Maya + server (headless by default, or --gui)")
    rn.add_argument("--port", type=int, help="port (default from config)")
    rn.add_argument("--version", help="Maya version year (e.g. 2024, 2027); defaults to config or latest")
    rn.add_argument("--mayapy", help="mayapy.exe path (overrides --version and config)")
    rn.add_argument("--gui", action="store_true",
                    help="launch interactive GUI Maya (maya.exe) instead of headless mayapy")
    rn.add_argument("--maya", help="maya.exe path (overrides --version and config, used with --gui)")
    rn.add_argument("--timeout", type=float, default=120.0,
                    help="seconds to wait for the server (default %(default)s)")

    cf = sub.add_parser("config", help="inspect installed Maya versions or set default version/port (JSON)")
    cf.add_argument("--version", help="default Maya version year (e.g. 2024, 2027, or 'auto' for latest)")
    cf.add_argument("--port", type=int, help="default TCP port (1-65535)")
    cf.add_argument("--no-sync-mcp", action="store_true",
                    help="do not update mcp_config.json when changing version")

    st = sub.add_parser("status", help="check Maya server status and mode (JSON)")
    st.add_argument("--port", type=int, help="port (default from config)")

    cv = sub.add_parser("capture_viewport", help="capture GUI Maya viewport screenshot (JSON)")
    cv.add_argument("--output", help="output PNG path (default in OS temp)")
    cv.add_argument("--width", type=int, default=1280,
                    help="image width in pixels (default %(default)s)")
    cv.add_argument("--height", type=int, default=720,
                    help="image height in pixels (default %(default)s)")
    cv.add_argument("--camera", help="camera transform/shape name (default active panel camera)")
    cv.add_argument("--frame", type=float, help="frame to capture (default current timeline frame)")
    cv.add_argument("--port", type=int, help="port (default from config)")
    cv.add_argument("--timeout", type=float, default=30.0,
                    help="timeout in seconds (default %(default)s)")

    sd = sub.add_parser("shutdown", help="stop a running Maya server")
    sd.add_argument("--port", type=int, help="port (default from config)")
    return p


def main(argv=None) -> int:
    p = _build_parser()
    args = p.parse_args(argv)
    if args.cmd == "exec_code" and args.arg is not None and args.file is None:
        p.error("--arg requires --file")
    if args.cmd in (None, "help"):
        p.print_help()
        return 0
    if args.cmd == "exec_code":
        return _exec_code_cli(args)
    if args.cmd == "run_maya":
        return _run_maya_cli(args)
    if args.cmd == "config":
        return _config_cli(args)
    if args.cmd == "status":
        return _status_cli(args)
    if args.cmd == "capture_viewport":
        return _capture_viewport_cli(args)
    if args.cmd == "shutdown":
        return _shutdown_cli(args)
    return 1

if __name__ == "__main__":
    sys.exit(main())