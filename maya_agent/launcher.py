"""Maya launcher (headless ``mayapy`` and visible GUI ``maya.exe``) for maya_agent.

Standard library only -- runs from any Python. Spawns a detached ``mayapy``
or interactive-desktop ``maya.exe`` and waits for the agent HTTP server.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import client, config, protocol

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]  # maya-agent/ (holds the maya_agent package)


def _spawn_windows_interactive(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> bool:
    """Spawn a GUI process targeting ``WinSta0\\Default`` on Windows."""
    import ctypes
    from ctypes import wintypes

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    si = STARTUPINFOW()
    si.cb = ctypes.sizeof(STARTUPINFOW)
    si.lpDesktop = "WinSta0\\Default"
    si.dwFlags = 0x00000001  # STARTF_USESHOWWINDOW
    si.wShowWindow = 1       # SW_SHOWNORMAL
    pi = PROCESS_INFORMATION()

    creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP
    env_buf = None
    lp_env = None
    if env is not None:
        items = sorted(env.items(), key=lambda kv: kv[0].upper())
        raw = "\0".join("%s=%s" % (k, v) for k, v in items) + "\0\0"
        env_buf = ctypes.create_unicode_buffer(raw)
        lp_env = ctypes.cast(env_buf, ctypes.c_void_p)
        creation_flags |= 0x00000400  # CREATE_UNICODE_ENVIRONMENT

    cmdline = subprocess.list2cmdline(args)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ok = kernel32.CreateProcessW(
        None,
        ctypes.c_wchar_p(cmdline),
        None,
        None,
        False,
        creation_flags,
        lp_env,
        str(cwd),
        ctypes.byref(si),
        ctypes.byref(pi),
    )
    if not ok:
        return False
    kernel32.CloseHandle(pi.hProcess)
    kernel32.CloseHandle(pi.hThread)
    return True


def _version_matches(running_version: str | None, requested: str | None) -> bool:
    if requested is None:
        return True
    if not running_version:
        return False
    req = str(requested).strip().lower()
    if req.startswith("maya"):
        req = req[4:].strip()
    cur = str(running_version).strip().lower()
    return cur == req or cur.startswith(req + ".") or cur.startswith(req + " ")


def _expected_version(version, custom_path):
    if version is not None:
        return version
    cfg = config.load_config()
    if custom_path or cfg.get("maya_path") or cfg.get("mayapy_path"):
        return None  # A path alone does not identify a compatible live Maya.
    pinned = cfg.get("maya_version")
    if pinned and str(pinned).lower() not in ("auto", "latest"):
        return pinned
    latest = config.find_maya_installation()
    return latest["version"] if latest else None


def run_maya(
    mayapy_path: str | None = None,
    *,
    timeout: float = 120.0,
    gui: bool = False,
    maya_path: str | None = None,
    version: str | None = None,
    reuse: bool = False,
) -> dict:
    """Start an independent Maya and return its verified session."""
    timeout = protocol.parse_timeout(timeout)
    if not isinstance(gui, bool) or not isinstance(reuse, bool):
        raise protocol.BadRequest("gui and reuse must be booleans")
    if (gui and mayapy_path) or (not gui and maya_path):
        raise protocol.BadRequest("executable path does not match requested mode")
    mode = "gui" if gui else "headless"
    path = maya_path if gui else mayapy_path
    if path and version is not None:
        raise protocol.BadRequest("specify either version or an executable path, not both")
    if version is not None and str(version).strip().lower() in ("auto", "latest"):
        latest = config.find_maya_installation()
        if not latest:
            raise FileNotFoundError("no installed Maya version found")
        version = latest["version"]
    expected = _expected_version(version, path)
    if reuse:
        if not expected or path:
            raise protocol.BadRequest("reuse requires a known version without a custom path")
        live, unreachable = client._discover()
        matches = [item for item in live
                   if item["mode"] == mode and _version_matches(item["version"], expected)]
        unknown = [item for item in unreachable
                   if item["mode"] == mode and _version_matches(item["version"], expected)]
        if unknown:
            raise client.MayaExecError(
                "discovery incomplete; check sessions before reusing",
                error_code="ambiguous_session", execution_state="not_started",
                incomplete=True,
                candidates=[{k: item[k] for k in ("session_id", "mode", "version")} for item in matches],
                unreachable=[{k: item[k] for k in ("session_id", "mode", "version")} for item in unknown],
            )
        if matches:
            target = client.single_session(matches)
            client._require_version(target)
            return dict(client._session_info(target), reused=True)

    resolve = config.get_maya_gui_path if gui else config.get_mayapy_path
    executable = Path(path or resolve(version=version))
    if not executable.is_file():
        raise FileNotFoundError("Maya executable not found: %s" % executable)
    launch_id = uuid.uuid4().hex
    log = config.get_log_dir() / ("launch-%s.log" % launch_id)
    child_env = config.clean_maya_env()
    boot = "import sys; sys.path.insert(0, %r); " % _PACKAGE_ROOT.as_posix()
    flags = 0
    launched = False
    if gui:
        boot += "from maya_agent import agent_server; agent_server(_launch_id=%r)" % launch_id
        cmd = [str(executable), "-command", "python(%s);" % json.dumps(boot, ensure_ascii=False)]
        if sys.platform == "win32":
            launched = _spawn_windows_interactive(cmd, _PACKAGE_ROOT, env=child_env)
    else:
        boot += "from maya_agent.server import _run_standalone; _run_standalone(%r)" % launch_id
        cmd = [str(executable), "-c", boot]
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008  # DETACHED_PROCESS

    process = None
    if not launched:
        with open(log, "ab") as fh:
            process = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                close_fds=True, creationflags=flags, cwd=str(_PACKAGE_ROOT), env=child_env,
            )

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = client.sessions(launch_id=launch_id)
        if matches:
            session = client.single_session(matches)
            client._require_version(session)
            if session["mode"] != mode or not _version_matches(session["version"], expected):
                raise client.MayaExecError(
                    "unexpected Maya identity after launch: %s (%s %s)"
                    % (session["session_id"], session["mode"], session["version"]),
                    error_code="unexpected_session", execution_state="completed",
                    session=session,
                )
            return session
        if process is not None and process.poll() is not None:
            raise RuntimeError("Maya exited during startup (see %s)" % log)
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    raise TimeoutError("%s Maya startup unconfirmed; check sessions before retrying%s"
                       % (mode, "" if launched else " (see %s)" % log))
