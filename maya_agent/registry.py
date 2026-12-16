"""One local rendezvous file per Bridge. A record is a hint, not proof of life."""

import atexit
import json
import os
import re
import uuid

from . import config, protocol

_ID = re.compile(r"m_[0-9a-f]{32}")


def new_id():
    return "m_" + uuid.uuid4().hex


def _directory():
    return config.get_log_dir() / "sessions"


def register(info, launch_id=None):
    """Publish atomically after binding; remove only this incarnation on exit."""
    directory = _directory()
    directory.mkdir(exist_ok=True)
    path = directory / (info["session_id"] + ".json")
    temp = path.with_suffix(".tmp")
    try:
        temp.write_bytes(protocol.encode_json(dict(info, launch_id=launch_id)))
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()

    def remove():
        try:
            path.unlink()
        except OSError:
            pass  # Discovery also checks the live ID, including after a crash.

    def unregister():
        atexit.unregister(remove)
        remove()

    atexit.register(remove)
    return unregister


def entries(session_id=None):
    directory = _directory()
    if session_id is None:
        paths = directory.glob("m_*.json")
    elif isinstance(session_id, str) and _ID.fullmatch(session_id):
        paths = [directory / (session_id + ".json")]
    else:
        raise protocol.BadRequest("invalid session_id")
    for path in paths:
        if not _ID.fullmatch(path.stem):
            continue
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(info, dict) or info.get("session_id") != path.stem
                    or info.get("mode") not in ("gui", "headless")
                    or not info.get("maya_version") or type(info.get("pid")) is not int):
                continue
            protocol.parse_port(info.get("port"))
        except (OSError, ValueError):
            continue
        yield info
