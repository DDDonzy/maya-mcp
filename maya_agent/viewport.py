"""Offscreen VP2 previews of the in-memory scene via Maya's ogsRender.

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
from contextlib import contextmanager, nullcontext
from importlib import import_module
from pathlib import Path

from . import config, protocol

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


def _capture_format(path: Path) -> tuple[str, str]:
    ext = path.suffix.lower()
    if ext == ".png":
        return "png", "png"
    if ext in (".jpg", ".jpeg"):
        return "jpeg", "jpg"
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


def _panel_camera(cmds) -> str:
    panel = cmds.getPanel(withFocus=True)
    if not panel or cmds.getPanel(typeOf=panel) != "modelPanel":
        panel = next((p for p in cmds.getPanel(type="modelPanel") or []
                      if cmds.modelEditor(p, query=True, activeView=True)), None)
    if not panel:
        raise RuntimeError("No active model panel; specify camera or views")
    return cmds.modelPanel(panel, query=True, camera=True)


def _camera_shape(cmds, name: str) -> str:
    # ogsRender can silently use the first available camera for an invalid name.
    if not name or any(c in name for c in ".*?[]"):
        raise ValueError("Expected a literal camera name or DAG path, got %r" % name)
    matches = cmds.ls(name, long=True) or []
    if len(matches) != 1:
        raise ValueError("Camera not found or ambiguous: %r" % name)
    node = matches[0]
    if cmds.nodeType(node) == "camera":
        return node
    shapes = cmds.listRelatives(node, shapes=True, type="camera", noIntermediate=True, fullPath=True) or []
    if len(shapes) != 1:
        raise ValueError("Expected one camera shape under %r" % name)
    return shapes[0]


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


def _view_direction(spec, up_axis: str) -> tuple[float, float, float]:
    if isinstance(spec, str):
        table = _PRESET_DIRS_Z_UP if up_axis == "z" else _PRESET_DIRS_Y_UP
        return _normalize(table[spec])
    return _normalize((float(spec[0]), float(spec[1]), float(spec[2])))


def _grid_layout(count: int, max_w: int, max_h: int) -> tuple[int, int, int, int, int]:
    """Return ``(cols, rows, tile_w, tile_h, gap)`` fitting strictly inside ``max_w x max_h``."""
    if count <= 1:
        return 1, 1, max_w, max_h, 0
    cols, rows = protocol.capture_grid(count)

    if max_w < cols or max_h < rows:
        raise ValueError("width and height are too small for a %dx%d grid" % (cols, rows))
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


def _resolve_target_bounds(cmds, target: list[str] | None, shapes=None, hide: list[str] | None = None) -> dict:
    """Frame resolved instance paths for isolation, otherwise keep normal target semantics."""
    if shapes is not None:
        nodes = list(shapes)
    elif target is not None:
        nodes = []
        for name in target:
            matches = cmds.ls(name, long=True) or []
            if not matches:
                raise ValueError("target node not found: %r" % name)
            nodes.extend(matches)
    else:
        hidden = set(hide or ())
        primary = []
        if "meshes" not in hidden:
            primary.append("mesh")
        if "nurbs_surfaces" not in hidden:
            primary.extend(("nurbsSurface", "subdiv"))
        found = (cmds.ls(type=tuple(primary), visible=True, long=True, noIntermediate=True) or []) if primary else []
        if not found and "ui" not in hidden:
            secondary = []
            if "curves" not in hidden:
                secondary.append("nurbsCurve")
            if "joints" not in hidden:
                secondary.append("joint")
            if "locators" not in hidden:
                secondary.append("locator")
            if secondary:
                found = cmds.ls(type=tuple(secondary), visible=True, long=True, noIntermediate=True) or []
        nodes = []
        for shape in found:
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


def _camera_direction(cmds, shape: str) -> tuple[float, float, float]:
    """Use the camera's direction at the first requested frame, not the original time."""
    transform = shape.rsplit("|", 1)[0]
    mat = cmds.xform(transform, query=True, worldSpace=True, matrix=True)
    return _normalize((float(mat[8]), float(mat[9]), float(mat[10])))


def _compose_tiles(paths, labels, cols: int, rows: int, tile_w: int, tile_h: int,
                   gap: int, bg_rgb: tuple[int, int, int], dest: Path, fmt: str) -> tuple[int, int]:
    """Decode one tile at a time, after leaving the Maya state guard."""
    QtCore, QtGui = _qt_modules()
    canvas_w = cols * tile_w + (cols - 1) * gap
    canvas_h = rows * tile_h + (rows - 1) * gap
    canvas = QtGui.QImage(canvas_w, canvas_h, QtGui.QImage.Format_RGB32)
    if canvas.isNull():
        raise RuntimeError("Could not allocate %dx%d capture canvas" % (canvas_w, canvas_h))
    canvas.fill(QtGui.QColor(28, 28, 28))

    painter = QtGui.QPainter(canvas)
    try:
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
        bg_color = QtGui.QColor(*bg_rgb)
        has_gui = isinstance(QtGui.QGuiApplication.instance(), QtGui.QGuiApplication)
        font = None
        if has_gui:
            font = QtGui.QFont()
            font.setPixelSize(max(10, min(14, tile_h // 24)))
            font.setBold(True)
            painter.setFont(font)

        for idx, path in enumerate(paths):
            tile = QtGui.QImage(str(path))
            if tile.isNull() or (tile.width(), tile.height()) != (tile_w, tile_h):
                raise RuntimeError("Failed to decode ogsRender tile %d" % (idx + 1))
            label = labels[idx]
            col = idx % cols
            row = idx // cols
            x = col * (tile_w + gap)
            y = row * (tile_h + gap)
            painter.fillRect(x, y, tile_w, tile_h, bg_color)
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
    if not ok or not dest.is_file() or _image_size(dest, fmt) != (canvas_w, canvas_h):
        raise RuntimeError("failed to save composed capture image")
    return canvas_w, canvas_h


def _check_evaluation(cmds):
    if cmds.play(query=True, state=True):
        raise RuntimeError("Stop playback before rendering a preview")
    return [panel for panel in cmds.getPanel(type="modelPanel") or []
            if cmds.isolateSelect(panel, query=True, state=True)]


def _check_frame(cmds, expected):
    actual = float(cmds.currentTime(query=True))
    if not math.isclose(actual, expected, rel_tol=0, abs_tol=1e-4):
        raise RuntimeError("frame mismatch (expected %s, got %s)" % (expected, actual))


def _set_frame(cmds, frame):
    if float(cmds.currentTime(query=True)) != frame:
        cmds.currentTime(frame, update=True)
        _check_frame(cmds, frame)


_HIDE_FILTERS = {
    "ui": (
        "UI", "NURBS Curves", "Lights", "Cameras", "Locators", "Joints",
        "IK Handles", "Deformers", "Motion Trails", "Components",
        "Hair Systems", "Follicles", "Misc. UI",
    ),
    "meshes": ("Polygons",),
    "nurbs_surfaces": ("NURBS Surfaces", "Subdiv Surface"),
    "curves": ("NURBS Curves",),
    "joints": ("Joints",),
    "ik_handles": ("IK Handles",),
    "locators": ("Locators",),
    "lights": ("Lights",),
    "cameras": ("Cameras",),
    "deformers": ("Deformers",),
    "dynamics": ("Particles", "Particle Instance", "Fluids", "Strokes", "Hair Systems", "Follicles"),
    "image_planes": ("Image Planes",),
}

_RENDER_SETTINGS = (
    "defaultRenderGlobals.imageFilePrefix", "defaultRenderGlobals.imageFormat",
    "defaultRenderGlobals.currentRenderer",
    "hardwareRenderingGlobals.lightingMode", "hardwareRenderingGlobals.renderMode",
    "hardwareRenderingGlobals.xrayMode", "hardwareRenderingGlobals.xrayJointDisplay",
    "hardwareRenderingGlobals.ssaoEnable", "hardwareRenderingGlobals.multiSampleEnable",
    "hardwareRenderingGlobals.objectTypeFilterValueArray",
    # First use of VP2 can write these even when no flag requests a change.
    "hardwareRenderingGlobals.textureAutoMaxResolution", "hardwareRenderingGlobals.multiSampleCount",
    "hardwareRenderingGlobals.floatingPointRTFormat", "hardwareRenderingGlobals.renderOverrideName",
)


def _norm_attr(value):
    return list(value) if isinstance(value, (list, tuple)) else value


def _set_setting(cmds, plug, value):
    current = _norm_attr(cmds.getAttr(plug))
    if current == value:
        return
    if plug == "hardwareRenderingGlobals.renderOverrideName" and current:
        raise RuntimeError("Refusing to overwrite an unexpected VP2 render override: %s" % current)
    if cmds.connectionInfo(plug, isDestination=True) or cmds.getAttr(plug, lock=True):
        raise RuntimeError("Cannot change locked or driven render setting: " + plug)
    if value is None:
        # A fresh scene has an unset imageFilePrefix. setAttr("") leaves a
        # different value, and setAttr(None) fails on Maya 2023/2024.
        om = import_module("maya.api.OpenMaya")
        om.MSelectionList().add(plug).getPlug(0).setMObject(om.MObject.kNullObj)
    elif isinstance(value, str):
        cmds.setAttr(plug, value, type="string")
    elif isinstance(value, (list, tuple)):
        cmds.setAttr(plug, list(value), type="Int32Array")
    else:
        cmds.setAttr(plug, value)
    if _norm_attr(cmds.getAttr(plug)) != value:
        raise RuntimeError("Maya did not apply %s = %r" % (plug, value))


def _undo_history(cmds):
    return (cmds.undoInfo(query=True), cmds.undoInfo(query=True, undoName=True),
            cmds.undoInfo(query=True, redoName=True))


def _set_undo(cmds, enabled):
    if bool(cmds.undoInfo(query=True, state=True)) != enabled:
        cmds.undoInfo(stateWithoutFlush=enabled)
        if bool(cmds.undoInfo(query=True, state=True)) != enabled:
            raise RuntimeError("Maya did not restore undo recording to %s" % enabled)


def _restore_modified(cmds, dirty, extra_owners=()):
    if cmds.file(query=True, modified=True) == dirty:
        return
    # Do not mark unrelated edits from evaluation or render callbacks as saved.
    if not dirty:
        owners = {plug.partition(".")[0] for plug in _RENDER_SETTINGS} | {"time1"} | set(extra_owners)
        unexpected = set(cmds.dgmodified() or []) - owners
        if unexpected:
            raise RuntimeError("Unexpected scene edits: %s; leaving scene modified" % sorted(unexpected)[:5])
    cmds.file(modified=dirty)
    if cmds.file(query=True, modified=True) != dirty:
        raise RuntimeError("Could not restore the scene modified flag")


@contextmanager
def _capture_state(cmds, old_time, orbit, clear_panels=()):
    """Suspend recording once per request. Always attempt every restore before publishing."""
    dirty = cmds.file(query=True, modified=True)
    scene = cmds.file(query=True, sceneName=True)
    layer = cmds.editRenderLayerGlobals(query=True, currentRenderLayer=True)
    if not dirty and cmds.dgmodified():
        raise RuntimeError("Cannot safely restore a clean scene with residual modified nodes")
    settings = {plug: _norm_attr(cmds.getAttr(plug)) for plug in _RENDER_SETTINGS}
    if settings["hardwareRenderingGlobals.renderOverrideName"]:
        raise RuntimeError("Cannot preview with an existing VP2 render override")
    undo = bool(cmds.undoInfo(query=True, state=True))
    history = _undo_history(cmds) if undo else None
    selection = cmds.ls(selection=True, long=True) or []
    cleared_sets = set()
    cam_tr = None
    failures = []
    error = None

    def restore(label, fn, *args):
        try:
            fn(*args)
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            failures.append("%s: %s" % (label, exc))

    def remove_camera():
        cmds.delete(cam_tr)
        if cmds.objExists(cam_tr):
            raise RuntimeError("temporary camera still exists")

    def restore_selection():
        if (cmds.ls(selection=True, long=True) or []) != selection:
            if selection:
                cmds.select(selection, replace=True, noExpand=True)
            else:
                cmds.select(clear=True)
            if (cmds.ls(selection=True, long=True) or []) != selection:
                raise RuntimeError("selection mismatch")

    def restore_undo():
        _set_undo(cmds, undo)
        if undo and _undo_history(cmds) != history:
            raise RuntimeError("Undo/Redo history changed")

    def verify_scene():
        if cmds.file(query=True, sceneName=True) != scene:
            raise RuntimeError("Scene changed during capture")
        if cmds.editRenderLayerGlobals(query=True, currentRenderLayer=True) != layer:
            raise RuntimeError("Render layer changed during capture")
        _check_frame(cmds, old_time)
        if not failures:
            _restore_modified(cmds, dirty, cleared_sets)

    try:
        _set_undo(cmds, False)
        for panel in clear_panels:
            view_set = cmds.isolateSelect(panel, query=True, viewObjects=True)
            if isinstance(view_set, str) and view_set:
                cleared_sets.add(view_set)
            cmds.isolateSelect(panel, state=False)
        if orbit:
            cam_tr = cmds.createNode("transform", name=":_maya_mcp_cap_" + uuid.uuid4().hex, skipSelect=True)
        yield cam_tr, layer
    except BaseException as exc:
        error = exc
        raise
    finally:
        if cam_tr:
            restore(cam_tr, remove_camera)
        restore("time", _set_frame, cmds, old_time)
        for plug, value in settings.items():
            restore(plug, _set_setting, cmds, plug, value)
        restore("selection", restore_selection)
        restore("undo", restore_undo)
        restore("scene", verify_scene)
        if failures:
            detail = "Capture restore failed: " + "; ".join(failures)
            if error is not None:
                detail += "; original error: %s" % error
            raise RuntimeError(detail) from error


def _setup_orbit_camera(cmds, cam_tr, aspect: float) -> str:
    cmds.createNode("camera", parent=cam_tr, name=":" + cam_tr.lstrip(":") + "Shape", skipSelect=True)
    cam_sh = _camera_shape(cmds, cam_tr)
    cmds.setAttr(cam_sh + ".renderable", False)
    cmds.setAttr(cam_sh + ".focalLength", _FOCAL_LENGTH_MM)
    cmds.setAttr(cam_sh + ".horizontalFilmAperture", _H_APERTURE_INCH)
    cmds.setAttr(cam_sh + ".verticalFilmAperture", _H_APERTURE_INCH / max(aspect, 1e-4))
    cmds.setAttr(cam_sh + ".filmFit", 1)  # Horizontal
    return cam_sh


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


def _object_filter_values(cmds, hide):
    names = cmds.getAttr("hardwareRenderingGlobals.objectTypeFilterNameArray") or []
    if not names:
        return None
    hidden = {"Ornaments"}  # Crashes batch/headless VP2 via missing GUI color table.
    for category in hide or ():
        hidden.update(_HIDE_FILTERS[category])
    return [0 if name in hidden else 1 for name in names]


def _configure_ogs(cmds, shading, hide=None):
    # ogsRender uses VP2 regardless of the project's current production renderer.
    _set_setting(cmds, "defaultRenderGlobals.imageFormat", 32)  # PNG
    values = {
        "lightingMode": 1 if cmds.ls(type="light", visible=True) else 0,
        "renderMode": {"wireframe": 0, "wireframe_on_shaded": 5}.get(shading, 4),
        "xrayMode": shading == "xray",
        "xrayJointDisplay": shading == "xray",
    }
    if shading not in ("wireframe", "xray"):
        values.update(ssaoEnable=True, multiSampleEnable=True)
    filter_vals = _object_filter_values(cmds, hide)
    if filter_vals is not None:
        values["objectTypeFilterValueArray"] = filter_vals
    for attr, value in values.items():
        _set_setting(cmds, "hardwareRenderingGlobals." + attr, value)


def _private_output(path, directory: Path) -> Path:
    if not isinstance(path, str) or not path:
        raise RuntimeError("ogsRender produced no image path; check the VP2 graphics device and context")
    image = Path(path)
    if (directory not in image.parents or ".." in image.parts
            or image.is_symlink() or directory not in image.resolve().parents):
        raise RuntimeError("Refusing ogsRender output outside its private directory: %r" % path)
    return image


def _check_tile(cmds, camera, layer, frame):
    _check_frame(cmds, frame)
    if not cmds.objExists(camera) or cmds.nodeType(camera) != "camera":
        raise RuntimeError("Camera disappeared: %s" % camera)
    actual = cmds.editRenderLayerGlobals(query=True, currentRenderLayer=True)
    if actual != layer:
        raise RuntimeError("Render layer mismatch (expected %s, got %s)" % (layer, actual))


def _render_tile(cmds, camera, layer, frame, width, height, directory: Path, *, draw) -> Path:
    directory.mkdir()
    # Without these tokens Maya can prepend a project-relative camera/layer
    # folder even to an absolute prefix. GUI renders use the preview path.
    prefix = directory / "preview_<Camera>_<RenderLayer>"
    _set_setting(cmds, "defaultRenderGlobals.imageFilePrefix", prefix.as_posix())
    path_flag = "fullPath" if cmds.about(batch=True) else "fullPathTemp"
    paths = cmds.renderSettings(camera=camera, layer=layer, firstImageName=True, **{path_flag: True})
    if not isinstance(paths, (tuple, list)) or not paths:
        raise RuntimeError("Could not determine the ogsRender output location")
    for path in paths:
        if _private_output(path, directory).exists():
            raise RuntimeError("Refusing to overwrite an existing ogsRender intermediate")
    _check_tile(cmds, camera, layer, frame)
    with draw:
        out = cmds.ogsRender(camera=camera, layer=layer, width=width, height=height,
                             currentFrame=True, noRenderView=True)
    _check_tile(cmds, camera, layer, frame)
    image = _private_output(out, directory)
    if not image.is_file() or _png_size(image) != (width, height):
        raise RuntimeError("Missing or wrong-sized ogsRender image; expected %dx%d" % (width, height))
    return image


def _render_tiles(cmds, scratch, times, shape, *, old_time, views, target, isolate,
                  distance, shading, hide, bg_rgb, tile_w, tile_h, clear_panels=()):
    isolation = import_module(".viewport_isolate", __package__) if isolate else None
    orbit = views is not None or target is not None or distance is not None
    paths = []
    bounds = None
    with _capture_state(cmds, old_time, orbit, clear_panels=clear_panels) as (cam_tr, layer):
        for idx, job_frame in enumerate(times):
            try:
                # Evaluate without a filter. Visibility can animate even when framing stays fixed.
                _set_frame(cmds, job_frame)
                draw_nodes, bound_nodes = isolation.visible_targets(target) if isolate else (None, None)
                if idx == 0:
                    if orbit:
                        aspect = tile_w / float(tile_h)
                        up_axis = cmds.upAxis(query=True, axis=True)
                        bounds = _resolve_target_bounds(cmds, target, bound_nodes, hide=hide)
                        directions = ([_view_direction(v, up_axis) for v in views] if views else
                                      [_camera_direction(cmds, shape)])
                        shape = _setup_orbit_camera(cmds, cam_tr, aspect)
                    _configure_ogs(cmds, shading, hide=hide)
                if orbit:
                    direction = directions[idx] if len(directions) > 1 else directions[0]
                    _aim_orbit_camera(cmds, cam_tr, shape, bounds, direction, distance, up_axis, aspect)
                draw = isolation.draw_only(draw_nodes, bg_rgb=bg_rgb) if isolate else nullcontext()
                paths.append(_render_tile(cmds, shape, layer, job_frame, tile_w, tile_h,
                                          scratch / str(idx), draw=draw))
            except Exception as exc:
                camera_info = "camera %s, " % shape if shape else ""
                raise RuntimeError("ogsRender tile %d (%sframe %s): %s" %
                                   (idx + 1, camera_info, job_frame, exc)) from exc
    return paths, bounds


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
    isolate: bool = False,
    distance: float | None = None,
    shading: str | None = None,
    hide: list[str] | None = None,
) -> dict:
    """Render one camera preview or a contact sheet on the current Maya main thread."""
    import maya.cmds as cmds  # lazy: only reachable inside Maya

    protocol.validate_isolate(isolate, target)
    target_path = (Path(output_path).absolute() if output_path else
                   config.get_log_dir() / ("viewport_%s.jpg" % uuid.uuid4().hex))
    fmt, ext = _capture_format(target_path)
    clear_panels = ()
    if cmds.about(batch=True):
        if camera is None and views is None:
            views = ["three_quarter"]
    else:
        clear_panels = tuple(_check_evaluation(cmds))
        if camera is None and views is None:
            camera = _panel_camera(cmds)

    shape = _camera_shape(cmds, camera) if views is None else None
    old_time = float(cmds.currentTime(query=True))
    base_frame = old_time if frame is None else float(frame)
    times = [float(f) for f in frames] if frames else [base_frame] * (len(views) if views else 1)
    labels = protocol.capture_labels(views, times if frames else None)
    cols, rows, tile_w, tile_h, gap = _grid_layout(len(times), width, height)
    bg = {"wireframe": 148, "xray": 132}.get(shading, 40)

    # Raw images never use the project directory. Stage the final image on the
    # destination filesystem so os.replace is atomic even across volumes.
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=str(target_path.parent), prefix=".maya-") as tmp:
        staged = Path(tmp) / ("preview." + ext)
        with tempfile.TemporaryDirectory(prefix="maya-ogs-") as scratch:
            paths, bounds = _render_tiles(
                cmds, Path(scratch).resolve(), times, shape, old_time=old_time, views=views,
                target=target, isolate=isolate, distance=distance, shading=shading, hide=hide,
                bg_rgb=(bg, bg, bg), tile_w=tile_w, tile_h=tile_h, clear_panels=clear_panels,
            )
            w, h = _compose_tiles(paths, labels, cols, rows, tile_w, tile_h, gap, (bg, bg, bg), staged, fmt)
        os.replace(staged, target_path)

    meta = dict(path=str(target_path), format=fmt, width=w, height=h, capture_method="ogs_vp2")
    if isolate:
        meta["isolate"] = True
    if frames:
        meta["frames"] = times
    else:
        meta["frame"] = base_frame
    if bounds is None:
        meta["camera"] = camera
    if shading is not None:
        meta["shading"] = shading
    if hide:
        meta["hide"] = list(hide)
    if len(paths) > 1:
        meta.update(grid=[cols, rows], tiles=labels)
        if not frames:
            # Two different direction vectors can have identical rounded tile labels.
            meta["views"] = views
    if bounds is not None:
        meta["framed_count"] = bounds["framed_count"]
        if bounds["bbox"] is not None:
            meta.update(bbox=bounds["bbox"], size=bounds["size"], center=bounds["center"])
    return meta
