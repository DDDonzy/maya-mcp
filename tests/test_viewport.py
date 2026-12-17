import base64
import json
import struct
import zlib
from pathlib import Path

import mcp_server
from maya_agent import viewport
from tests.support import OfflineCase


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
        self.params = dict(output_path=str(self.target), session_id=self.bridge.session_id, frame=100, camera="shot")
        self.focus, self.camera, self.frame = "editor", "persp", 3.5
        self.cmds.getPanel.side_effect = lambda **kw: (
            self.focus if "withFocus" in kw else "scriptedPanel" if "typeOf" in kw else ["modelPanel4"]
        )
        self.cmds.modelEditor.return_value = True
        self.cmds.setFocus.side_effect = lambda p: setattr(self, "focus", p)
        self.cmds.modelPanel.side_effect = lambda panel, **kw: self.camera
        self.cmds.lookThru.side_effect = lambda panel, camera: setattr(self, "camera", camera)
        self.cmds.currentTime.side_effect = lambda *a, **kw: setattr(self, "frame", a[0]) if a else self.frame
        self.view = self.maya.OpenMayaUI.M3dView.return_value
        self.view.portWidth.return_value = 1920
        self.view.portHeight.return_value = 1080
        self.mimage = self.maya.OpenMaya.MImage.return_value
        self.write_image = self.mimage.writeToFile

    def assert_restored(self):
        self.assertEqual((self.focus, self.camera, self.frame), ("editor", "persp", 3.5))
        self.assertEqual(self.backup.read_bytes(), png(1, 1))
        self.assertEqual(list(self.tmp.glob(".maya-*")), [])

    def test_exception_after_write_does_not_publish_or_steal_a_backup(self):
        def partial(path, fmt):
            Path(path).write_bytes(png(8, 8))
            raise RuntimeError("interrupted")
        self.write_image.side_effect = partial
        error = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("interrupted", error["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_missing_or_invalid_result_keeps_target_and_siblings(self):
        corrupt = bytearray(png(2, 2))
        corrupt[44] ^= 1
        for content in (None, b"", png(2, 2)[:-3], corrupt):
            self.write_image.side_effect = lambda path, fmt, data=content: (
                Path(path).write_bytes(data) if data is not None else None
            )
            self.tool("maya_capture_viewport", error=True, **self.params)
            self.assertEqual(self.target.read_bytes(), b"old")
            self.assert_restored()

        jpg_target = self.tmp / "pose.jpg"
        jpg_target.write_bytes(b"old-jpg")
        for bad_bytes in (png(2, 2), jpeg(2, 2)[:-2], b""):
            self.write_image.side_effect = lambda path, fmt, data=bad_bytes: Path(path).write_bytes(data)
            self.tool("maya_capture_viewport", error=True, session_id=self.bridge.session_id,
                      output_path=str(jpg_target))
            self.assertEqual(jpg_target.read_bytes(), b"old-jpg")
            self.assert_restored()

    def test_unsolicited_refresh_state_changes_are_also_restored(self):
        def mutating_refresh(**kw):
            self.frame, self.camera = 0, "other"
            raise RuntimeError("interrupted")

        self.cmds.refresh.side_effect = mutating_refresh
        self.tool("maya_capture_viewport", error=True, output_path=str(self.target))
        self.assert_restored()

    def test_m3dview_png_staging_resize_and_default_inline_image(self):
        paths = []

        def write(path, fmt):
            self.assertEqual((self.focus, self.camera, self.frame, fmt), ("modelPanel4", "shot", 100, "png"))
            p = Path(path)
            self.assertEqual(p.parent.parent, self.tmp)
            paths.append(p)
            p.write_bytes(png(2, 3))

        self.write_image.side_effect = write
        for embed in (None, False, True):
            args = dict(self.params) if embed is None else dict(self.params, return_image=embed)
            want_inline = True if embed is None else embed
            result = mcp_server._call_tool("maya_capture_viewport", args)
            content = result["content"]
            self.assertEqual(len(content), 2 if want_inline else 1)
            self.assertEqual(json.loads(content[0]["text"]),
                             dict(path=str(self.target), format="png", width=2, height=3, frame=100.0,
                                  camera="shot", capture_method="m3dview",
                                  session_id=self.bridge.session_id))
            if want_inline:
                self.assertEqual(content[1]["mimeType"], "image/png")
                self.assertEqual(base64.b64decode(content[1]["data"]), png(2, 3))
            self.assertEqual(self.target.read_bytes(), png(2, 3))
            self.assert_restored()
        self.assertEqual(len(set(paths)), 3)
        self.cmds.playblast.assert_not_called()
        self.maya.OpenMayaUI.M3dView.getM3dViewFromModelPanel.assert_called()
        self.mimage.resize.assert_called_with(1280, 720, True)

    def test_default_jpeg_downscale_skip_small_viewport_and_unsupported_extensions(self):
        self.view.portWidth.return_value = 640
        self.view.portHeight.return_value = 480
        self.write_image.side_effect = lambda path, fmt: Path(path).write_bytes(jpeg(6, 4))

        res = mcp_server._call_tool(
            "maya_capture_viewport",
            dict(session_id=self.bridge.session_id, return_image=True),
        )
        meta = json.loads(res["content"][0]["text"])
        self.assertTrue(meta["path"].endswith(".jpg"))
        self.assertEqual((meta["format"], meta["width"], meta["height"], meta["capture_method"]),
                         ("jpeg", 6, 4, "m3dview"))
        self.assertEqual(res["content"][1]["mimeType"], "image/jpeg")
        self.assertEqual(base64.b64decode(res["content"][1]["data"]), jpeg(6, 4))
        self.mimage.resize.assert_not_called()
        self.cmds.playblast.assert_not_called()
        self.assert_restored()

        first = self.tool("maya_capture_viewport")
        second = self.tool("maya_capture_viewport")
        self.assertNotEqual(first["path"], second["path"])

        for bad in ("preview.bmp", "preview.gif", "preview.webp", "noext"):
            err = self.tool("maya_capture_viewport", error=True,
                            session_id=self.bridge.session_id, output_path=str(self.tmp / bad))
            self.assertEqual((err["error_code"], err["execution_state"]), ("bad_request", "not_started"))

    def test_state_mismatch_or_missing_panel_never_publishes(self):
        # 1. Camera switch silently fails -> rejected before readColorBuffer/write.
        self.cmds.lookThru.side_effect = lambda panel, cam: setattr(self, "camera", "other" if cam == "shot" else cam)
        err = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("camera mismatch", err["error"])
        self.write_image.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

        # 2. Panel disappears after focus -> rejected before readColorBuffer/write.
        self.cmds.lookThru.side_effect = lambda panel, cam: setattr(self, "camera", cam)
        orig_get_panel = self.cmds.getPanel.side_effect
        refreshed = []

        def mark_refresh(**kw):
            refreshed.append(True)

        self.cmds.refresh.side_effect = mark_refresh
        self.cmds.getPanel.side_effect = lambda **kw: (
            [] if (refreshed and kw.get("type") == "modelPanel") else orig_get_panel(**kw)
        )
        err = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("disappeared", err["error"])
        self.write_image.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old")
        self.cmds.getPanel.side_effect = orig_get_panel
        self.cmds.refresh.side_effect = None
        self.assert_restored()

    def test_restore_failure_still_restores_time_and_focus_before_publishing(self):
        self.write_image.side_effect = lambda path, fmt: Path(path).write_bytes(png(2, 3))
        def camera(panel, name):
            if name == "persp":
                raise RuntimeError("restore failed")
            self.camera = name
        self.cmds.lookThru.side_effect = camera
        failure = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("restore failed", failure["error"])
        self.assertEqual((self.focus, self.frame), ("editor", 3.5))
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_capture_failure_never_replays_via_exec(self):
        self.request.side_effect = [self.bridge.handle_health(),
                                    (404, {"ok": False, "error_code": "not_found"})]
        error = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertEqual(error["http_status"], 404)
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_batch_rejected_before_any_changes(self):
        self.cmds.about.side_effect = lambda **kw: True
        with self.assertRaisesRegex(RuntimeError, "GUI"):
            viewport.capture_active_viewport(str(self.target))
        self.write_image.assert_not_called()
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

    def test_managed_ogs_multiview_contact_sheet_and_undo_modified_preservation(self):
        _, QtGui = viewport._qt_modules()
        undo_state = [True]
        modified_state = [False]
        attrs = {
            "defaultRenderGlobals.currentRenderer": ("mayaSoftware", "string"),
            "defaultRenderGlobals.imageFormat": (8, "long"),
            "hardwareRenderingGlobals.lightingMode": (1, "enum"),
            "hardwareRenderingGlobals.renderMode": (4, "enum"),
            "hardwareRenderingGlobals.xrayMode": (False, "bool"),
            "hardwareRenderingGlobals.xrayJointDisplay": (False, "bool"),
            "hardwareRenderingGlobals.ssaoEnable": (False, "bool"),
            "hardwareRenderingGlobals.multiSampleEnable": (False, "bool"),
        }
        created_cams = []
        deleted = []
        ogs_calls = []

        self.cmds.upAxis.return_value = "y"
        self.cmds.file.side_effect = lambda **kw: (
            modified_state[0] if kw.get("query") else modified_state.__setitem__(0, bool(kw["modified"]))
        )
        self.cmds.undoInfo.side_effect = lambda **kw: (
            undo_state[0] if kw.get("query") else undo_state.__setitem__(0, bool(kw["stateWithoutFlush"]))
        )
        self.cmds.ls.side_effect = lambda *a, **kw: (
            ["|Hero_GRP"] if a == ("Hero_GRP",)
            else [] if kw.get("type") == "light"
            else ["|Hero_GRP|bodyShape"]
        )
        self.cmds.nodeType.return_value = "mesh"
        self.cmds.listRelatives.return_value = ["|Hero_GRP|body"]
        self.cmds.exactWorldBoundingBox.return_value = [-2.0, 0.0, -1.5, 2.0, 6.0, 1.5]
        self.cmds.camera.side_effect = lambda **kw: (
            created_cams.append("_maya_mcp_cap_cam") or ("_maya_mcp_cap_cam", "_maya_mcp_cap_camShape")
        )
        self.cmds.objExists.side_effect = lambda n: n in (
            "defaultRenderGlobals", "hardwareRenderingGlobals", "_maya_mcp_cap_cam"
        ) and n not in deleted
        self.cmds.attributeQuery.return_value = True
        self.cmds.getAttr.side_effect = lambda plug, **kw: (
            attrs[plug][1] if kw.get("type") else attrs[plug][0]
        )

        def set_attr(plug, val, **kw):
            modified_state[0] = True
            if plug in attrs:
                attrs[plug] = (val, attrs[plug][1])

        self.cmds.setAttr.side_effect = set_attr
        self.cmds.delete.side_effect = lambda n: deleted.append(n)

        def fake_ogs(**kw):
            ogs_calls.append(kw)
            # Undo must be disabled during offscreen rendering.
            self.assertFalse(undo_state[0])
            out = self.tmp / ("ogs_%d.png" % len(ogs_calls))
            qimg = QtGui.QImage(kw["width"], kw["height"], QtGui.QImage.Format_ARGB32)
            qimg.fill(QtGui.QColor(120, 130, 140, 255))
            qimg.save(str(out), "PNG")
            return str(out)

        self.cmds.ogsRender.side_effect = fake_ogs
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
        self.assertEqual(len(res["content"]), 2)
        meta = json.loads(res["content"][0]["text"])
        self.assertEqual(meta["capture_method"], "ogs_vp2")
        self.assertEqual(meta["grid"], [2, 2])
        self.assertEqual(meta["tiles"], ["front_right", "back_right", "back_left", "[0.5,0.5,1]"])
        self.assertEqual(meta["shading"], "wireframe_on_shaded")
        self.assertEqual(meta["framed_count"], 1)
        self.assertEqual(meta["size"], [4.0, 6.0, 3.0])
        self.assertEqual(meta["center"], [0.0, 3.0, 0.0])
        self.assertLessEqual(meta["width"], 800)
        self.assertLessEqual(meta["height"], 600)
        self.assertEqual(len(ogs_calls), 4)
        self.assertTrue(undo_state[0])
        self.assertFalse(modified_state[0])
        self.assertEqual(deleted, ["_maya_mcp_cap_cam"])
        self.assertEqual(attrs["defaultRenderGlobals.currentRenderer"][0], "mayaSoftware")
        self.assertEqual(attrs["hardwareRenderingGlobals.renderMode"][0], 4)
        # Temporary ogsRender PNGs must be removed.
        self.assertEqual(list(self.tmp.glob("ogs_*.png")), [])

    def test_managed_frames_falls_back_to_m3dview_and_restores_panel(self):
        _, QtGui = viewport._qt_modules()
        panel_state = {"displayAppearance": "smoothShaded", "wireframeOnShaded": False,
                       "xray": False, "jointXray": False}
        self.cmds.upAxis.return_value = "y"
        self.cmds.file.return_value = False
        self.cmds.undoInfo.return_value = True
        self.cmds.objExists.return_value = True
        self.cmds.attributeQuery.return_value = False
        self.cmds.ogsRender.side_effect = RuntimeError("vp2 unavailable")

        def model_editor(panel, **kw):
            if kw.get("query"):
                for k in panel_state:
                    if kw.get(k):
                        return panel_state[k]
                return True
            if kw.get("edit"):
                for k in panel_state:
                    if k in kw:
                        panel_state[k] = kw[k]
            return None

        self.cmds.modelEditor.side_effect = model_editor

        def write_fb(path, fmt):
            qimg = QtGui.QImage(300, 600, QtGui.QImage.Format_RGB32)
            qimg.fill(QtGui.QColor(90, 90, 90))
            qimg.save(path, "PNG")

        self.write_image.side_effect = write_fb
        strip = self.tmp / "anim.png"
        meta = self.tool("maya_capture_viewport",
                         session_id=self.bridge.session_id,
                         output_path=str(strip),
                         frames=[1, 12, 24],
                         camera="shot",
                         shading="xray",
                         width=900, height=300)
        self.assertEqual(meta["capture_method"], "m3dview")
        self.assertEqual(meta["frames"], [1.0, 12.0, 24.0])
        self.assertEqual(meta["grid"], [3, 1])
        self.assertEqual(meta["tiles"], ["f1", "f12", "f24"])
        self.assertEqual(meta["camera"], "shot")
        self.assertEqual(panel_state, {"displayAppearance": "smoothShaded", "wireframeOnShaded": False,
                                       "xray": False, "jointXray": False})
        self.assert_restored()
