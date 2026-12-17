"""Configuration and Maya version discovery for maya_agent.

Standard library only; imported by both runtimes, so NO ``maya.*`` / 3rd-party.

``<maya_agent_root>/config.local.json`` (git-ignored; falls back to legacy
``config.json`` when reading) holds optional ``maya_version``, ``mayapy_path``,
and ``maya_path`` settings. Without an explicit version or path, the newest
installed Autodesk Maya is auto-detected.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]  # maya-agent/
PROJECT_CONFIG_PATH = _PACKAGE_ROOT / "config.local.json"
LEGACY_CONFIG_PATH = _PACKAGE_ROOT / "config.json"
MCP_CONFIG_PATH = _PACKAGE_ROOT / "mcp_config.json"


class ConfigError(ValueError):
    """Raised when a local config file exists but cannot be parsed or read."""

DEFAULT_HOST = "127.0.0.1"
DEFAULT_MAYAPY = "mayapy.exe"
DEFAULT_MAYA_GUI = "maya.exe"
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB

_VERSION_RE = re.compile(r"^(?:maya\s*)?(\d{4}(?:\.\d+)*)$", re.IGNORECASE)


def _normalize_version(raw: str | int | None) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    m = _VERSION_RE.match(text)
    return m.group(1) if m else text


def _version_sort_key(version: str) -> tuple[int, ...]:
    parts = []
    for piece in version.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _candidate_from_dir(install_dir: Path, version_hint: str | None = None) -> dict | None:
    try:
        resolved = install_dir.resolve()
    except OSError:
        resolved = install_dir
    mayapy = resolved / "bin" / DEFAULT_MAYAPY
    if not mayapy.is_file():
        return None
    maya_gui = resolved / "bin" / DEFAULT_MAYA_GUI
    version = _normalize_version(version_hint)
    if not version:
        m = _VERSION_RE.match(resolved.name)
        version = m.group(1) if m else resolved.name
    return {
        "version": version,
        "install_dir": str(resolved),
        "mayapy": str(mayapy),
        "maya": str(maya_gui) if maya_gui.is_file() else str(maya_gui),
    }


def discover_maya_installations() -> list[dict]:
    """Discover installed Autodesk Maya versions, sorted newest first."""
    found: dict[str, dict] = {}

    def _add(install_dir: Path, version_hint: str | None = None) -> None:
        item = _candidate_from_dir(install_dir, version_hint)
        if not item:
            return
        key = os.path.normcase(item["install_dir"])
        if key not in found:
            found[key] = item

    # 1. Windows Registry: HKLM\SOFTWARE\Autodesk\Maya\<year>\Setup\InstallPath
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Autodesk\Maya") as root:
                idx = 0
                while True:
                    try:
                        subname = winreg.EnumKey(root, idx)
                    except OSError:
                        break
                    idx += 1
                    ver = _normalize_version(subname)
                    if not ver or not ver[0].isdigit():
                        continue
                    try:
                        with winreg.OpenKey(root, subname + r"\Setup\InstallPath") as ip_key:
                            loc, _ = winreg.QueryValueEx(ip_key, "MAYA_INSTALL_LOCATION")
                            if loc:
                                _add(Path(str(loc)), ver)
                    except OSError:
                        continue
        except OSError:
            pass

        # 2. Standard Autodesk install directories
        roots = []
        pf = os.environ.get("ProgramFiles")
        if pf:
            roots.append(Path(pf) / "Autodesk")
        default_pf = Path(r"C:\Program Files\Autodesk")
        if default_pf not in roots:
            roots.append(default_pf)
        for base in roots:
            if not base.is_dir():
                continue
            try:
                children = list(base.iterdir())
            except OSError:
                continue
            for child in children:
                if child.is_dir() and _VERSION_RE.match(child.name):
                    _add(child)

    # 3. MAYA_LOCATION environment variable fallback
    env_loc = os.environ.get("MAYA_LOCATION")
    if env_loc:
        _add(Path(env_loc))

    return sorted(found.values(), key=lambda x: _version_sort_key(x["version"]), reverse=True)


def find_maya_installation(version: str | int | None = None) -> dict | None:
    """Find a specific Maya installation by version, or the newest if omitted."""
    installs = discover_maya_installations()
    if not installs:
        return None
    norm = _normalize_version(version)
    if norm is None:
        return installs[0]
    for item in installs:
        if item["version"] == norm:
            return item
    prefix = norm + "."
    for item in installs:
        if item["version"].startswith(prefix):
            return item
    return None


def _available_versions_summary() -> str:
    installs = discover_maya_installations()
    if not installs:
        return "none detected"
    return ", ".join(item["version"] for item in installs)


def _active_config_path() -> Path | None:
    if PROJECT_CONFIG_PATH.exists():
        return PROJECT_CONFIG_PATH
    if LEGACY_CONFIG_PATH != PROJECT_CONFIG_PATH and LEGACY_CONFIG_PATH.exists():
        return LEGACY_CONFIG_PATH
    return None


def load_config() -> dict:
    """Return the active config dict, ``{}`` if absent, or raise :class:`ConfigError`."""
    path = _active_config_path()
    if path is None:
        return {}
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigError("failed to read config %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise ConfigError("invalid config %s: expected JSON object" % path)
    # Ignore legacy bindings without rewriting the file on a read.
    data.pop("port", None)
    return data


def get_mayapy_path(version: str | int | None = None) -> str:
    """Resolve ``mayapy.exe`` path: explicit version -> config.json -> latest Maya."""
    norm = _normalize_version(version)
    if norm is not None:
        match = find_maya_installation(norm)
        if not match:
            raise FileNotFoundError(
                "Maya %s not found (installed: %s)" % (norm, _available_versions_summary())
            )
        return match["mayapy"]

    cfg = load_config()
    if cfg.get("mayapy_path"):
        return str(cfg["mayapy_path"])
    if cfg.get("maya_path"):
        candidate = Path(str(cfg["maya_path"])).with_name(DEFAULT_MAYAPY)
        if candidate.exists():
            return str(candidate)
    if cfg.get("maya_version"):
        raw_cfg_ver = str(cfg["maya_version"]).strip().lower()
        if raw_cfg_ver not in ("auto", "latest"):
            cfg_ver = _normalize_version(cfg["maya_version"])
            match = find_maya_installation(cfg_ver)
            if not match:
                raise FileNotFoundError(
                    "Configured maya_version %s not found (installed: %s)"
                    % (cfg_ver, _available_versions_summary())
                )
            return match["mayapy"]

    latest = find_maya_installation(None)
    if latest:
        return latest["mayapy"]
    return DEFAULT_MAYAPY


def get_maya_gui_path(version: str | int | None = None) -> str:
    """Resolve GUI ``maya.exe`` path: explicit version -> config.json -> latest Maya."""
    norm = _normalize_version(version)
    if norm is not None:
        match = find_maya_installation(norm)
        if not match:
            raise FileNotFoundError(
                "Maya %s not found (installed: %s)" % (norm, _available_versions_summary())
            )
        return match["maya"]

    cfg = load_config()
    if cfg.get("maya_path"):
        return str(cfg["maya_path"])
    if cfg.get("mayapy_path"):
        candidate = Path(str(cfg["mayapy_path"])).with_name(DEFAULT_MAYA_GUI)
        if candidate.exists():
            return str(candidate)
    if cfg.get("maya_version"):
        raw_cfg_ver = str(cfg["maya_version"]).strip().lower()
        if raw_cfg_ver not in ("auto", "latest"):
            cfg_ver = _normalize_version(cfg["maya_version"])
            match = find_maya_installation(cfg_ver)
            if not match:
                raise FileNotFoundError(
                    "Configured maya_version %s not found (installed: %s)"
                    % (cfg_ver, _available_versions_summary())
                )
            return match["maya"]

    latest = find_maya_installation(None)
    if latest:
        return latest["maya"]
    return DEFAULT_MAYA_GUI


def clean_maya_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``env`` stripped of host ``mayapy.exe`` injections.

    When the MCP server itself runs under one Maya version's ``mayapy.exe``
    (e.g. Maya 2027), ``mayapy.exe`` injects ``MAYA_LOCATION``,
    ``QT_PLUGIN_PATH``, and its ``bin`` folder into ``PATH``. Stripping those
    before spawning another Maya version prevents cross-version crashes.
    """
    out = dict(os.environ if env is None else env)

    host_roots: list[str] = []
    old_loc = out.pop("MAYA_LOCATION", None)
    if old_loc:
        host_roots.append(os.path.normcase(os.path.normpath(old_loc)))

    exe_path = Path(sys.executable)
    if exe_path.name.lower() == DEFAULT_MAYAPY:
        host_roots.append(os.path.normcase(os.path.normpath(str(exe_path.parent.parent))))

    out.pop("PYTHONHOME", None)

    qt_path = out.get("QT_PLUGIN_PATH")
    if qt_path:
        norm_qt = os.path.normcase(os.path.normpath(qt_path))
        if any(norm_qt.startswith(root) for root in host_roots) or "\\maya" in norm_qt or "/maya" in norm_qt:
            out.pop("QT_PLUGIN_PATH", None)

    if host_roots and "PATH" in out:
        sep = os.pathsep
        kept = []
        for entry in out["PATH"].split(sep):
            if not entry:
                continue
            norm_entry = os.path.normcase(os.path.normpath(entry))
            if any(norm_entry == root or norm_entry.startswith(root + os.sep) for root in host_roots):
                continue
            kept.append(entry)
        out["PATH"] = sep.join(kept)

    return out


def _write_json_utf8(path: Path, data: dict) -> None:
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".%s." % path.name, suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _sync_mcp_config_command(mayapy_path: str) -> tuple[bool, str | None]:
    """Update ``mcp_config.json`` command to ``mayapy_path`` if the file exists."""
    if not MCP_CONFIG_PATH.is_file():
        return False, None
    try:
        mcp_data = json.loads(MCP_CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return False, "failed to read %s: %s" % (MCP_CONFIG_PATH.name, exc)
    if not isinstance(mcp_data, dict):
        return False, "invalid %s: expected JSON object" % MCP_CONFIG_PATH.name
    servers = mcp_data.get("mcpServers")
    if not isinstance(servers, dict):
        return False, "missing mcpServers in %s" % MCP_CONFIG_PATH.name
    entry = servers.get("maya-agent")
    if not isinstance(entry, dict):
        return False, "missing maya-agent entry in %s" % MCP_CONFIG_PATH.name
    entry["command"] = mayapy_path
    try:
        _write_json_utf8(MCP_CONFIG_PATH, mcp_data)
    except OSError as exc:
        return False, "failed to write %s: %s" % (MCP_CONFIG_PATH.name, exc)
    return True, None


def get_config_summary() -> dict:
    """Return installed Maya versions along with configured and effective defaults."""
    installs = discover_maya_installations()
    active_path = _active_config_path()
    cfg = load_config()
    initialized = bool(cfg.get("maya_version") or cfg.get("mayapy_path") or cfg.get("maya_path"))
    resolution_error = None
    eff_mayapy = None
    eff_maya = None
    eff_version = None
    try:
        eff_mayapy = get_mayapy_path()
        eff_maya = get_maya_gui_path()
    except FileNotFoundError as exc:
        resolution_error = str(exc)
    if eff_mayapy:
        norm_eff = os.path.normcase(os.path.normpath(eff_mayapy))
        for item in installs:
            if os.path.normcase(os.path.normpath(item["mayapy"])) == norm_eff:
                eff_version = item["version"]
                break
    summary = {
        "initialized": initialized,
        "installed_versions": installs,
        "configured_version": cfg.get("maya_version"),
        "configured_mayapy_path": cfg.get("mayapy_path"),
        "configured_maya_path": cfg.get("maya_path"),
        "effective_version": eff_version,
        "effective_mayapy": eff_mayapy,
        "effective_maya": eff_maya,
        "config_path": str(active_path or PROJECT_CONFIG_PATH),
    }
    if resolution_error:
        summary["resolution_error"] = resolution_error
    return summary


def update_config(
    *,
    maya_version: str | None = None,
    sync_mcp_config: bool = True,
) -> dict:
    """Update ``config.local.json`` (and optionally ``mcp_config.json``) and return summary."""
    cfg = load_config()

    if maya_version is not None:
        raw = str(maya_version).strip()
        if not raw or raw.lower() in ("auto", "latest"):
            cfg["maya_version"] = "auto"
            cfg.pop("mayapy_path", None)
            cfg.pop("maya_path", None)
        else:
            norm = _normalize_version(raw)
            match = find_maya_installation(norm)
            if not match:
                raise FileNotFoundError(
                    "Maya %s not found (installed: %s)" % (norm, _available_versions_summary())
                )
            cfg["maya_version"] = match["version"]
            cfg.pop("mayapy_path", None)
            cfg.pop("maya_path", None)

    _write_json_utf8(PROJECT_CONFIG_PATH, cfg)

    summary = get_config_summary()
    summary["config_saved"] = True
    eff_mayapy = summary.get("effective_mayapy")
    if sync_mcp_config and eff_mayapy and Path(eff_mayapy).is_file():
        try:
            synced, sync_error = _sync_mcp_config_command(eff_mayapy)
        except Exception as exc:
            synced, sync_error = False, str(exc)
        summary["mcp_config_synced"] = synced
        if sync_error:
            summary["sync_error"] = sync_error
    else:
        summary["mcp_config_synced"] = False
    return summary


def get_log_dir() -> Path:
    """Return temp log directory for maya-agent, creating it if needed."""
    log_dir = Path(tempfile.gettempdir()) / "maya-agent"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def get_log_file() -> Path:
    """Headless/GUI Maya stdout/stderr log inside the OS temp directory."""
    return get_log_dir() / "headless.log"


def rotate_log_file(max_bytes: int = DEFAULT_LOG_MAX_BYTES) -> Path:
    """Rotate ``headless.log`` to ``headless.log.1`` when exceeding ``max_bytes``."""
    log = get_log_file()
    try:
        if log.exists() and log.stat().st_size > max_bytes:
            backup = log.with_name(log.name + ".1")
            if backup.exists():
                backup.unlink()
            log.replace(backup)
    except OSError:
        pass
    return log
