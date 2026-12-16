"""CLI for the same session-aware operations as the MCP tools."""

from __future__ import annotations

import argparse
import json
import sys

from . import client, config, protocol
from .launcher import run_maya


def _execute(args):
    if args.cmd == "config":
        if args.version is None:
            return config.get_config_summary()
        return config.update_config(maya_version=args.version, sync_mcp_config=not args.no_sync_mcp)
    if args.cmd == "run_maya":
        return run_maya(mayapy_path=args.mayapy, maya_path=args.maya, version=args.version,
                        timeout=args.timeout, gui=args.gui, reuse=args.reuse)
    target = dict(session_id=args.session_id, timeout=args.timeout)
    if args.cmd == "status":
        return client.context(include=args.include, **target)
    if args.cmd == "exec_code":
        return client.exec_code(code_file=args.file, code=args.code, args=args.arg,
                                undo_chunk=not args.no_undo, profile=args.profile, **target)
    if args.cmd == "capture_viewport":
        return client.capture_viewport(output_path=args.output, width=args.width, height=args.height,
                                       camera=args.camera, frame=args.frame, **target)
    if args.cmd == "shutdown":
        return client.shutdown(**target)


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
    ec.add_argument("--profile", action="store_true", help="include per-execution performance")
    ec.add_argument("--no-undo", action="store_true",
                    help="skip Maya undo chunk wrapping in GUI mode")

    rn = sub.add_parser("run_maya", help="spawn a Maya + server (headless by default, or --gui)")
    rn.add_argument("--reuse", action="store_true", help="allow one matching mode and version")
    rn.add_argument("--version", help="Maya version year (e.g. 2024, 2027); defaults to config or latest")
    rn.add_argument("--mayapy", help="mayapy.exe path (overrides --version and config)")
    rn.add_argument("--gui", action="store_true",
                    help="launch interactive GUI Maya (maya.exe) instead of headless mayapy")
    rn.add_argument("--maya", help="maya.exe path (overrides --version and config, used with --gui)")
    rn.add_argument("--timeout", type=float, default=120.0,
                    help="seconds to wait for the server (default %(default)s)")

    cf = sub.add_parser("config", help="inspect installed Maya versions or set default version (JSON)")
    cf.add_argument("--version", help="default Maya version year (e.g. 2024, 2027, or 'auto' for latest)")
    cf.add_argument("--no-sync-mcp", action="store_true",
                    help="do not update mcp_config.json when changing version")

    st = sub.add_parser("status", help="discover live sessions or inspect one")
    st.add_argument("--include", choices=protocol.CONTEXT_FIELDS, action="append")

    cv = sub.add_parser("capture_viewport", help="capture GUI Maya viewport screenshot (JSON)")
    cv.add_argument("--output", help="output PNG path (default in OS temp)")
    cv.add_argument("--width", type=int, default=1280,
                    help="image width in pixels (default %(default)s)")
    cv.add_argument("--height", type=int, default=720,
                    help="image height in pixels (default %(default)s)")
    cv.add_argument("--camera", help="camera transform/shape name (default active panel camera)")
    cv.add_argument("--frame", type=float, help="frame to capture (default current timeline frame)")

    sd = sub.add_parser("shutdown", help="request shutdown by session ID")
    for cmd in (st, ec, cv, sd):
        cmd.add_argument("--session-id", required=cmd is sd, help="Bridge ID from status or run_maya")
        cmd.add_argument("--timeout", type=float, default=protocol.DEFAULT_TIMEOUT,
                         help="timeout in seconds (default %(default)s)")
    return p


def main(argv=None) -> int:
    p = _build_parser()
    args = p.parse_args(argv)
    if args.cmd == "exec_code" and args.arg is not None and args.file is None:
        p.error("--arg requires --file")
    if args.cmd in (None, "help"):
        p.print_help()
        return 0
    try:
        result = _execute(args)
    except client.MayaExecError as exc:
        print(json.dumps(exc.details, ensure_ascii=False))
        return 3 if isinstance(exc, client.ServerNotRunning) else 4
    except Exception as exc:
        print("[%s] %s: %s" % (args.cmd, type(exc).__name__, exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 3 if result.get("sessions") == [] else 0


if __name__ == "__main__":
    sys.exit(main())