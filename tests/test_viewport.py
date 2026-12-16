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
        self.fallback = self.maya.OpenMaya.MImage.return_value.writeToFile
        self.fallback.side_effect = RuntimeError("no fallback")

    def assert_restored(self):
        self.assertEqual((self.focus, self.camera, self.frame), ("editor", "persp", 3.5))
        self.assertEqual(self.backup.read_bytes(), png(1, 1))
        self.assertEqual(list(self.tmp.glob(".maya-*")), [])

    def test_exception_after_write_does_not_publish_or_steal_a_backup(self):
        def partial(**kw):
            Path(kw["completeFilename"]).write_bytes(png(8, 8))
            raise RuntimeError("interrupted")
        self.cmds.playblast.side_effect = partial
        error = self.tool("maya_capture_viewport", error=True, **self.params)
        self.assertIn("interrupted", error["error"])
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assert_restored()

    def test_missing_or_invalid_result_keeps_target_and_siblings(self):
        corrupt = bytearray(png(2, 2))
        corrupt[44] ^= 1
        for content in (None, b"", png(2, 2)[:-3], corrupt):
            self.cmds.playblast.side_effect = lambda **kw: (
                Path(kw["completeFilename"]).write_bytes(content) if content is not None else None
            )
            self.tool("maya_capture_viewport", error=True, **self.params)
            self.assertEqual(self.target.read_bytes(), b"old")
            self.assert_restored()

    def test_unsolicited_playblast_state_changes_are_also_restored(self):
        def interrupted(**kw):
            self.frame, self.camera = 0, "other"
            raise RuntimeError("interrupted")

        self.cmds.playblast.side_effect = interrupted
        self.tool("maya_capture_viewport", error=True, output_path=str(self.target))
        self.assert_restored()

    def test_numbered_staging_file_and_opt_in_image(self):
        paths = []
        def playblast(**kw):
            self.assertEqual((self.focus, self.camera, self.frame), ("modelPanel4", "shot", 100))
            self.assertEqual(kw["editorPanelName"], self.focus)
            path = Path(kw["completeFilename"])
            self.assertEqual(path.parent.parent, self.tmp)
            paths.append(path)
            path.with_suffix(".0100.png").write_bytes(png(2, 3))
        self.cmds.playblast.side_effect = playblast
        for embed in (False, True):
            result = mcp_server._call_tool("maya_capture_viewport", dict(self.params, return_image=embed))
            content = result["content"]
            self.assertEqual(len(content), 2 if embed else 1)
            self.assertEqual(json.loads(content[0]["text"]),
                             dict(path=str(self.target), width=2, height=3, frame=100))
            if embed:
                self.assertEqual(base64.b64decode(content[1]["data"]), png(2, 3))
            self.assertEqual(self.target.read_bytes(), png(2, 3))
            self.assert_restored()
        self.assertNotEqual(*paths)
        self.fallback.assert_not_called()

    def test_fallback_reports_actual_dimensions_and_unique_default_paths(self):
        self.cmds.playblast.side_effect = RuntimeError("no playblast")
        self.fallback.side_effect = lambda path, fmt: Path(path).write_bytes(png(4, 6))
        first = self.tool("maya_capture_viewport")
        second = self.tool("maya_capture_viewport")
        self.assertNotEqual(first["path"], second["path"])
        self.assertEqual((first["width"], first["height"]), (4, 6))
        self.assert_restored()

    def test_restore_failure_still_restores_time_and_focus_before_publishing(self):
        self.cmds.playblast.side_effect = lambda **kw: Path(kw["completeFilename"]).write_bytes(png(2, 3))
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
        self.cmds.playblast.assert_not_called()
        self.assert_restored()
