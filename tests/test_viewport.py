import base64
import json
import struct
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock

import mcp_server
from maya_agent import __version__, viewport
from tests.support import OfflineCase


requires_qt = skipUnless(find_spec("PySide2") or find_spec("PySide6"), "image composition requires PySide2 or PySide6")


def png(width, height):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\0" * ((width + 1) * height))) + chunk(b"IEND", b""))


def jpeg(width, height):
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    sos = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + sof0 + sos + b"\x00\xff\x00\x01" + b"\xff\xd9"


class Viewport(OfflineCase):
    def setUp(self):
        super().setUp()
        self.bridge = self.attach()
        self.target = self.tmp / "pose.png"
        self.backup = self.tmp / "pose.backup.png"
        self.target.write_bytes(b"old")
        self.backup.write_bytes(png(1, 1))
        self.params = dict(output_path=str(self.target), session_id=self.bridge.session_id,
                           width=160, height=96, frame=100.125, camera="shot")
        self.frame, self.undo, self.redo, self.dirty = 3.5, True, "Move", False
        self.selection = ["|Hero_GRP|body.vtx[1:3]"]
        self.cameras = {"|persp": "|persp|perspShape", "|shot": "|shot|shotShape"}
        self.filter_names = [
            "NURBS Curves", "NURBS Surfaces", "Polygons", "Subdiv Surface",
            "Particles", "Particle Instance", "Fluids", "Strokes", "Image Planes",
            "UI", "Lights", "Cameras", "Locators", "Joints", "IK Handles",
            "Deformers", "Motion Trails", "Components", "Hair Systems", "Follicles",
            "Misc. UI", "Ornaments",
        ]
        self.default_filter_vals = [0, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
        self.original = {
            "defaultRenderGlobals.currentRenderer": "arnold",
            "defaultRenderGlobals.imageFormat": 8,
            "defaultRenderGlobals.imageFilePrefix": "project/beauty",
            "hardwareRenderingGlobals.lightingMode": 1,
            "hardwareRenderingGlobals.renderMode": 1,
            "hardwareRenderingGlobals.xrayMode": False,
            "hardwareRenderingGlobals.xrayJointDisplay": False,
            "hardwareRenderingGlobals.ssaoEnable": False,
            "hardwareRenderingGlobals.multiSampleEnable": False,
            "hardwareRenderingGlobals.objectTypeFilterValueArray": list(self.default_filter_vals),
            "hardwareRenderingGlobals.multiSampleCount": 8,
            "hardwareRenderingGlobals.textureAutoMaxResolution": 2048,
            "hardwareRenderingGlobals.floatingPointRTFormat": 1,
            "hardwareRenderingGlobals.renderOverrideName": "",
        }
        self.attrs = {k: list(v) if isinstance(v, list) else v for k, v in self.original.items()}
        self.rendered = []
        self.images = []
        self.observed_render_attrs = []
        self.panel_isolated = {"modelPanel4": False}
        c = self.cmds
        c.getPanel.side_effect = lambda **kw: (
            "editor" if "withFocus" in kw else "scriptedPanel" if "typeOf" in kw else ["modelPanel4"])
        c.modelEditor.return_value = True
        c.modelPanel.return_value = "persp"
        c.play.return_value = False
        c.isolateSelect.side_effect = self._isolate_select
        c.upAxis.return_value = "y"
        c.currentTime.side_effect = lambda *a, **kw: setattr(self, "frame", a[0]) if a else self.frame
        c.file.side_effect = lambda **kw: (
            "" if kw.get("sceneName") else self.dirty if kw.get("query") else setattr(self, "dirty", kw["modified"]))
        c.dgmodified.return_value = []
        c.undoInfo.side_effect = self._undo_info
        c.ls.side_effect = self._ls
        c.nodeType.side_effect = lambda n: "camera" if n in self.cameras.values() else "transform"
        c.listRelatives.side_effect = lambda n, **kw: [self.cameras[n]] if n in self.cameras else []
        c.objExists.side_effect = lambda n: bool(self._ls(n))
        c.select.side_effect = lambda nodes=None, **kw: setattr(self, "selection", nodes or [])
        c.createNode.side_effect = self._create
        c.delete.side_effect = lambda n: self.cameras.pop("|" + n)
        c.exactWorldBoundingBox.return_value = [-2.0, 0.0, -1.5, 2.0, 6.0, 1.5]
        c.getAttr.side_effect = self._get_attr
        c.setAttr.side_effect = self._set_attr
        c.connectionInfo.return_value = False
        c.editRenderLayerGlobals.return_value = "defaultRenderLayer"
        c.renderSettings.side_effect = self._predict
        c.ogsRender.side_effect = self._render

    def _isolate_select(self, panel, **kw):
        if kw.get("query"):
            if kw.get("viewObjects"):
                return panel + "ViewSelectedSet"
            return self.panel_isolated.get(panel, False)
        self.assertFalse(self.undo)
        self.panel_isolated[panel] = bool(kw["state"])

    def _get_attr(self, plug, **kw):
        if kw.get("lock"):
            return False
        if plug == "hardwareRenderingGlobals.objectTypeFilterNameArray":
            return list(self.filter_names)
        val = self.attrs[plug]
        return list(val) if isinstance(val, list) else val

    def _ls(self, name=None, **kw):
        if kw.get("selection"):
            return list(self.selection)
        if name is None:
            return []
        nodes = list(self.cameras) + list(self.cameras.values()) + ["|Hero_GRP"]
        return [n for n in nodes if n and (n == name or n.endswith("|" + name))]

    def _create(self, kind, name, skipSelect, parent=None):
        self.assertTrue(skipSelect)
        self.assertFalse(self.undo)
        name = name.lstrip(":")
        if kind == "transform":
            self.cameras["|" + name] = None
        else:
            self.cameras["|" + parent] = "|%s|%s" % (parent, name)
        return name

    def _undo_info(self, **kw):
        if kw.get("query"):
            if kw.get("state"):
                return self.undo
            if kw.get("redoName"):
                return self.redo
            return "Rotate" if kw.get("undoName") else 12
        self.undo = kw["stateWithoutFlush"]

    def _set_attr(self, plug, value, **kw):
        self.assertFalse(self.undo)
        self.dirty = True
        if isinstance(value, list):
            self.assertEqual(kw.get("type"), "Int32Array")
            value = list(value)
        if plug in self.attrs:
            self.attrs[plug] = value

    def _predict(self, **kw):
        prefix = self.attrs["defaultRenderGlobals.imageFilePrefix"]
        name = prefix.replace("<Camera>", "shot").replace("<RenderLayer>", "masterLayer")
        return [name + ("_tmp.png" if kw.get("fullPathTemp") else ".png")]

    def _render(self, **kw):
        self.assertFalse(self.undo)
        self.assertTrue(kw["currentFrame"] and kw["noRenderView"])
        self.assertEqual(kw["layer"], "defaultRenderLayer")
        self.assertIn(kw["camera"], self.cameras.values())
        self.assertEqual(self.attrs["defaultRenderGlobals.imageFormat"], 32)
        self.assertEqual(self.attrs["defaultRenderGlobals.currentRenderer"], "arnold")
        self.observed_render_attrs.append({
            "renderMode": self.attrs["hardwareRenderingGlobals.renderMode"],
            "filter": dict(zip(self.filter_names, self.attrs["hardwareRenderingGlobals.objectTypeFilterValueArray"])),
        })
        self.attrs["hardwareRenderingGlobals.textureAutoMaxResolution"] = 32768
        self.rendered.append(self.frame)
        path = Path(self._predict(**self.cmds.renderSettings.call_args[1])[0])
        self.images.append(path)
        path.write_bytes(png(kw["width"], kw["height"]))
        return str(path)

    def assert_restored(self, *, undo=True, dirty=False):
        self.assertEqual((self.frame, self.undo, self.dirty), (3.5, undo, dirty))
        self.assertEqual(self.attrs, self.original)
        self.assertEqual(self.selection, ["|Hero_GRP|body.vtx[1:3]"])
        self.assertEqual(set(self.cameras), {"|persp", "|shot"})
        self.cmds.lookThru.assert_not_called()
        self.cmds.setFocus.assert_not_called()
        self.cmds.refresh.assert_not_called()
        self.cmds.workspace.assert_not_called()
        self.maya.OpenMayaUI.M3dView.assert_not_called()
        self.assertTrue(all(not p.parent.exists() for p in self.images))
        self.assertEqual(self.backup.read_bytes(), png(1, 1))
        self.assertEqual(list(self.tmp.glob(".maya-*")), [])

    def test_exception_after_write_restores_selection_time_and_settings(self):
        def partial(**kw):
            self._render(**kw)
            self.frame, self.selection = 0, []
            raise RuntimeError("interrupted")
        self.cmds.ogsRender.side_effect = partial
        error = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("interrupted", error["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_missing_or_invalid_result_keeps_target_and_siblings(self):
        corrupt = bytearray(png(2, 2))
        corrupt[44] ^= 1
        for content in (None, b"", png(2, 2)[:-3], corrupt, jpeg(2, 2), png(2, 2)):
            def bad(**kw):
                path = Path(self._predict()[0])
                self.images.append(path)
                if content is not None:
                    path.write_bytes(content)
                return str(path)
            self.cmds.ogsRender.side_effect = bad
            failure = self.tool("maya_capture_viewport", error=True, **self.params)
            self.assertIn("tile 1", failure["error"])
            self.assertEqual(self.target.read_bytes(), b"old")
            self.assert_restored()

    def test_foreign_output_is_rejected_before_render_and_on_return(self):
        self.cmds.renderSettings.side_effect = None
        self.cmds.renderSettings.return_value = [str(self.backup)]
        err = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("outside", err["error"])
        self.cmds.ogsRender.assert_not_called()
        self.cmds.renderSettings.side_effect = self._predict
        self.cmds.ogsRender.side_effect = lambda **kw: str(self.backup)
        err = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("outside", err["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_reusing_an_earlier_tile_cannot_publish_a_mislabeled_strip(self):
        self.cmds.ogsRender.side_effect = lambda **kw: str(self.images[0]) if self.images else self._render(**kw)
        err = self.tool("maya_capture_viewport", error=True, output_path=str(self.target), frames=[1, 12])
        self.assertIn("tile 2", err["error"])
        self.assertIn("outside", err["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    @requires_qt
    def test_single_png_uses_a_named_camera_at_native_size_and_optional_inline_image(self):
        for name, embed in (("shot", None), ("shotShape", False), ("|shot|shotShape", True)):
            args = dict(self.params, camera=name)
            if embed is not None:
                args["return_image"] = embed
            want_inline = True if embed is None else embed
            result = mcp_server._call_tool("maya_capture_viewport", args)
            self.assertNotIn("isError", result)
            content = result["content"]
            self.assertEqual(len(content), 2 if want_inline else 1)
            self.assertEqual(json.loads(content[0]["text"]),
                             dict(path=str(self.target), format="png", width=160, height=96, frame=100.125,
                                  camera=name, capture_method="ogs_vp2",
                                  session_id=self.bridge.session_id))
            if want_inline:
                self.assertEqual(content[1]["mimeType"], "image/png")
                self.assertEqual(base64.b64decode(content[1]["data"]), self.target.read_bytes())
            self.assertEqual(viewport._png_size(self.target), (160, 96))
            self.assertEqual(self.cmds.ogsRender.call_args[1]["camera"], "|shot|shotShape")
            self.assert_restored()
        self.assertEqual(len(set(self.images)), 3)
        self.assertEqual(self.rendered, [100.125] * 3)
        self.cmds.modelPanel.assert_not_called()
        self.cmds.createNode.assert_not_called()

    @requires_qt
    def test_default_gui_jpeg_uses_active_camera_without_switching_panels(self):
        self.attach(mode="headless")
        res = mcp_server._call_tool("maya_capture_viewport", {})
        meta = json.loads(res["content"][0]["text"])
        self.assertEqual(meta["session_id"], self.bridge.session_id)
        self.assertEqual(meta["camera"], "persp")
        self.assertTrue(meta["path"].endswith(".jpg"))
        self.assertEqual((meta["format"], meta["width"], meta["height"], meta["capture_method"]),
                         ("jpeg", 1280, 720, "ogs_vp2"))
        self.assertEqual(viewport._jpeg_size(Path(meta["path"])), (1280, 720))
        self.assertEqual(res["content"][1]["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(res["content"][1]["data"]), Path(meta["path"]).read_bytes())
        self.assertEqual(self.cmds.ogsRender.call_args[1]["camera"], "|persp|perspShape")
        self.assertTrue(self.cmds.renderSettings.call_args[1]["fullPathTemp"])
        self.assertNotEqual(meta["path"], self.tool("maya_capture_viewport")["path"])
        self.assert_restored()

    def test_unsupported_extensions_are_rejected_before_render(self):
        for bad in ("preview.bmp", "preview.gif", "preview.webp", "noext"):
            err = self.tool("maya_capture_viewport", error=True,
                            session_id=self.bridge.session_id, output_path=str(self.tmp / bad))
            self.assertEqual((err["error_code"], err["execution_state"]), ("bad_request", "not_started"))
        self.cmds.ogsRender.assert_not_called()

    def test_missing_ambiguous_and_non_camera_inputs_do_not_render_first_available_camera(self):
        self.cameras["|group|shot"] = "|group|shot|otherShape"
        for name in ("missing", "shot", "Hero_GRP", "persp*"):
            error = self.tool("maya_capture_viewport", error=True, **dict(self.params, camera=name, distance=4))
            self.assertIn("camera", error["error"].lower())
        self.cmds.modelEditor.return_value = False
        error = self.tool("maya_capture_viewport", error=True)
        self.assertIn("specify camera or views", error["error"])
        self.cmds.ogsRender.assert_not_called()
        self.cmds.setAttr.assert_not_called()
        self.cmds.createNode.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old")

    @requires_qt
    def test_gui_playback_fails_and_active_ctrl1_is_cleared_without_restore(self):
        self.cmds.play.return_value = True
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("playback", failure["error"])
        self.cmds.ogsRender.assert_not_called()
        self.cmds.currentTime.assert_not_called()
        self.cmds.undoInfo.assert_not_called()
        self.assert_restored()

        self.cmds.play.return_value = False
        self.panel_isolated["modelPanel4"] = True
        self.cmds.dgmodified.side_effect = [[], ["defaultRenderGlobals", "modelPanel4ViewSelectedSet"]]
        meta = self.tool("maya_capture_viewport", **self.params)
        self.assertEqual(meta["capture_method"], "ogs_vp2")
        self.assertFalse(self.panel_isolated["modelPanel4"])
        self.assert_restored()

    @requires_qt
    def test_textured_modes_default_full_vp2_display_and_hide_categories(self):
        # Default shows all 21 non-Ornaments types with textured renderMode=4.
        meta = self.tool("maya_capture_viewport", **self.params)
        self.assertNotIn("hide", meta)
        obs = self.observed_render_attrs[-1]
        self.assertEqual(obs["renderMode"], 4)
        self.assertEqual(obs["filter"]["Ornaments"], 0)
        self.assertTrue(all(v == 1 for k, v in obs["filter"].items() if k != "Ornaments"))
        self.assert_restored()

        # wireframe_on_shaded uses renderMode=5; hide=["ui"] hides helpers and keeps geometry.
        status, cli_meta = self.cli("capture_viewport", "--session-id", self.bridge.session_id,
                                    "--camera", "shot", "--shading", "wireframe_on_shaded",
                                    "--hide", "ui", "--hide", "lights", "--output", str(self.target))
        self.assertEqual(status, 0, cli_meta)
        self.assertEqual(cli_meta["hide"], ["ui", "lights"])
        obs = self.observed_render_attrs[-1]
        self.assertEqual(obs["renderMode"], 5)
        self.assertEqual(obs["filter"]["Polygons"], 1)
        self.assertEqual(obs["filter"]["NURBS Surfaces"], 1)
        self.assertEqual(obs["filter"]["Joints"], 0)
        self.assertEqual(obs["filter"]["NURBS Curves"], 0)
        self.assertEqual(obs["filter"]["Lights"], 0)
        self.assertEqual(obs["filter"]["Ornaments"], 0)
        self.assert_restored()

        # Hiding meshes alone leaves joints/curves/lights visible and skips meshes when auto-framing.
        meta = self.tool("maya_capture_viewport", views=["front"], hide=["meshes", "nurbs_surfaces"],
                         output_path=str(self.target), session_id=self.bridge.session_id)
        self.assertEqual(meta["hide"], ["meshes", "nurbs_surfaces"])
        obs = self.observed_render_attrs[-1]
        self.assertEqual(obs["filter"]["Polygons"], 0)
        self.assertEqual(obs["filter"]["NURBS Surfaces"], 0)
        self.assertEqual(obs["filter"]["Subdiv Surface"], 0)
        self.assertEqual(obs["filter"]["Joints"], 1)
        self.assertEqual(obs["filter"]["NURBS Curves"], 1)
        self.assert_restored()

    def test_isolation_cannot_bypass_a_version_mismatch_with_a_feature_flag(self):
        status, legacy = self.bridge.handle_health()
        legacy.update(server_version="2.1.0", capture_isolate=True)
        self.request.side_effect = [(status, legacy)]
        error = self.tool("maya_capture_viewport", error=True, target=["Hero_GRP"], isolate=True, **self.params)
        self.assertEqual((error["error_code"], error["execution_state"]), ("version_mismatch", "not_started"))
        self.assertEqual([args[0] for args, _ in self.request.call_args_list], ["GET"])
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_isolation_never_inlines_an_unconfirmed_bridge_image(self):
        reply = {"ok": True, "path": str(self.backup), "format": "png"}
        self.request.side_effect = [self.bridge.handle_health(), (200, reply)]
        result = mcp_server._call_tool("maya_capture_viewport", dict(self.params, target=["Hero_GRP"], isolate=True))
        self.assertTrue(result["isError"])
        self.assertEqual([part["type"] for part in result["content"]], ["text"])
        self.assertEqual(json.loads(result["content"][0]["text"])["error_code"], "isolation_unconfirmed")
        self.assertEqual(self.request.call_count, 2)

    def test_same_version_rejects_missing_or_misordered_contact_sheet_metadata(self):
        frames = [12.5, 1, 12.5]
        strip = dict(grid=[3, 1], frames=frames, tiles=["f12.5", "f1", "f12.5"])
        views = [[0.121, 0, 1], [0.122, 0, 1]]
        angles = dict(grid=[2, 1], views=views, tiles=["[0.12,0,1]"] * 2, frame=0)
        for request, response in (
            (dict(frames=frames), dict(frame=8)),
            (dict(frames=frames), dict(strip, grid=[2, 1])),
            (dict(frames=frames), dict(strip, tiles=["f1", "f12.5", "f12.5"])),
            (dict(frames=frames), dict(strip, frames=[12.5, 1, 12])),
            (dict(views=views, frame=0), dict(angles, views=views[::-1])),
            (dict(views=views, frame=0), dict(angles, frame=1)),
        ):
            with self.subTest(response=response):
                reply = dict(response, ok=True, path=str(self.backup), format="png")
                self.request.side_effect = [self.bridge.handle_health(), (200, reply)]
                result = mcp_server._call_tool("maya_capture_viewport", dict(request, session_id=self.bridge.session_id))
                self.assertTrue(result["isError"])
                self.assertEqual([part["type"] for part in result["content"]], ["text"])
                error = json.loads(result["content"][0]["text"])
                self.assertEqual((error["error_code"], error["execution_state"]), ("invalid_response", "completed"))

    def test_bridge_rejects_bad_isolation_requests_before_dispatch(self):
        for options in ({"isolate": True}, {"isolate": None}, {"isolate": "false", "target": ["Hero_GRP"]},
                        {"isolate": True, "target": ["Hero_GRP.tx"]}):
            code, error = self.bridge.handle_capture_viewport(dict(self.params, client_version=__version__, **options))
            self.assertEqual((code, error["execution_state"]), (400, "not_started"))
        self.maya.utils.executeDeferred.assert_not_called()

    def _install_filter_host(self):
        """Simulate batch registration and DAG hierarchy with meshes, joints, curves, locators, and instances."""
        class Operation:
            def __init__(self, name):
                self.name = lambda: name

        mfn = self.om.MFn
        dag = {
            "|Hero": (mfn.kTransform, ["|Hero|body", "|Hero|hat", "|Hero|rig"]),
            "|Hero|body": (mfn.kTransform, ["|Hero|body|bodyShape"]),
            "|Hero|body|bodyShape": (mfn.kMesh, []),
            "|Other|body": (mfn.kTransform, ["|Other|body|bodyShape"]),
            "|Other|body|bodyShape": (mfn.kMesh, []),
            "|Hero|hat": (mfn.kTransform, ["|Hero|hat|hatShape"]),
            "|Hero|hat|hatShape": (mfn.kMesh, []),
            "|Hero|rig": (mfn.kTransform, ["|Hero|rig|j1", "|Hero|rig|ctrl", "|Hero|rig|loc"]),
            "|Hero|rig|j1": (mfn.kJoint, ["|Hero|rig|j1|j2"]),
            "|Hero|rig|j1|j2": (mfn.kJoint, []),
            "|Hero|rig|ctrl": (mfn.kTransform, ["|Hero|rig|ctrl|ctrlShape"]),
            "|Hero|rig|ctrl|ctrlShape": (mfn.kNurbsCurve, []),
            "|Hero|rig|loc": (mfn.kTransform, ["|Hero|rig|loc|locShape"]),
            "|Hero|rig|loc|locShape": (mfn.kLocator, []),
            "|Empty": (mfn.kTransform, []),
        }
        test_case = self

        class FakeDagPath:
            def __init__(self, path):
                self._path = path._path if isinstance(path, FakeDagPath) else path

            def fullPathName(self):
                return self._path

            def length(self):
                return len([p for p in self._path.split("|") if p])

            def pop(self):
                self._path = self._path.rsplit("|", 1)[0]

            def childCount(self):
                return len(dag.get(self._path, (None, []))[1])

            def child(self, i):
                return dag[self._path][1][i]

            def push(self, child_path):
                self._path = child_path

            def hasFn(self, kind):
                node_kind = dag.get(self._path, (mfn.kMesh, []))[0]
                if kind == mfn.kTransform:
                    return node_kind in (mfn.kTransform, mfn.kJoint, mfn.kIkHandle)
                return node_kind == kind

            def isVisible(self):
                return not ("|hat" in self._path and test_case.frame == 12)

        class Selection(list):
            def add(self, item):
                self.append(item)
                return self

            def getDagPath(items, i):
                return FakeDagPath(items[i])

            length = list.__len__

        self.om.MDagPath = FakeDagPath
        self.om.MSelectionList = Selection
        self.om.MFnDagNode.return_value.isIntermediateObject = False
        self.cmds.referenceQuery.return_value = False
        vp = Mock(MSceneRender=Operation, MRenderOverride=Operation)
        sys.modules["maya.api.OpenMayaRender"] = self.maya.api.OpenMayaRender = vp
        slot = "hardwareRenderingGlobals.renderOverrideName"
        renderer = vp.MRenderer
        self.registered, self.draws = {}, []
        renderer.registerOverride.side_effect = lambda draw: self.registered.update({draw.name(): draw})
        renderer.findRenderOverride.side_effect = self.registered.get
        renderer.deregisterOverride.side_effect = lambda draw: self.registered.pop(draw.name())
        renderer.renderOverrideName.side_effect = lambda: self.attrs[slot]
        renderer.setRenderOverrideName.side_effect = lambda name: self._set_attr(slot, name) or True
        previous_time = self.cmds.currentTime.side_effect

        def seek(*args, **kwargs):
            if args:
                self.assertFalse(self.attrs[slot] or self.registered)
            return previous_time(*args, **kwargs)

        def ls(name=None, **kwargs):
            if kwargs.get("allPaths"):
                paths = list(dag)
                return [p for p in paths if p == name or p.rsplit("|", 1)[-1] == name.rsplit("|", 1)[-1]]
            return self._ls(name, **kwargs)

        def render(**kwargs):
            draw = self.registered[self.attrs[slot]]
            self.assertTrue(draw.startOperationIterator())
            members = draw.renderOperation().objectSetOverride()
            self.draws.append([path.fullPathName() for path in members])
            return self._render(**kwargs)

        self.cmds.currentTime.side_effect = seek
        self.cmds.ls.side_effect = ls
        self.cmds.ogsRender.side_effect = render
        return renderer

    @requires_qt
    def test_cli_isolates_per_frame_after_seek_without_touching_panel_or_visibility(self):
        self._install_filter_host()
        status, meta = self.cli("capture_viewport", "--session-id", self.bridge.session_id,
                                "--isolate", "--target", "|Hero|body", "--target", "hat", "--target", "|Hero|body",
                                "--view", "front", "--frames", "1", "12", "6.5", "--output", str(self.target))
        self.assertEqual(status, 0, meta)
        self.assertIs(meta["isolate"], True)
        self.assertEqual((meta["framed_count"], self.rendered), (2, [1, 12, 6.5]))
        both = ["|Hero|body", "|Hero|hat"]
        self.assertEqual(self.draws, [both, ["|Hero|body"], both])
        self.cmds.exactWorldBoundingBox.assert_called_once_with(
            ["|Hero|body|bodyShape", "|Hero|hat|hatShape"], ignoreInvisible=True)
        self.assertFalse(self.registered)
        self.assertTrue(all(kw.get("query") for _, kw in self.cmds.isolateSelect.call_args_list))
        self.assertFalse(any(a[0].endswith(".visibility") for a, _ in self.cmds.setAttr.call_args_list))
        self.cmds.select.assert_not_called()
        self.assert_restored()

    @requires_qt
    def test_isolate_supports_joints_curves_locators_and_rejects_empty_group(self):
        self._install_filter_host()
        meta = self.tool("maya_capture_viewport", session_id=self.bridge.session_id,
                         target=["|Hero|rig"], isolate=True, views=["front"], output_path=str(self.target))
        self.assertIs(meta["isolate"], True)
        self.assertEqual(meta["framed_count"], 4)
        self.assertEqual(set(self.draws[-1]), {"|Hero|rig|j1", "|Hero|rig|j1|j2", "|Hero|rig|ctrl", "|Hero|rig|loc"})
        self.assert_restored()

        err = self.tool("maya_capture_viewport", error=True, session_id=self.bridge.session_id,
                        target=["|Empty"], isolate=True, views=["front"], output_path=str(self.target))
        self.assertIn("no drawable", err["error"])
        self.assert_restored()

    def test_missing_ambiguous_or_later_hidden_target_never_gives_a_full_scene(self):
        self._install_filter_host()
        for target in (["body"], ["hat", "missing"], ["hat"]):
            error = self.tool("maya_capture_viewport", error=True, target=target, isolate=True,
                              views=["front"], frames=[1, 12], output_path=str(self.target))
            self.assertIn("tile 2" if target == ["hat"] else "ambiguous", error["error"])
            self.assertEqual(self.target.read_bytes(), b"old")
            self.assert_restored()
        self.assertEqual(self.draws, [["|Hero|hat"]])
        self.assertFalse(self.registered)

    def test_filter_callback_skipped_or_render_interrupted_discards_tile_and_releases_override(self):
        self._install_filter_host()
        for draw, message in ((self._render, "did not apply isolation"), (RuntimeError("interrupted"), "interrupted")):
            self.cmds.ogsRender.side_effect = draw
            error = self.tool("maya_capture_viewport", error=True, target=["hat"], isolate=True,
                              views=["front"], output_path=str(self.target))
            self.assertIn(message, error["error"])
            self.assertEqual(self.target.read_bytes(), b"old")
            self.assertFalse(self.registered)
            self.assert_restored()
        self.assertEqual(self.cmds.ogsRender.call_count, 2)

    def test_filter_activation_failure_releases_registration_without_rendering(self):
        renderer = self._install_filter_host()
        renderer.setRenderOverrideName.side_effect = lambda name: False
        error = self.tool("maya_capture_viewport", error=True, target=["hat"], isolate=True,
                          views=["front"], output_path=str(self.target))
        self.assertIn("did not activate", error["error"])
        self.cmds.ogsRender.assert_not_called()
        self.assertFalse(self.registered)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_existing_vp2_override_is_never_replaced(self):
        renderer = self._install_filter_host()
        slot = "hardwareRenderingGlobals.renderOverrideName"
        self.original[slot] = self.attrs[slot] = "ArtistOverride"
        error = self.tool("maya_capture_viewport", error=True, target=["hat"], isolate=True,
                          views=["front"], output_path=str(self.target))
        self.assertIn("existing VP2 render override", error["error"])
        renderer.registerOverride.assert_not_called()
        self.cmds.setAttr.assert_not_called()
        self.cmds.ogsRender.assert_not_called()
        self.assert_restored()

    def test_retained_override_prevents_publication(self):
        renderer = self._install_filter_host()
        renderer.deregisterOverride.side_effect = None
        error = self.tool("maya_capture_viewport", error=True, target=["hat"], isolate=True,
                          views=["front"], output_path=str(self.target))
        self.assertIn("retained", error["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(self.attrs, self.original)
        self.assertEqual(len(self.registered), 1)

    def test_frame_drift_in_second_tile_rejects_entire_strip(self):
        def drift(**kw):
            out = self._render(**kw)
            if len(self.rendered) == 2:
                self.frame = 0
            return out
        self.cmds.ogsRender.side_effect = drift
        failure = self.tool("maya_capture_viewport", error=True, output_path=str(self.target),
                            camera="shot", frames=[1, 12.125, 24])
        self.assertIn("tile 2", failure["error"])
        self.assertIn("expected 12.125, got 0", failure["error"])
        self.assertEqual(self.rendered, [1, 12.125])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_disappearing_camera_rejects_rendered_pixels(self):
        self.cmds.objExists.side_effect = [True, False]
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("Camera disappeared: |shot|shotShape", failure["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_protected_output_prefix_aborts_without_breaking_connections(self):
        self.cmds.connectionInfo.side_effect = lambda plug, **kw: plug.endswith(".imageFilePrefix")
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("locked or driven", failure["error"])
        self.cmds.ogsRender.assert_not_called()
        self.cmds.disconnectAttr.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_failed_restore_never_publishes_or_marks_clean_and_preserves_render_error(self):
        plug = "defaultRenderGlobals.currentRenderer"

        def reject_restore(key, value, **kw):
            if key == plug and value == "arnold":
                raise RuntimeError("restore blocked")
            self._set_attr(key, value, **kw)

        def change_renderer(**kw):
            path = self._render(**kw)
            self.attrs[plug] = "mayaHardware2"
            if interrupted:
                raise RuntimeError("render interrupted")
            return path

        self.cmds.setAttr.side_effect = reject_restore
        self.cmds.ogsRender.side_effect = change_renderer
        for interrupted in (False, True):
            self.attrs[plug], self.dirty = "arnold", False
            failure = self.tool("maya_capture_viewport", error=True, **self.params)
            self.assertIn(plug + ": restore blocked", failure["error"])
            self.assertEqual("render interrupted" in failure["error"], interrupted)
            self.assertEqual(self.attrs, {**self.original, plug: "mayaHardware2"})
            self.assertEqual((self.frame, self.undo, self.dirty), (3.5, True, True))
            self.assertEqual(self.target.read_bytes(), b"old")
            self.cmds.lookThru.assert_not_called()
        self.assertEqual(self.cmds.ogsRender.call_count, 2)

    def test_unrelated_edit_keeps_modified_and_fails_closed(self):
        self.cmds.dgmodified.side_effect = [[], ["defaultRenderGlobals", "|Rig|Control"]]
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("|Rig|Control", failure["error"])
        self.assert_restored(dirty=True)
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_lost_redo_is_reported_not_hidden_by_successful_image(self):
        def lose_redo(**kw):
            self.redo = ""
            return self._render(**kw)
        self.cmds.ogsRender.side_effect = lose_redo
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("Undo/Redo history changed", failure["error"])
        self.assert_restored(dirty=True)
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_capture_failure_never_replays_via_exec(self):
        self.request.side_effect = [self.bridge.handle_health(),
                                    (404, {"ok": False, "error_code": "not_found"})]
        error = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertEqual(error["http_status"], 404)
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_headless_device_failure_never_falls_back_or_opens_a_panel(self):
        prefix = "defaultRenderGlobals.imageFilePrefix"
        self.original[prefix] = self.attrs[prefix] = None
        plug = self.om.MSelectionList.return_value.add.return_value.getPlug.return_value
        plug.setMObject.side_effect = lambda value: self.attrs.update({prefix: None})
        self.cmds.about.side_effect = lambda **kw: True
        self.cmds.ogsRender.side_effect = RuntimeError("VP2 device unavailable")
        with self.assertRaisesRegex(RuntimeError, "VP2 device unavailable"):
            viewport.capture_active_viewport(str(self.target), frames=[1, 12])
        plug.setMObject.assert_called_once_with(self.om.MObject.kNullObj)
        self.assertEqual(self.cmds.ogsRender.call_count, 1)
        self.cmds.getPanel.assert_not_called()
        self.cmds.play.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    @requires_qt
    def test_explicit_headless_bridge_dispatches_default_framing_on_its_own_queue(self):
        self.cmds.about.side_effect = lambda **kw: "2024" if kw.get("version") else True
        bridge = self.attach(mode="headless")
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.tool, "maya_capture_viewport", session_id=bridge.session_id,
                               output_path=str(self.target), timeout=3, target=["Hero_GRP"])
            bridge._job_queue.get(timeout=2)()
            meta = task.result(timeout=3)
        self.assertEqual(meta["session_id"], bridge.session_id)
        self.assertEqual(meta["capture_method"], "ogs_vp2")
        self.assertEqual(meta["center"], [0, 3, 0])
        self.assertNotIn("camera", meta)
        self.assertTrue(self.cmds.renderSettings.call_args[1]["fullPath"])
        self.cmds.getPanel.assert_not_called()
        self.cmds.modelPanel.assert_not_called()
        self.maya.utils.executeDeferred.assert_not_called()
        self.assert_restored()

    def test_grid_layout_and_camera_math_cover_y_up_z_up_and_poles(self):
        for count in (1, 2, 3, 4, 5, 6, 9, 12):
            cols, rows, tw, th, gap = viewport._grid_layout(count, 1280, 720)
            self.assertGreaterEqual(cols * rows, count)
            self.assertLessEqual(cols * tw + (cols - 1) * gap, 1280)
            self.assertLessEqual(rows * th + (rows - 1) * gap, 720)
            if count > 1:
                self.assertLessEqual(tw / th, 1.35)
                self.assertGreaterEqual(tw / th, 0.74)

        for up_axis in ("y", "z"):
            for preset in ("front", "back", "left", "right", "top", "bottom", "three_quarter"):
                direction = viewport._view_direction(preset, up_axis)
                right, up, d = viewport._camera_basis(direction, up_axis)
                self.assertAlmostEqual(viewport._dot(right, up), 0.0, places=5)
                self.assertAlmostEqual(viewport._dot(right, d), 0.0, places=5)
                self.assertAlmostEqual(viewport._dot(up, d), 0.0, places=5)
                dist = viewport._fit_distance([-1.0, 0.0, -1.0, 1.0, 4.0, 1.0], (0.0, 2.0, 0.0),
                                              right, up, d, 4.0 / 3.0)
                self.assertGreater(dist, 2.0)

    @requires_qt
    def test_ogs_multiview_contact_sheet_and_undo_modified_preservation(self):
        sheet = self.tmp / "quad.jpg"
        res = mcp_server._call_tool("maya_capture_viewport", {
            "session_id": self.bridge.session_id,
            "output_path": str(sheet),
            "views": ["front_right", "back_right", "back_left", [0.5, 0.5, 1]],
            "target": ["Hero_GRP"],
            "shading": "wireframe_on_shaded",
            "width": 800,
            "height": 600,
        })
        self.assertNotIn("isError", res)
        self.assertEqual(len(res["content"]), 2)
        meta = json.loads(res["content"][0]["text"])
        self.assertEqual(meta["capture_method"], "ogs_vp2")
        self.assertEqual(meta["grid"], [2, 2])
        self.assertEqual(meta["views"], ["front_right", "back_right", "back_left", [0.5, 0.5, 1]])
        self.assertEqual(meta["tiles"], ["front_right", "back_right", "back_left", "[0.5,0.5,1]"])
        self.assertEqual(meta["shading"], "wireframe_on_shaded")
        self.assertEqual(meta["framed_count"], 1)
        self.assertEqual(meta["size"], [4.0, 6.0, 3.0])
        self.assertEqual(meta["center"], [0.0, 3.0, 0.0])
        self.assertLessEqual(meta["width"], 800)
        self.assertLessEqual(meta["height"], 600)
        self.assertEqual(viewport._jpeg_size(sheet), (meta["width"], meta["height"]))
        self.assertEqual(len({p.parent for p in self.images}), 4)
        self.assertEqual(self.rendered, [3.5] * 4)
        self.assertEqual(self.cmds.delete.call_count, 1)
        self.assertEqual(len({tuple(c[1]["matrix"]) for c in self.cmds.xform.call_args_list}), 4)
        self.cmds.modelPanel.assert_not_called()
        self.assert_restored()

    @requires_qt
    def test_frame_order_subframes_undo_already_disabled_and_dirty_scene(self):
        self.undo, self.dirty = False, True
        strip = self.tmp / "anim.png"
        meta = self.tool("maya_capture_viewport",
                         session_id=self.bridge.session_id,
                         output_path=str(strip),
                         frames=[12.125, 1, 12.125],
                         camera="shot",
                         shading="xray",
                         width=900, height=300)
        self.assertEqual(meta["capture_method"], "ogs_vp2")
        self.assertEqual(meta["frames"], [12.125, 1, 12.125])
        self.assertEqual(self.rendered, meta["frames"])
        self.assertEqual(meta["grid"], [3, 1])
        self.assertEqual(meta["tiles"], ["f12.125", "f1", "f12.125"])
        self.assertEqual(meta["camera"], "shot")
        self.assertTrue(all(kw.get("query") for _, kw in self.cmds.undoInfo.call_args_list))
        self.assertTrue(all(kw.get("query") for _, kw in self.cmds.file.call_args_list))
        self.assert_restored(undo=False, dirty=True)
