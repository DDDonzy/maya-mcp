"""In-Maya viewport screenshot capture via OpenMaya M3dView / MImage API.

Standard library only at import; ``maya.*`` modules are imported lazily inside
:func:`capture_active_viewport` so the package imports cleanly outside Maya.
Executes inside its own function scope rather than ``__main__``, leaving zero
temporary variables in Maya's Script Editor namespace.
"""

from __future__ import annotations

import os
import struct
import tempfile
import uuid
import zlib
from contextlib import ExitStack
from pathlib import Path

from . import config

_JPEG_QUALITY = 85
_SOF_MARKERS = frozenset((
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
))


def _capture_format(path: Path) -> tuple[str, str, str]:
    ext = path.suffix.lower()
    if ext == ".png":
        return "png", "png", "png"
    if ext in (".jpg", ".jpeg"):
        return "jpeg", "jpg", "jpg"
    raise ValueError("unsupported capture format %r (use .jpg, .jpeg, or .png)" % path.suffix)


def _png_size(path: Path) -> tuple[int, int]:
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


def _jpeg_size(path: Path) -> tuple[int, int]:
    """Reject interrupted writes and report actual JPEG dimensions."""
    raw = path.read_bytes()
    size = len(raw)
    if size < 4 or raw[:2] != b"\xff\xd8":
        raise ValueError("missing JPEG header")
    pos = 2
    dimensions = None
    has_scan = False
    while pos < size:
        if raw[pos] != 0xFF:
            raise ValueError("invalid JPEG marker")
        while pos < size and raw[pos] == 0xFF:
            pos += 1
        if pos >= size:
            break
        marker = raw[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            if has_scan and dimensions and all(dimensions) and pos == size:
                return dimensions
            break
        if marker in (0x00, 0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > size:
            break
        length = struct.unpack(">H", raw[pos:pos + 2])[0]
        if length < 2 or pos + length > size:
            break
        if marker in _SOF_MARKERS:
            if length < 7:
                break
            height, width = struct.unpack(">HH", raw[pos + 3:pos + 7])
            dimensions = (width, height)
        pos += length
        if marker == 0xDA:  # SOS
            has_scan = True
            while pos < size:
                ff = raw.find(b"\xff", pos)
                if ff < 0:
                    pos = size
                    break
                nxt = ff + 1
                while nxt < size and raw[nxt] == 0xFF:
                    nxt += 1
                if nxt >= size:
                    pos = size
                    break
                code = raw[nxt]
                if code == 0x00 or 0xD0 <= code <= 0xD7:
                    pos = nxt + 1
                    continue
                pos = ff
                break
    raise ValueError("incomplete JPEG")


def _image_size(path: Path, fmt: str) -> tuple[int, int]:
    return _png_size(path) if fmt == "png" else _jpeg_size(path)


def _compress_jpeg(source: Path, dest: Path, quality: int = _JPEG_QUALITY) -> Path:
    """Re-encode JPEG at target quality using Maya's bundled Qt when available."""
    try:
        try:
            from PySide6 import QtGui
        except ImportError:
            from PySide2 import QtGui
        qimg = QtGui.QImage(str(source))
        if qimg.isNull():
            return source
        if qimg.save(str(dest), "JPG", quality) and dest.is_file():
            if _jpeg_size(dest) == _jpeg_size(source) and dest.stat().st_size < source.stat().st_size:
                return dest
    except Exception:
        pass
    return source


def _camera_key(cmds, name) -> str:
    if not name:
        return ""
    text = str(name)
    try:
        long_names = cmds.ls(text, long=True)
        if isinstance(long_names, (list, tuple)) and len(long_names) == 1 and isinstance(long_names[0], str):
            node = long_names[0]
            if cmds.nodeType(node) == "camera":
                parents = cmds.listRelatives(node, parent=True, fullPath=True)
                if isinstance(parents, (list, tuple)) and parents and isinstance(parents[0], str):
                    return parents[0]
            return node
    except Exception:
        pass
    return text


def _render(cmds, panel, frame, expected_camera, width, height, fmt, maya_fmt, ext, directory):
    import maya.OpenMaya as om1
    import maya.OpenMayaUI as omui

    panels = cmds.getPanel(type="modelPanel")
    if isinstance(panels, (list, tuple)) and panel not in panels:
        raise RuntimeError("target model panel %r disappeared" % panel)

    actual_frame = float(cmds.currentTime(query=True))
    if abs(actual_frame - frame) > 1e-4:
        raise RuntimeError("frame mismatch (expected %s, got %s)" % (frame, actual_frame))
    actual_camera = cmds.modelPanel(panel, query=True, camera=True)
    if expected_camera and _camera_key(cmds, actual_camera) != _camera_key(cmds, expected_camera):
        raise RuntimeError("camera mismatch (expected %s, got %s)" % (expected_camera, actual_camera))

    view = omui.M3dView()
    if hasattr(omui.M3dView, "getM3dViewFromModelPanel"):
        omui.M3dView.getM3dViewFromModelPanel(panel, view)
    else:
        view = omui.M3dView.active3dView()
    view.refresh(False, True)

    img = om1.MImage()
    view.readColorBuffer(img, True)
    port_w = view.portWidth()
    port_h = view.portHeight()
    if (isinstance(port_w, int) and isinstance(port_h, int)
            and port_w > 0 and port_h > 0 and (port_w > width or port_h > height)):
        img.resize(width, height, True)

    path = directory / ("view." + ext)
    img.writeToFile(path.as_posix(), maya_fmt)
    dims = _image_size(path, fmt)
    if fmt == "jpeg":
        path = _compress_jpeg(path, directory / "view_q85.jpg", _JPEG_QUALITY)
        dims = _image_size(path, fmt)
    return path, dims, "m3dview", actual_camera, actual_frame


def capture_active_viewport(
    output_path: str | None = None,
    *,
    width: int = 1280,
    height: int = 720,
    camera: str | None = None,
    frame: float | None = None,
) -> dict:
    """Capture the active GUI Maya viewport via M3dView/MImage to JPEG (default) or PNG."""
    import maya.cmds as cmds  # lazy: only reachable inside Maya

    if cmds.about(batch=True):
        raise RuntimeError(
            "capture_viewport requires GUI Maya (headless batch mode has no OpenGL 3D viewport)"
        )

    target = (Path(output_path).absolute() if output_path else
              config.get_log_dir() / ("viewport_%s.jpg" % uuid.uuid4().hex))
    fmt, maya_fmt, ext = _capture_format(target)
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
            expected_camera = camera or old_camera
            if camera:
                cmds.lookThru(panel, camera)
            cmds.refresh(force=True)
            staged, (w, h), method, actual_camera, actual_frame = _render(
                cmds, panel, cur_frame, expected_camera, width, height, fmt, maya_fmt, ext, Path(tmp)
            )
        os.replace(staged, target)
    meta = {
        "path": str(target),
        "format": fmt,
        "width": w,
        "height": h,
        "frame": actual_frame,
        "capture_method": method,
    }
    if actual_camera:
        meta["camera"] = str(actual_camera)
    return meta
