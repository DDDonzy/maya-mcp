"""Maya-only draw filter, loaded on demand for isolated ogsRender tiles."""

from contextlib import contextmanager
from uuid import uuid4

import maya.api.OpenMaya as om
import maya.api.OpenMayaRender as vp
import maya.cmds as cmds


_SLOT = "hardwareRenderingGlobals.renderOverrideName"
_renderer = vp.MRenderer
_registered = None  # Keep Python callbacks alive until VP2 confirms deregistration.


def _root(name):
    # Even a full path with allPaths=True can return the other instances.
    paths = cmds.ls(name, long=True, allPaths=True) or []
    if name.startswith("|"):
        matches = [p for p in paths if p == name]
    else:
        matches = [p for p in paths if p.endswith("|" + name.lstrip(":"))]
    if len(matches) != 1:
        raise ValueError("Isolation target not found or ambiguous: %r; specify one full DAG path" % name)
    return om.MSelectionList().add(matches[0]).getDagPath(0)


def visible_shapes(target):
    """Resolve the same instance paths for framing and drawing, never the active selection."""
    shapes = {}
    for name in dict.fromkeys(target):
        pending = [_root(name)]
        supported = False
        while pending:
            path = pending.pop()
            if path.hasFn(om.MFn.kTransform):
                for i in range(path.childCount()):
                    child = om.MDagPath(path)
                    child.push(path.child(i))
                    pending.append(child)
            elif path.hasFn(om.MFn.kMesh) or path.hasFn(om.MFn.kNurbsSurface):
                supported = True
                if path.isVisible() and not om.MFnDagNode(path).isIntermediateObject:
                    shapes[path.fullPathName()] = path
        if not supported:
            raise ValueError("Isolation target has no mesh or NURBS surface: %r" % name)
    if not shapes:
        raise ValueError("No visible mesh or NURBS surface in isolation target")
    return shapes


class _Scene(vp.MSceneRender):
    def __init__(self, shapes):
        super().__init__("mayaMcpScene")
        self.members = om.MSelectionList()
        for path in shapes.values():
            self.members.add(path)
        if not shapes or self.members.length() != len(shapes):
            raise RuntimeError("Could not build the complete VP2 isolation set")
        self.applied = False

    def objectSetOverride(self):
        self.applied = True
        return self.members

    def clearOperation(self):
        self.mClearOperation.setMask(vp.MClearOperation.kClearAll)
        self.mClearOperation.setOverridesColors(True)
        self.mClearOperation.setClearGradient(False)
        self.mClearOperation.setClearColor([0.0, 0.0, 0.0, 0.0])
        return self.mClearOperation


class _Draw(vp.MRenderOverride):
    def __init__(self, shapes):
        super().__init__("mayaMcpIsolate_" + uuid4().hex)
        self.scene = _Scene(shapes)
        self.operations = (self.scene, vp.MPresentTarget("mayaMcpPresent"))
        self.index = 0

    def uiName(self):
        return "Temporary Maya MCP preview"

    def supportedDrawAPIs(self):
        return _renderer.kOpenGL | _renderer.kOpenGLCoreProfile | _renderer.kDirectX11

    def startOperationIterator(self):
        self.index = 0
        return True

    def renderOperation(self):
        return self.operations[self.index] if self.index < len(self.operations) else None

    def nextRenderOperation(self):
        self.index += 1
        return self.index < len(self.operations)


def _release(draw):
    global _registered
    name = draw.name()
    if _renderer.renderOverrideName() == name:
        if not _renderer.setRenderOverrideName("") or _renderer.renderOverrideName() == name:
            raise RuntimeError("Failed to deactivate VP2 isolation")
    if _renderer.findRenderOverride(name) is not None:
        _renderer.deregisterOverride(draw)
        if _renderer.findRenderOverride(name) is not None:
            raise RuntimeError("VP2 retained the temporary isolation override")
    _registered = None
    if _renderer.renderOverrideName() or cmds.getAttr(_SLOT):
        raise RuntimeError("VP2 render override changed during isolation")


@contextmanager
def draw_only(shapes):
    """Own the batch override just for the draw, never across a time change."""
    global _registered
    if (cmds.getAttr(_SLOT, lock=True) or cmds.connectionInfo(_SLOT, isDestination=True)
            or cmds.referenceQuery("hardwareRenderingGlobals", isNodeReferenced=True)):
        raise RuntimeError("Cannot use a locked, driven or referenced VP2 override slot")
    # In a fresh standalone Maya, VP2 must be initialized before registration.
    if not _renderer.drawAPI():
        raise RuntimeError("No VP2 graphics device available for isolation")
    if _registered is not None or _renderer.renderOverrideName() or cmds.getAttr(_SLOT):
        raise RuntimeError("Cannot replace an existing VP2 render override")
    draw = _Draw(shapes)
    _registered = draw
    try:
        _renderer.registerOverride(draw)
        if not _renderer.setRenderOverrideName(draw.name()) or _renderer.renderOverrideName() != draw.name():
            raise RuntimeError("VP2 did not activate isolation")
        yield
        if not draw.scene.applied or _renderer.renderOverrideName() != draw.name():
            raise RuntimeError("VP2 did not apply isolation; discarding image")
    finally:
        _release(draw)
