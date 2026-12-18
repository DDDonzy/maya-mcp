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
    try:
        return om.MSelectionList().add(matches[0]).getDagPath(0)
    except (TypeError, RuntimeError) as exc:
        raise ValueError("Isolation target must be a DAG node: %r" % name) from exc


def _is_drawable_transform(path):
    return path.hasFn(om.MFn.kJoint) or path.hasFn(om.MFn.kIkHandle)


def _sole_parent_transform(shape_path):
    """Return parent transform when safe so VP2 does not drop joints/locators mixed with shapes."""
    if shape_path.length() <= 1:
        return None
    parent = om.MDagPath(shape_path)
    parent.pop()
    if not parent.hasFn(om.MFn.kTransform) or _is_drawable_transform(parent):
        return None
    shape_name = shape_path.fullPathName()
    for i in range(parent.childCount()):
        sibling = om.MDagPath(parent)
        sibling.push(parent.child(i))
        if sibling.fullPathName() == shape_name:
            continue
        if sibling.hasFn(om.MFn.kTransform):
            if sibling.isVisible():
                return None
        elif not om.MFnDagNode(sibling).isIntermediateObject and sibling.isVisible():
            return None
    return parent


def visible_targets(target):
    """Resolve visible DAG draw/framing paths for any drawable Maya type, never active selection."""
    draw = {}
    bounds = {}
    for name in dict.fromkeys(target):
        root = _root(name)
        found = False
        if not root.hasFn(om.MFn.kTransform):
            if not om.MFnDagNode(root).isIntermediateObject:
                found = True
                if root.isVisible():
                    bounds[root.fullPathName()] = root
                    owner = _sole_parent_transform(root)
                    draw_path = owner if owner is not None else root
                    draw[draw_path.fullPathName()] = draw_path
        else:
            pending = [root]
            while pending:
                path = pending.pop()
                if path.hasFn(om.MFn.kTransform):
                    if _is_drawable_transform(path):
                        found = True
                        if path.isVisible():
                            key = path.fullPathName()
                            draw[key] = path
                            bounds[key] = path
                    for i in range(path.childCount()):
                        child = om.MDagPath(path)
                        child.push(path.child(i))
                        pending.append(child)
                elif not om.MFnDagNode(path).isIntermediateObject:
                    found = True
                    if path.isVisible():
                        bounds[path.fullPathName()] = path
                        # When targeting a transform subtree, using the shape's transform avoids
                        # VP2 dropping joints/locators when mixed with shape paths in one set.
                        parent = om.MDagPath(path)
                        parent.pop()
                        draw_path = parent if parent.length() > 0 and parent.hasFn(om.MFn.kTransform) else path
                        draw[draw_path.fullPathName()] = draw_path
        if not found:
            raise ValueError("Isolation target has no drawable DAG object: %r" % name)
    if not draw:
        raise ValueError("No visible object in isolation target")
    return draw, bounds


# Backwards-compatible alias
visible_shapes = visible_targets


class _Scene(vp.MSceneRender):
    def __init__(self, shapes, clear_rgb=(0.02, 0.02, 0.02)):
        super().__init__("mayaMcpScene")
        self.members = om.MSelectionList()
        for path in shapes.values():
            self.members.add(path)
        if not shapes or self.members.length() != len(shapes):
            raise RuntimeError("Could not build the complete VP2 isolation set")
        # Opaque alpha=1 preserves VP2 UI lines (joints/locators) that write RGB without alpha.
        self._clear_rgba = [float(clear_rgb[0]), float(clear_rgb[1]), float(clear_rgb[2]), 1.0]
        self.applied = False

    def objectSetOverride(self):
        self.applied = True
        return self.members

    def clearOperation(self):
        self.mClearOperation.setMask(vp.MClearOperation.kClearAll)
        self.mClearOperation.setOverridesColors(True)
        self.mClearOperation.setClearGradient(False)
        self.mClearOperation.setClearColor(self._clear_rgba)
        return self.mClearOperation


class _Draw(vp.MRenderOverride):
    def __init__(self, shapes, clear_rgb=(0.02, 0.02, 0.02)):
        super().__init__("mayaMcpIsolate_" + uuid4().hex)
        self.scene = _Scene(shapes, clear_rgb=clear_rgb)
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
def draw_only(shapes, *, bg_rgb=(40, 40, 40)):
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
    if any(path.hasFn(om.MFn.kJoint) for path in shapes.values()):
        # VP2 can drop consolidated joint draw items across repeated MRenderOverride cycles.
        cmds.ogs(reset=True)
    clear_rgb = tuple(c / 255.0 for c in bg_rgb)
    draw = _Draw(shapes, clear_rgb=clear_rgb)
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
