"""In-Maya viewport screenshot capture via OpenMaya M3dView and VP2 ogsRender.

Standard library only at import; ``maya.*`` and Qt modules are imported lazily
inside capture functions so the package imports cleanly outside Maya.
Executes inside its own function scope rather than ``__main__``, leaving zero
temporary variables in Maya's Script Editor namespace.
"""

from __future__ import annotations

import math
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

_PRESET_DIRS_Y_UP = {
    "front": (0.0, 0.0, 1.0),
    "back": (0.0, 0.0, -1.0),
    "right": (1.0, 0.0, 0.0),
    "left": (-1.0, 0.0, 0.0),
    "top": (0.0, 1.0, 0.0),
    "bottom": (0.0, -1.0, 0.0),
    "three_quarter": (0.72, 0.55, 1.0),
    "front_right": (0.72, 0.55, 1.0),
    "front_left": (-0.72, 0.55, 1.0),
    "back_right": (0.72, 0.55, -1.0),
    "back_left": (-0.72, 0.55, -1.0),
}

_PRESET_DIRS_Z_UP = {
    "front": (0.0, -1.0, 0.0),
    "back": (0.0, 1.0, 0.0),
    "right": (1.0, 0.0, 0.0),
    "left": (-1.0, 0.0, 0.0),
    "top": (0.0, 0.0, 1.0),
    "bottom": (0.0, 0.0, -1.0),
    "three_quarter": (0.72, -1.0, 0.55),
    "front_right": (0.72, -1.0, 0.55),
    "front_left": (-0.72, -1.0, 0.55),
    "back_right": (0.72, 1.0, 0.55),
    "back_left": (-0.72, 1.0, 0.55),
}

_FOCAL_LENGTH_MM = 50.0
_H_APERTURE_INCH = 1.41732  # 36mm full-frame horizontal film gate
_FIT_MARGIN = 1.04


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


def _qt_modules():
    try:
        from PySide6 import QtCore, QtGui
    except ImportError:
        from PySide2 import QtCore, QtGui
    return QtCore, QtGui


def _compress_jpeg(source: Path, dest: Path, quality: int = _JPEG_QUALITY) -> Path:
    """Re-encode JPEG at target quality using Maya's bundled Qt when available."""
    try:
        _, QtGui = _qt_modules()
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


def _normalize(vec: tuple[float, float, float]) -> tuple[float, float, float]:
    length = math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2])
    if length <= 1e-12:
        raise ValueError("zero direction vector")
    return (vec[0] / length, vec[1] / length, vec[2] / length)


def _cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _fmt_num(val: float) -> str:
    rounded = round(float(val), 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return ("%g" % rounded)


def _view_label(spec) -> str:
    if isinstance(spec, str):
        return spec
    return "[%s,%s,%s]" % (_fmt_num(spec[0]), _fmt_num(spec[1]), _fmt_num(spec[2]))


def _frame_label(frame: float) -> str:
    return "f" + _fmt_num(frame)


def _view_direction(spec, up_axis: str) -> tuple[float, float, float]:
    if isinstance(spec, str):
        table = _PRESET_DIRS_Z_UP if up_axis == "z" else _PRESET_DIRS_Y_UP
        return _normalize(table[spec])
    return _normalize((float(spec[0]), float(spec[1]), float(spec[2])))


def _grid_layout(count: int, max_w: int, max_h: int) -> tuple[int, int, int, int, int]:
    """Return ``(cols, rows, tile_w, tile_h, gap)`` fitting strictly inside ``max_w x max_h``."""
    if count <= 1:
        return 1, 1, max_w, max_h, 0
    if count <= 3:
        cols, rows = count, 1
    elif count == 4:
        cols, rows = 2, 2
    elif count <= 6:
        cols, rows = 3, 2
    elif count <= 9:
        cols, rows = 3, 3
    else:
        cols, rows = 4, 3

    gap = 2 if min(max_w, max_h) >= 64 else 0
    tile_w = max(1, (max_w - (cols - 1) * gap) // cols)
    tile_h = max(1, (max_h - (rows - 1) * gap) // rows)
    # Keep multi-tile cells in a balanced 3:4 .. 4:3 framing aspect ratio.
    max_wide = max(1, int(round(tile_h * 4.0 / 3.0)))
    max_tall = max(1, int(round(tile_w * 4.0 / 3.0)))
    if tile_w > max_wide:
        tile_w = max_wide
    elif tile_h > max_tall:
        tile_h = max_tall
    return cols, rows, tile_w, tile_h, gap


def _camera_basis(direction: tuple[float, float, float], up_axis: str):
    d = _normalize(direction)
    if up_axis == "z":
        world_up = (0.0, 0.0, 1.0)
        if abs(_dot(d, world_up)) > 0.995:
            world_up = (0.0, 1.0, 0.0) if d[2] >= 0 else (0.0, -1.0, 0.0)
    else:
        world_up = (0.0, 1.0, 0.0)
        if abs(_dot(d, world_up)) > 0.995:
            world_up = (0.0, 0.0, -1.0) if d[1] >= 0 else (0.0, 0.0, 1.0)
    right = _normalize(_cross(world_up, d))
    up = _normalize(_cross(d, right))
    return right, up, d


def _fit_distance(bbox: list[float] | None, center: tuple[float, float, float],
                  right, up, d, aspect: float) -> float:
    if bbox is None:
        return 12.0
    dx, dy, dz = bbox[3] - bbox[0], bbox[4] - bbox[1], bbox[5] - bbox[2]
    if max(dx, dy, dz) <= 1e-6:
        return 5.0
    h_mm = _H_APERTURE_INCH * 25.4
    v_mm = h_mm / max(aspect, 1e-4)
    tan_h = (h_mm * 0.5) / _FOCAL_LENGTH_MM
    tan_v = (v_mm * 0.5) / _FOCAL_LENGTH_MM
    needed = 0.5
    for cx in (bbox[0], bbox[3]):
        for cy in (bbox[1], bbox[4]):
            for cz in (bbox[2], bbox[5]):
                px, py, pz = cx - center[0], cy - center[1], cz - center[2]
                x = abs(px * right[0] + py * right[1] + pz * right[2])
                y = abs(px * up[0] + py * up[1] + pz * up[2])
                z = px * d[0] + py * d[1] + pz * d[2]
                dist = z + max((x * _FIT_MARGIN) / tan_h, (y * _FIT_MARGIN) / tan_v)
                if dist > needed:
                    needed = dist
    return needed


def _camera_matrix(center: tuple[float, float, float], direction: tuple[float, float, float],
                   distance: float, up_axis: str) -> list[float]:
    right, up, d = _camera_basis(direction, up_axis)
    eye = (
        center[0] + d[0] * distance,
        center[1] + d[1] * distance,
        center[2] + d[2] * distance,
    )
    return [
        right[0], right[1], right[2], 0.0,
        up[0], up[1], up[2], 0.0,
        d[0], d[1], d[2], 0.0,
        eye[0], eye[1], eye[2], 1.0,
    ]


def _resolve_target_bounds(cmds, target: list[str] | None) -> dict:
    """Resolve framed transforms and exact world bounding box."""
    if target is not None:
        nodes = []
        for name in target:
            matches = cmds.ls(name, long=True) or []
            if not matches:
                raise ValueError("target node not found: %r" % name)
            nodes.extend(matches)
        nodes = list(dict.fromkeys(nodes))
        framed_count = len(nodes)
    else:
        shapes = cmds.ls(type=("mesh", "nurbsSurface", "subdiv"), visible=True,
                         long=True, noIntermediate=True) or []
        if not shapes:
            shapes = cmds.ls(type=("nurbsCurve", "joint", "locator"), visible=True,
                             long=True, noIntermediate=True) or []
        nodes = []
        for shape in shapes:
            if cmds.nodeType(shape) == "joint":
                nodes.append(shape)
                continue
            parents = cmds.listRelatives(shape, parent=True, fullPath=True) or []
            if parents:
                nodes.append(parents[0])
        nodes = list(dict.fromkeys(nodes))
        framed_count = len(nodes)

    if not nodes:
        return {"framed_count": 0, "bbox": None, "size": [0.0, 0.0, 0.0], "center": [0.0, 0.0, 0.0], "radius": 3.0}

    bb = cmds.exactWorldBoundingBox(nodes, ignoreInvisible=True)
    if not bb or len(bb) != 6 or any(not math.isfinite(v) for v in bb) or bb[0] > bb[3]:
        return {"framed_count": framed_count, "bbox": None, "size": [0.0, 0.0, 0.0],
                "center": [0.0, 0.0, 0.0], "radius": 3.0}
    bbox = [float(v) for v in bb]
    size = [bbox[3] - bbox[0], bbox[4] - bbox[1], bbox[5] - bbox[2]]
    center = [(bbox[0] + bbox[3]) * 0.5, (bbox[1] + bbox[4]) * 0.5, (bbox[2] + bbox[5]) * 0.5]
    radius = max(0.5, math.sqrt(size[0] * size[0] + size[1] * size[1] + size[2] * size[2]) * 0.5)
    return {
        "framed_count": framed_count,
        "bbox": [round(v, 4) for v in bbox],
        "size": [round(v, 4) for v in size],
        "center": [round(v, 4) for v in center],
        "radius": radius,
        "_raw_bbox": bbox,
        "_raw_center": tuple(center),
    }


def _camera_direction(cmds, cam_name: str | None, up_axis: str) -> tuple[float, float, float]:
    """Read an existing camera's eye-facing (+Z) direction without moving it."""
    if cam_name:
        try:
            key = _camera_key(cmds, cam_name)
            mat = cmds.xform(key, query=True, worldSpace=True, matrix=True)
            if isinstance(mat, (list, tuple)) and len(mat) == 16:
                return _normalize((float(mat[8]), float(mat[9]), float(mat[10])))
        except Exception:
            pass
    return _view_direction("three_quarter", up_axis)


def _crop_to_tile(qimg, tile_w: int, tile_h: int):
    """Center-crop and scale a QImage to exact ``tile_w x tile_h`` without stretching."""
    QtCore, _ = _qt_modules()
    sw, sh = qimg.width(), qimg.height()
    if sw <= 0 or sh <= 0:
        raise ValueError("empty captured image")
    target_aspect = tile_w / float(tile_h)
    src_aspect = sw / float(sh)
    if src_aspect > target_aspect + 1e-4:
        crop_w = max(1, int(round(sh * target_aspect)))
        x0 = (sw - crop_w) // 2
        cropped = qimg.copy(x0, 0, crop_w, sh)
    elif src_aspect < target_aspect - 1e-4:
        crop_h = max(1, int(round(sw / target_aspect)))
        y0 = (sh - crop_h) // 2
        cropped = qimg.copy(0, y0, sw, crop_h)
    else:
        cropped = qimg
    if cropped.width() == tile_w and cropped.height() == tile_h:
        return cropped
    return cropped.scaled(tile_w, tile_h, QtCore.Qt.IgnoreAspectRatio, QtCore.Qt.SmoothTransformation)


def _compose_tiles(tile_images, labels, cols: int, rows: int, tile_w: int, tile_h: int,
                   gap: int, bg_rgb: tuple[int, int, int], dest: Path, fmt: str) -> tuple[int, int]:
    """Composite one or more tile QImages into a single contact sheet with corner labels."""
    QtCore, QtGui = _qt_modules()
    canvas_w = cols * tile_w + (cols - 1) * gap
    canvas_h = rows * tile_h + (rows - 1) * gap
    canvas = QtGui.QImage(canvas_w, canvas_h, QtGui.QImage.Format_RGB32)
    canvas.fill(QtGui.QColor(28, 28, 28))

    painter = QtGui.QPainter(canvas)
    try:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
        bg_color = QtGui.QColor(*bg_rgb)
        has_gui = QtGui.QGuiApplication.instance() is not None
        font = None
        if has_gui:
            font = QtGui.QFont()
            font.setPixelSize(max(10, min(14, tile_h // 24)))
            font.setBold(True)
            painter.setFont(font)

        for idx, (tile, label) in enumerate(zip(tile_images, labels)):
            col = idx % cols
            row = idx // cols
            x = col * (tile_w + gap)
            y = row * (tile_h + gap)
            painter.fillRect(x, y, tile_w, tile_h, bg_color)
            if tile.width() != tile_w or tile.height() != tile_h:
                tile = _crop_to_tile(tile, tile_w, tile_h)
            painter.drawImage(x, y, tile)
            if label and has_gui and tile_w >= 80 and tile_h >= 60:
                fm = QtGui.QFontMetrics(font)
                pad_x, pad_y = 6, 3
                rect = fm.boundingRect(label)
                box_w = min(tile_w - 12, rect.width() + pad_x * 2)
                box_h = rect.height() + pad_y * 2
                painter.setPen(QtCore.Qt.NoPen)
                painter.setBrush(QtGui.QColor(16, 16, 16, 185))
                painter.drawRoundedRect(x + 6, y + 6, box_w, box_h, 4, 4)
                painter.setPen(QtGui.QColor(242, 242, 242))
                painter.drawText(x + 6 + pad_x, y + 6 + pad_y + fm.ascent(), label)
    finally:
        painter.end()

    if fmt == "png":
        ok = canvas.save(str(dest), "PNG")
    else:
        ok = canvas.save(str(dest), "JPG", _JPEG_QUALITY)
    if not ok or not dest.is_file():
        raise RuntimeError("failed to save composed capture image")
    return _image_size(dest, fmt)


def _render_active_m3dview(cmds, panel, frame, expected_camera, width, height, fmt, maya_fmt, ext, directory):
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


def _save_attr(cmds, restore: ExitStack, node: str, attr: str):
    plug = "%s.%s" % (node, attr)
    if not cmds.objExists(node) or not cmds.attributeQuery(attr, node=node, exists=True):
        return
    old = cmds.getAttr(plug)
    atype = cmds.getAttr(plug, type=True)
    if atype == "string":
        restore.callback(cmds.setAttr, plug, "" if old is None else str(old), type="string")
    else:
        restore.callback(cmds.setAttr, plug, old)


def _setup_orbit_camera(cmds, restore: ExitStack, aspect: float) -> tuple[str, str]:
    cam_tr, cam_sh = cmds.camera(name="_maya_mcp_cap_cam")

    def cleanup_cam():
        if cmds.objExists(cam_tr):
            cmds.delete(cam_tr)

    restore.callback(cleanup_cam)
    cmds.setAttr(cam_sh + ".focalLength", _FOCAL_LENGTH_MM)
    cmds.setAttr(cam_sh + ".horizontalFilmAperture", _H_APERTURE_INCH)
    cmds.setAttr(cam_sh + ".verticalFilmAperture", _H_APERTURE_INCH / max(aspect, 1e-4))
    cmds.setAttr(cam_sh + ".filmFit", 1)  # Horizontal
    return cam_tr, cam_sh


def _aim_orbit_camera(cmds, cam_tr: str, cam_sh: str, bounds: dict, direction,
                      distance: float | None, up_axis: str, aspect: float):
    raw_bbox = bounds.get("_raw_bbox")
    raw_center = bounds.get("_raw_center", (0.0, 0.0, 0.0))
    right, up, d = _camera_basis(direction, up_axis)
    dist = distance if distance is not None else _fit_distance(raw_bbox, raw_center, right, up, d, aspect)
    radius = bounds.get("radius", 3.0)
    near_clip = max(0.01, min(1.0, (dist - radius) * 0.1)) if dist > radius else 0.01
    far_clip = max(1000.0, (dist + radius) * 10.0)
    cmds.setAttr(cam_sh + ".nearClipPlane", near_clip)
    cmds.setAttr(cam_sh + ".farClipPlane", far_clip)
    mat = _camera_matrix(raw_center, d, dist, up_axis)
    cmds.xform(cam_tr, matrix=mat, worldSpace=True)


def _render_ogs_tiles(cmds, jobs, *, cam_tr, cam_sh, named_camera, bounds, distance,
                      up_axis, shading, tile_w, tile_h):
    """Render tiles offscreen via Viewport 2.0 ogsRender without flashing the user's panel."""
    _, QtGui = _qt_modules()
    aspect = tile_w / float(tile_h)
    images = []
    with ExitStack() as ogs_restore:
        _save_attr(cmds, ogs_restore, "defaultRenderGlobals", "currentRenderer")
        _save_attr(cmds, ogs_restore, "defaultRenderGlobals", "imageFormat")
        for attr in ("lightingMode", "renderMode", "xrayMode", "xrayJointDisplay",
                     "ssaoEnable", "multiSampleEnable"):
            _save_attr(cmds, ogs_restore, "hardwareRenderingGlobals", attr)

        cmds.setAttr("defaultRenderGlobals.currentRenderer", "mayaHardware2", type="string")
        cmds.setAttr("defaultRenderGlobals.imageFormat", 32)  # PNG with alpha
        has_lights = bool(cmds.ls(type="light", visible=True))
        cmds.setAttr("hardwareRenderingGlobals.lightingMode", 1 if has_lights else 0)

        if shading == "wireframe":
            cmds.setAttr("hardwareRenderingGlobals.renderMode", 0)
            cmds.setAttr("hardwareRenderingGlobals.xrayMode", False)
            cmds.setAttr("hardwareRenderingGlobals.xrayJointDisplay", False)
        elif shading == "wireframe_on_shaded":
            cmds.setAttr("hardwareRenderingGlobals.renderMode", 2)
            cmds.setAttr("hardwareRenderingGlobals.xrayMode", False)
            cmds.setAttr("hardwareRenderingGlobals.xrayJointDisplay", False)
            cmds.setAttr("hardwareRenderingGlobals.ssaoEnable", True)
            cmds.setAttr("hardwareRenderingGlobals.multiSampleEnable", True)
        elif shading == "xray":
            cmds.setAttr("hardwareRenderingGlobals.renderMode", 1)
            cmds.setAttr("hardwareRenderingGlobals.xrayMode", True)
            cmds.setAttr("hardwareRenderingGlobals.xrayJointDisplay", True)
        else:  # smooth / default: renderMode=1 (Shaded) renders all meshes even without UVs
            cmds.setAttr("hardwareRenderingGlobals.renderMode", 1)
            cmds.setAttr("hardwareRenderingGlobals.xrayMode", False)
            cmds.setAttr("hardwareRenderingGlobals.xrayJointDisplay", False)
            cmds.setAttr("hardwareRenderingGlobals.ssaoEnable", True)
            cmds.setAttr("hardwareRenderingGlobals.multiSampleEnable", True)

        for _, direction, job_frame in jobs:
            if abs(float(cmds.currentTime(query=True)) - job_frame) > 1e-4:
                cmds.currentTime(job_frame)
            if cam_tr is not None:
                _aim_orbit_camera(cmds, cam_tr, cam_sh, bounds, direction, distance, up_axis, aspect)
                render_cam = cam_tr
            else:
                render_cam = named_camera

            out = cmds.ogsRender(noRenderView=True, camera=render_cam,
                                 width=tile_w, height=tile_h, currentFrame=True)
            if not isinstance(out, str) or not out or not os.path.isfile(out):
                raise RuntimeError("ogsRender produced no image file")
            try:
                _png_size(Path(out))
                qimg = QtGui.QImage(out)
                if qimg.isNull():
                    raise RuntimeError("failed to decode ogsRender image")
                images.append(qimg.copy())
            finally:
                try:
                    os.remove(out)
                except OSError:
                    pass
    return images


def _render_m3dview_fallback_tiles(cmds, panel, focus, old_camera, jobs, *, cam_tr, cam_sh,
                                   named_camera, bounds, distance, up_axis, shading,
                                   tile_w, tile_h, tmp_dir: Path):
    """Fallback multi-tile capture via M3dView + center crop if offscreen VP2 fails."""
    import maya.OpenMaya as om1
    import maya.OpenMayaUI as omui

    _, QtGui = _qt_modules()
    aspect = tile_w / float(tile_h)
    images = []
    with ExitStack() as fb_restore:
        if focus and panel != focus:
            fb_restore.callback(cmds.setFocus, focus)
        fb_restore.callback(lambda: cmds.lookThru(panel, old_camera))
        if shading is not None:
            old_da = cmds.modelEditor(panel, query=True, displayAppearance=True)
            old_wos = cmds.modelEditor(panel, query=True, wireframeOnShaded=True)
            old_xr = cmds.modelEditor(panel, query=True, xray=True)
            old_jxr = cmds.modelEditor(panel, query=True, jointXray=True)
            fb_restore.callback(cmds.modelEditor, panel, edit=True,
                                displayAppearance=old_da, wireframeOnShaded=old_wos,
                                xray=old_xr, jointXray=old_jxr)
            if shading == "wireframe":
                cmds.modelEditor(panel, edit=True, displayAppearance="wireframe",
                                 wireframeOnShaded=False, xray=False, jointXray=False)
            elif shading == "wireframe_on_shaded":
                cmds.modelEditor(panel, edit=True, displayAppearance="smoothShaded",
                                 wireframeOnShaded=True, xray=False, jointXray=False)
            elif shading == "xray":
                cmds.modelEditor(panel, edit=True, displayAppearance="smoothShaded",
                                 wireframeOnShaded=False, xray=True, jointXray=True)
            else:
                cmds.modelEditor(panel, edit=True, displayAppearance="smoothShaded",
                                 wireframeOnShaded=False, xray=False, jointXray=False)

        if panel != focus:
            cmds.setFocus(panel)
        for idx, (_, direction, job_frame) in enumerate(jobs):
            if abs(float(cmds.currentTime(query=True)) - job_frame) > 1e-4:
                cmds.currentTime(job_frame)
            if cam_tr is not None:
                _aim_orbit_camera(cmds, cam_tr, cam_sh, bounds, direction, distance, up_axis, aspect)
                render_cam = cam_tr
            else:
                render_cam = named_camera
            cmds.lookThru(panel, render_cam)
            cmds.refresh(force=True)
            view = omui.M3dView()
            if hasattr(omui.M3dView, "getM3dViewFromModelPanel"):
                omui.M3dView.getM3dViewFromModelPanel(panel, view)
            else:
                view = omui.M3dView.active3dView()
            view.refresh(False, True)
            img = om1.MImage()
            view.readColorBuffer(img, True)
            tile_path = tmp_dir / ("fb_%d.png" % idx)
            img.writeToFile(tile_path.as_posix(), "png")
            qimg = QtGui.QImage(str(tile_path))
            if qimg.isNull():
                raise RuntimeError("failed to decode fallback M3dView tile")
            images.append(_crop_to_tile(qimg, tile_w, tile_h))
    return images


def _capture_managed(cmds, panel, focus, old_camera, old_time, target_path: Path, fmt: str, ext: str,
                     *, width: int, height: int, camera: str | None, frame: float | None,
                     views, frames, target, distance: float | None, shading: str | None) -> dict:
    """Managed framing / contact-sheet capture with offscreen VP2 primary and M3dView fallback."""
    up_axis = cmds.upAxis(query=True, axis=True)
    up_axis = up_axis if up_axis in ("y", "z") else "y"
    base_frame = float(frame) if frame is not None else float(old_time)
    need_orbit = (views is not None) or (target is not None) or (distance is not None)

    if frames is not None:
        if views:
            direction = _view_direction(views[0], up_axis)
        elif need_orbit:
            direction = _camera_direction(cmds, camera or old_camera, up_axis)
        else:
            direction = None
        jobs = [(_frame_label(f), direction, float(f)) for f in frames]
    elif views is not None:
        jobs = [(_view_label(v), _view_direction(v, up_axis), base_frame) for v in views]
    else:
        direction = _camera_direction(cmds, camera or old_camera, up_axis) if need_orbit else None
        jobs = [(None, direction, base_frame)]

    cols, rows, tile_w, tile_h, gap = _grid_layout(len(jobs), width, height)
    aspect = tile_w / float(tile_h)
    labels = [job[0] if len(jobs) > 1 else None for job in jobs]

    was_modified = bool(cmds.file(query=True, modified=True))
    old_undo = bool(cmds.undoInfo(query=True, stateWithoutFlush=True))
    named_camera = camera or old_camera
    if not need_orbit and camera and not cmds.objExists(camera):
        raise ValueError("camera not found: %r" % camera)

    with tempfile.TemporaryDirectory(dir=str(target_path.parent), prefix=".maya-") as tmp:
        tmp_dir = Path(tmp)
        with ExitStack() as restore:
            # Restored LIFO: restore modified before re-enabling undo so nothing enters the undo stack.
            restore.callback(cmds.undoInfo, stateWithoutFlush=old_undo)
            restore.callback(cmds.file, modified=was_modified)
            cmds.undoInfo(stateWithoutFlush=False)
            restore.callback(lambda: (
                cmds.currentTime(old_time) if abs(float(cmds.currentTime(query=True)) - float(old_time)) > 1e-4 else None
            ))

            if abs(float(cmds.currentTime(query=True)) - jobs[0][2]) > 1e-4:
                cmds.currentTime(jobs[0][2])

            bounds = _resolve_target_bounds(cmds, target) if need_orbit else None
            cam_tr = cam_sh = None
            if need_orbit:
                cam_tr, cam_sh = _setup_orbit_camera(cmds, restore, aspect)

            method = "ogs_vp2"
            try:
                tile_images = _render_ogs_tiles(
                    cmds, jobs, cam_tr=cam_tr, cam_sh=cam_sh, named_camera=named_camera,
                    bounds=bounds, distance=distance, up_axis=up_axis, shading=shading,
                    tile_w=tile_w, tile_h=tile_h,
                )
            except Exception:
                method = "m3dview"
                tile_images = _render_m3dview_fallback_tiles(
                    cmds, panel, focus, old_camera, jobs, cam_tr=cam_tr, cam_sh=cam_sh,
                    named_camera=named_camera, bounds=bounds, distance=distance,
                    up_axis=up_axis, shading=shading, tile_w=tile_w, tile_h=tile_h,
                    tmp_dir=tmp_dir,
                )

            if shading == "wireframe":
                bg_rgb = (148, 148, 148)
            elif shading == "xray":
                bg_rgb = (132, 132, 132)
            else:
                bg_rgb = (40, 40, 40)
            staged = tmp_dir / ("sheet." + ext)
            w, h = _compose_tiles(tile_images, labels, cols, rows, tile_w, tile_h, gap, bg_rgb, staged, fmt)
        os.replace(staged, target_path)

    meta = {
        "path": str(target_path),
        "format": fmt,
        "width": w,
        "height": h,
        "capture_method": method,
    }
    if frames is not None:
        meta["frames"] = [float(f) for f in frames]
    else:
        meta["frame"] = base_frame
    if not need_orbit and named_camera:
        meta["camera"] = str(named_camera)
    if shading is not None:
        meta["shading"] = shading
    if len(jobs) > 1:
        meta["grid"] = [cols, rows]
        meta["tiles"] = [job[0] for job in jobs]
    if bounds is not None:
        meta["framed_count"] = bounds["framed_count"]
        if bounds["bbox"] is not None:
            meta["bbox"] = bounds["bbox"]
            meta["size"] = bounds["size"]
            meta["center"] = bounds["center"]
    return meta


def capture_active_viewport(
    output_path: str | None = None,
    *,
    width: int = 1280,
    height: int = 720,
    camera: str | None = None,
    frame: float | None = None,
    views: list | None = None,
    frames: list[float] | None = None,
    target: list[str] | None = None,
    distance: float | None = None,
    shading: str | None = None,
) -> dict:
    """Capture the GUI Maya viewport or a managed multi-view/multi-frame contact sheet."""
    import maya.cmds as cmds  # lazy: only reachable inside Maya

    if cmds.about(batch=True):
        raise RuntimeError(
            "capture_viewport requires GUI Maya (headless batch mode has no OpenGL 3D viewport)"
        )

    target_path = (Path(output_path).absolute() if output_path else
                   config.get_log_dir() / ("viewport_%s.jpg" % uuid.uuid4().hex))
    fmt, maya_fmt, ext = _capture_format(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    focus = cmds.getPanel(withFocus=True)
    panel = focus
    if not panel or cmds.getPanel(typeOf=panel) != "modelPanel":
        panel = next((p for p in cmds.getPanel(type="modelPanel") or []
                      if cmds.modelEditor(p, query=True, activeView=True)), None)
    if not panel:
        raise RuntimeError("no active Maya model panel")

    old_time = cmds.currentTime(query=True)
    old_camera = cmds.modelPanel(panel, query=True, camera=True)

    managed = any(v is not None for v in (views, frames, target, distance, shading))
    if managed:
        return _capture_managed(
            cmds, panel, focus, old_camera, old_time, target_path, fmt, ext,
            width=width, height=height, camera=camera, frame=frame,
            views=views, frames=frames, target=target, distance=distance, shading=shading,
        )

    def restore_camera():
        if camera or cmds.modelPanel(panel, query=True, camera=True) != old_camera:
            cmds.lookThru(panel, old_camera)

    def restore_time():
        if frame is not None or cmds.currentTime(query=True) != old_time:
            cmds.currentTime(old_time)

    with tempfile.TemporaryDirectory(dir=str(target_path.parent), prefix=".maya-") as tmp:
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
            staged, (w, h), method, actual_camera, actual_frame = _render_active_m3dview(
                cmds, panel, cur_frame, expected_camera, width, height, fmt, maya_fmt, ext, Path(tmp)
            )
        os.replace(staged, target_path)
    meta = {
        "path": str(target_path),
        "format": fmt,
        "width": w,
        "height": h,
        "frame": actual_frame,
        "capture_method": method,
    }
    if actual_camera:
        meta["camera"] = str(actual_camera)
    return meta
