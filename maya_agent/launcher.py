"""Maya launcher (headless ``mayapy`` and visible GUI ``maya.exe``) for maya_agent.

Standard library only -- runs from any Python. Spawns a detached ``mayapy``
or interactive-desktop ``maya.exe`` and waits for the agent HTTP server.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from . import client, config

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


def run_maya(
    mayapy_path: str | None = None,
    *,
    port: int | None = None,
    timeout: float = 120.0,
    gui: bool = False,
    maya_path: str | None = None,
    version: str | None = None,
) -> int:
    """Spawn a Maya instance (headless ``mayapy`` or visible GUI ``maya.exe``)
    that opens the agent HTTP server; return its port.

    If a healthy server is already up on ``port``:
    - Reuses it when mode and (if specified) ``version`` are compatible.
    - When upgrading from headless to GUI (or switching headless version),
      shuts down the headless server first so the requested Maya can take over.
    - Never kills an existing GUI Maya running a different version.
    """
    port = int(port or config.get_host_port()[1])
    current = client.status(port)
    if current.get("running"):
        mode_ok = (not gui) or (current.get("mode") == "gui")
        ver_ok = _version_matches(current.get("maya_version"), version)
        if mode_ok and ver_ok:
            return port
        if current.get("mode") == "gui" and not ver_ok:
            raise RuntimeError(
                "GUI Maya %s is already running on port %s (requested version %s); "
                "use a different port or shut down the existing server first"
                % (current.get("maya_version"), port, version)
            )
        try:
            client.request("POST", "/shutdown", port, timeout=3.0)
        except ConnectionError:
            pass
        deadline_stop = time.time() + 5.0
        while time.time() < deadline_stop:
            if not client.health(port, timeout=1.0):
                break
            time.sleep(0.2)

    log = config.rotate_log_file()
    child_env = config.clean_maya_env()

    if gui:
        maya_exe = Path(maya_path or config.get_maya_gui_path(version=version))
        if not maya_exe.exists():
            raise FileNotFoundError("maya.exe not found: %s (set maya_version/maya_path in config.json)" % maya_exe)
        pkg_dir = str(_PACKAGE_ROOT).replace("\\", "/")
        py_boot = (
            "import sys; sys.path.insert(0, '%s'); "
            "from maya_agent import agent_server; agent_server(port=%d)"
            % (pkg_dir, port)
        )
        mel_cmd = 'python("%s");' % py_boot
        cmd = [str(maya_exe), "-command", mel_cmd]
        launched = False
        if sys.platform == "win32":
            launched = _spawn_windows_interactive(cmd, _PACKAGE_ROOT, env=child_env)
        if not launched:
            with open(log, "ab") as fh:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                    close_fds=True, cwd=str(_PACKAGE_ROOT), env=child_env,
                )
    else:
        mayapy = Path(mayapy_path or config.get_mayapy_path(version=version))
        if not mayapy.exists():
            raise FileNotFoundError("mayapy not found: %s (set maya_version/mayapy_path in config.json)" % mayapy)

        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008  # DETACHED_PROCESS

        boot = (
            "import sys; sys.path.insert(0, %r)\n"
            "import maya.standalone\n"
            "maya.standalone.initialize(name='python')\n"
            "from maya_agent import agent_server\n"
            "server = agent_server(port=%d)\n"
            "try:\n"
            "    server.wait_closed()\n"
            "finally:\n"
            "    maya.standalone.uninitialize()\n"
            % (str(_PACKAGE_ROOT), port)
        )

        with open(log, "ab") as fh:
            subprocess.Popen(
                [str(mayapy), "-c", boot],
                stdin=subprocess.DEVNULL, stdout=fh, stderr=fh,
                close_fds=True, creationflags=flags, cwd=str(_PACKAGE_ROOT), env=child_env,
            )

    deadline = time.time() + timeout
    while time.time() < deadline:
        if client.health(port, timeout=2.0):
            return port
        time.sleep(1.0)
    raise TimeoutError("%s Maya did not come up on port %s (see %s)" % ("GUI" if gui else "headless", port, log))
