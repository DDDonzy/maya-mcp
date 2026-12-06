"""In-Maya viewport screenshot capture for maya_agent.

Standard library only at import; ``maya.*`` modules are imported lazily inside
:func:`capture_active_viewport` so the package imports cleanly outside Maya.
Executes inside its own function scope rather than ``__main__``, leaving zero
temporary variables in Maya's Script Editor namespace.
"""

from __future__ import annotations

import glob
import os
import tempfile
import time
from pathlib import Path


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

    if output_path is None:
        out_dir = Path(tempfile.gettempdir()) / "maya-agent"
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / ("viewport_%d.png" % int(time.time() * 1000))
    else:
        target = Path(output_path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)

    out_str = str(target).replace("\\", "/")
    w, h = int(width), int(height)

    if frame is not None:
        cmds.currentTime(frame)
    cur_frame = float(cmds.currentTime(query=True))

    if camera:
        cmds.lookThru(camera)
    cmds.refresh(force=True)

    if os.path.exists(out_str):
        os.remove(out_str)

    pb_err = None
    try:
        cmds.playblast(
            frame=[cur_frame],
            format="image",
            compression="png",
            completeFilename=out_str,
            widthHeight=[w, h],
            viewer=False,
            showOrnaments=True,
            offScreen=True,
            percent=100,
        )
    except Exception as exc:  # noqa: BLE001
        pb_err = exc

    if not os.path.isfile(out_str):
        stem, ext = os.path.splitext(out_str)
        matches = sorted(glob.glob(stem + ".*" + ext))
        if matches:
            os.replace(matches[0], out_str)

    if not os.path.isfile(out_str):
        try:
            import maya.OpenMaya as om1
            import maya.OpenMayaUI as omui

            view = omui.M3dView.active3dView()
            view.refresh(False, True)
            img = om1.MImage()
            view.readColorBuffer(img, True)
            img.writeToFile(out_str, "png")
        except Exception as fb_exc:  # noqa: BLE001
            raise RuntimeError(
                "viewport capture failed (playblast: %s; M3dView: %s)" % (pb_err, fb_exc)
            )

    return {
        "path": os.path.abspath(out_str),
        "width": w,
        "height": h,
        "frame": cur_frame,
    }
