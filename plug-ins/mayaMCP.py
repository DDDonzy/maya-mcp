"""Maya plug-in entry point. Auto-loading creates the button, not a server."""

import sys
from pathlib import Path
from runpy import run_path

from maya import OpenMayaMPx, cmds, utils

_button = None


def _mount():
    if _button is None:
        return
    try:
        _button.mount()
    except Exception as exc:
        _button.remove()
        cmds.warning("Maya MCP button unavailable: %s" % exc)


def initializePlugin(plugin):
    global _button
    fn = OpenMayaMPx.MFnPlugin(plugin, "Maya MCP", "1.0", "Any")
    if cmds.about(batch=True) or _button is not None:
        return
    # Maya's plug-in loader does not always populate __file__.
    path = Path(fn.loadPath())
    if not path.is_absolute():
        path = Path(initializePlugin.__code__.co_filename)
    here = path if path.is_dir() else path.parent
    root = str(here.parent)
    sys.path.insert(0, root)
    try:
        ui = run_path(str(here / "ui.py"))
    finally:
        sys.path.remove(root)
    view = run_path(str(here / "status_button.py"))
    _button = ui["BridgeButton"](view["StatusButton"])
    utils.executeDeferred(_mount)


def uninitializePlugin(plugin):
    global _button
    if _button is not None:
        _button.remove()
        _button = None
