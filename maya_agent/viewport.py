"""In-Maya viewport screenshot capture for maya_agent.

Standard library only at import; ``maya.*`` modules are imported lazily inside
:func:`capture_active_viewport` so the package imports cleanly outside Maya.
Executes inside its own function scope rather than ``__main__``, leaving zero
temporary variables in Maya's Script Editor namespace.
"""

from __future__ import annotations

import os
import re
import struct
import tempfile
import uuid
import zlib
from contextlib import ExitStack
from pathlib import Path

from . import config


def _png_size(path):
    """Reject interrupted writes and report actual dimensions without decoding pixels."""
    size = path.stat().st_size
    with path.open("rb") as f:
        if f.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ValueError("missing PNG header")
        dimensions = None
        has_pixels = False
        while f.tell() + 12 <= size:
            length, tag = struct.unpack(">I4s", f.read(8))
            if length > size - f.tell() - 4:
                break
            data = f.read(length)
            if f.read(4) != struct.pack(">I", zlib.crc32(data, zlib.crc32(tag))):
                raise ValueError("invalid PNG chunk")
            if dimensions is None:
                if tag != b"IHDR" or length != 13:
                    break
                dimensions = struct.unpack(">II", data[:8])
            elif tag == b"IDAT" and length:
                has_pixels = True
            elif tag == b"IEND":
                if not length and has_pixels and all(dimensions) and f.tell() == size:
                    return dimensions
                break
    raise ValueError("incomplete PNG")


def _render(cmds, panel, frame, width, height, directory):
    path = directory / "playblast.png"
    try:
        result = cmds.playblast(
            frame=[frame], format="image", compression="png",
            completeFilename=path.as_posix(), editorPanelName=panel,
            widthHeight=[width, height], viewer=False, showOrnaments=True,
            offScreen=True, percent=100,
        )
        if result is False:
            raise RuntimeError("playblast returned failure")
        if not path.is_file():
            # Only one numbered result in this call's private directory is acceptable.
            path, = (p for p in directory.iterdir()
                     if re.fullmatch(r"playblast\.-?\d+(?:\.\d+)?\.png", p.name))
        return path, _png_size(path)
    except Exception as pb_error:
        # Never accept a partial playblast, even if it wrote a file before raising.
        try:
            import maya.OpenMaya as om1
            import maya.OpenMayaUI as omui

            path = directory / "view.png"
            view = omui.M3dView.active3dView()
            view.refresh(False, True)
            img = om1.MImage()
            view.readColorBuffer(img, True)
            img.writeToFile(path.as_posix(), "png")
            return path, _png_size(path)
        except Exception as fallback_error:
            raise RuntimeError(
                "viewport capture failed (playblast: %s; M3dView: %s)"
                % (pb_error, fallback_error)
            ) from fallback_error


def capture_active_viewport(
    output_path: str | None = None,
    *,
    width: int = 1280,
    height: int = 720,
    camera: str | None = None,
    frame: float | None = None,
) -> dict:
    """Capture the active GUI Maya viewport to a PNG file and return metadata."""
    import maya.cmds as cmds  # lazy: only reachable inside Maya

    if cmds.about(batch=True):
        raise RuntimeError(
            "capture_viewport requires GUI Maya (headless batch mode has no OpenGL 3D viewport)"
        )

    target = (Path(output_path).absolute() if output_path else
              config.get_log_dir() / ("viewport_%s.png" % uuid.uuid4().hex))
    target.parent.mkdir(parents=True, exist_ok=True)
    focus = cmds.getPanel(withFocus=True)
    panel = focus
    if not panel or cmds.getPanel(typeOf=panel) != "modelPanel":
        panel = next((p for p in cmds.getPanel(type="modelPanel") or []
                      if cmds.modelEditor(p, query=True, activeView=True)), None)
    if not panel:
        raise RuntimeError("no active Maya model panel")

    old_time = cmds.currentTime(query=True)
    old_camera = cmds.modelPanel(panel, query=True, camera=True)

    def restore_camera():
        if camera or cmds.modelPanel(panel, query=True, camera=True) != old_camera:
            cmds.lookThru(panel, old_camera)

    def restore_time():
        if frame is not None or cmds.currentTime(query=True) != old_time:
            cmds.currentTime(old_time)

    with tempfile.TemporaryDirectory(dir=str(target.parent), prefix=".maya-") as tmp:
        # Restore each change even when a later command or another restore fails.
        with ExitStack() as restore:
            if focus:
                restore.callback(cmds.setFocus, focus)
            restore.callback(restore_camera)
            restore.callback(restore_time)
            if panel != focus:
                cmds.setFocus(panel)
            if frame is not None:
                cmds.currentTime(frame)
            cur_frame = float(cmds.currentTime(query=True))
            if camera:
                cmds.lookThru(panel, camera)
            cmds.refresh(force=True)
            staged, (w, h) = _render(cmds, panel, cur_frame, width, height, Path(tmp))
        os.replace(staged, target)
    return {"path": str(target), "width": w, "height": h, "frame": cur_frame}
