import io
import os
import queue
from contextlib import redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import find_spec
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import Mock

import maya_agent
from maya_agent import server
from tests.support import OfflineCase, ROOT

_QT = "PySide2" if find_spec("PySide2") is not None else ("PySide6" if find_spec("PySide6") is not None else None)
OFFSCREEN = os.environ.get("QT_QPA_PLATFORM") == "offscreen" and _QT is not None
if OFFSCREEN:
    if _QT == "PySide6":
        from PySide6 import QtCore, QtGui, QtWidgets
        from shiboken6 import getCppPointer
        QtTest = None
    else:
        from PySide2 import QtCore, QtGui, QtTest, QtWidgets
        from shiboken2 import getCppPointer


def _qt_click(app, widget, mouse_button):
    if QtTest is not None:
        QtTest.QTest.mouseClick(widget, mouse_button)
        return
    pos = QtCore.QPointF(widget.rect().center())
    gpos = QtCore.QPointF(widget.mapToGlobal(widget.rect().center()))
    for kind, buttons in (
        (QtCore.QEvent.MouseButtonPress, mouse_button),
        (QtCore.QEvent.MouseButtonRelease, QtCore.Qt.NoButton),
    ):
        event = QtGui.QMouseEvent(kind, pos, gpos, mouse_button, buttons, QtCore.Qt.NoModifier)
        app.sendEvent(widget, event)

PLUGIN = ROOT / "plug-ins" / "mayaMCP.py"


class Button(OfflineCase):
    def setUp(self):
        super().setUp()
        self.replace(maya_agent, "_bridge_listeners", set())
        self.replace(server, "_bridge_listeners", maya_agent._bridge_listeners)
        self.maya.OpenMaya = Mock()
        self.info = self.maya.OpenMaya.MGlobal.displayInfo
        self.maya.OpenMayaMPx = Mock()
        self.maya.OpenMayaMPx.MFnPlugin.return_value.loadPath.return_value = str(PLUGIN.parent)
        self.maya.OpenMayaUI.MQtUtil.findControl.return_value = 99
        self.maya.mel = Mock()
        self.maya.mel.eval.return_value = "commandForm|line"
        self.view = Mock()
        self.cmds.about.side_effect = lambda **kw: {
            "version": "2024", "majorVersion": "2024", "batch": False,
            "qtVersion": "6.5.3" if _QT == "PySide6" else "5.15.2", "apiVersion": 20240000,
        }[next(iter(kw))]
        profile = TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        self.cmds.internalVar.return_value = profile.name
        self.module = Path(profile.name) / "2024" / "modules" / "mayaMCP.mod"
        self.cmds.commandLine.return_value = "commandForm"
        self.cmds.formLayout.return_value = ["source", "line", "editor"]
        self.controls = {"commandForm|editor": {"image": "cmdWndIcon.png"}}
        self.cmds.symbolButton.side_effect = self._button
        self.cmds.deleteUI.side_effect = lambda name, **kw: self.controls.pop(name)
        self.cmds.pluginInfo.return_value = False
        self.cmds.optionVar.side_effect = self._preference
        self.options = {}
        self.bind.side_effect = lambda *args: Mock(server_address=("127.0.0.1", 51010))
        # Maya executes the plug-in without the __file__ supplied by runpy.
        self.plugin = {"__name__": PLUGIN.stem}
        loader = SourceFileLoader(PLUGIN.stem, str(PLUGIN))
        exec(loader.get_code(PLUGIN.stem), self.plugin)
        self.plugin["run_path"] = self._plugin_script
        self.cmds.loadPlugin.side_effect = lambda *a, **kw: self._load()
        self.cmds.unloadPlugin.side_effect = self.plugin["uninitializePlugin"]
        self.addCleanup(self.plugin["uninitializePlugin"], None)

    def _plugin_script(self, path):
        if Path(path) == PLUGIN.with_name("status_button.py"):
            return {"StatusButton": self._make_view}
        return run_path(path)

    def _make_view(self, pointer, toggle, copy_text, version=""):
        self.toggle = toggle
        self.copy_text = copy_text
        self.version = version
        return self.view

    def _button(self, name, **args):
        if args.get("exists"):
            return name in self.controls
        if args.get("query"):
            return self.controls[name]["image"]
        self.controls.setdefault(name, {}).update(args)
        return name

    def _preference(self, exists=None, intValue=None):
        if intValue:
            self.options.update([intValue])
        return exists in self.options

    def _load(self):
        self.plugin["initializePlugin"](None)

    def _click(self):
        with redirect_stdout(io.StringIO()):
            self.toggle()

    def test_loader_with_filename_or_missing_load_path(self):
        for path in (str(PLUGIN), ""):
            with self.subTest(path=path):
                self.maya.OpenMayaMPx.MFnPlugin.return_value.loadPath.return_value = path
                self._load()
                self.view.set_status.assert_called_with("stopped", None)
                self.bind.assert_not_called()
                self.plugin["uninitializePlugin"](None)

    def test_first_gui_attach_installs_once_and_removal_restores_native_layout(self):
        with redirect_stdout(io.StringIO()):
            bridge = server.agent_server()
        self.view.set_status.assert_called_with("running", bridge.session_id)
        self.cmds.loadPlugin.assert_called_once_with(PLUGIN.as_posix(), quiet=True)
        self.cmds.pluginInfo.assert_any_call("mayaMCP", edit=True, autoload=True)
        _, _, _, root = self.module.read_text(encoding="utf-8").strip().split(" ", 3)
        self.assertEqual(Path(root) / "plug-ins" / "mayaMCP.py", PLUGIN)
        run_path(str(PLUGIN.with_name("ui_installer.py")))["uninstall"]()
        self.view.dispose.assert_called_once()
        self.assertNotIn("mayaMCPButton", self.controls)
        self.assertFalse(maya_agent._bridge_listeners)
        self.cmds.pluginInfo.assert_any_call("mayaMCP", edit=True, autoload=False)
        self.cmds.formLayout.assert_called_with(
            "commandForm", edit=True, attachControl=[("commandForm|line", "right", 7, "commandForm|editor")])
        self.assertEqual(bridge.state, "running")
        bridge.stop()
        with redirect_stdout(io.StringIO()):
            server.agent_server().stop()
        self.cmds.loadPlugin.assert_called_once()

    def test_repair_discovery_does_not_reenable_an_opted_out_button(self):
        install = run_path(str(PLUGIN.with_name("ui_installer.py")))["install"]
        self.options["mayaMCPButtonConfigured"] = 1
        install()
        self.assertTrue(self.module.is_file())
        self.cmds.loadPlugin.assert_not_called()
        self.assertFalse(any("autoload" in kw for _, kw in self.cmds.pluginInfo.call_args_list))
        install(manual=True)
        self.cmds.loadPlugin.assert_called_once_with(PLUGIN.as_posix(), quiet=True)
        self.cmds.pluginInfo.assert_any_call("mayaMCP", edit=True, autoload=True)
        self.bind.assert_not_called()

    def test_existing_module_for_another_install_is_preserved(self):
        install = run_path(str(PLUGIN.with_name("ui_installer.py")))["install"]
        self.module.parent.mkdir(parents=True)
        other = "+ MayaMCP 1.0 C:/pipeline/other-copy\n"
        self.module.write_text(other, encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Conflicting"):
            install()
        self.assertEqual(self.module.read_text(encoding="utf-8"), other)
        self.cmds.loadPlugin.assert_not_called()

    def test_toggle_and_copy_apply_only_to_this_bridge_without_a_menu(self):
        self._load()
        self._load()
        self.view.set_status.assert_called_with("stopped", None)
        self.assertIsNone(self.copy_text())
        self.cmds.popupMenu.assert_not_called()
        self.info.assert_not_called()
        self.assertEqual(len(maya_agent._bridge_listeners), 1)
        self.bind.assert_not_called()
        self._click()
        bridge = maya_agent._current_bridge()
        self.view.set_status.assert_called_with("running", bridge.session_id)
        self.info.assert_called_once_with("Maya MCP | Server running")
        self.assertEqual(self.copy_text(), "Maya MCP | session_id=" + bridge.session_id)

        def task():
            self.view.set_status.assert_called_with("busy", bridge.session_id)
            self._click()
            self.assertEqual(bridge.state, "busy")
            raise ValueError("user code failed")

        with self.assertRaisesRegex(ValueError, "user code failed"):
            bridge._run_callable_on_main(bridge._schedule, task, 1)
        self.view.set_status.assert_called_with("running", bridge.session_id)
        self.info.assert_called_once()
        self.bind.assert_called_once()
        self.request.assert_not_called()
        pending = queue.Queue()
        self.maya.utils.executeDeferred.side_effect = pending.put
        self._click()
        update = pending.get(timeout=2)
        self.assertEqual(bridge.state, "stopped")
        self.view.set_status.assert_called_with("busy", None)
        update()
        self.view.set_status.assert_called_with("stopped", None)
        pending.get(timeout=2)()
        self.info.assert_called_with("Maya MCP | Server stopped")
        self.assertEqual(self.info.call_count, 2)
        self.assertIsNone(self.copy_text())
        self.bind.assert_called_once()

    def test_failed_start_is_red_and_does_not_retry_on_click(self):
        self._load()
        self.bind.side_effect = OSError("bind failed")
        self._click()
        self.view.set_status.assert_called_with("error", None)
        self._click()
        self.assertIsNone(self.copy_text())
        self.bind.assert_called_once()
        self.info.assert_not_called()
        self.cmds.warning.assert_called_once()

    @skipUnless(OFFSCREEN, "run mayapy with QT_QPA_PLATFORM=offscreen for real Qt input")
    def test_qt_clicks_hover_and_unload(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        if app.platformName() != "offscreen":
            self.skipTest("never use the desktop clipboard in tests")
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        host.resize(34, 34)
        host.show()
        self.maya.OpenMayaUI.MQtUtil.findControl.return_value = getCppPointer(host)[0]
        self.plugin["run_path"] = run_path
        self._load()
        button = host.findChild(QtWidgets.QAbstractButton, "mayaMCPStatus")
        self.assertTrue(button.isVisible())
        app.clipboard().setText("untouched")
        _qt_click(app, button, QtCore.Qt.RightButton)
        self.assertEqual(app.clipboard().text(), "untouched")
        with redirect_stdout(io.StringIO()):
            _qt_click(app, button, QtCore.Qt.LeftButton)
        bridge = maya_agent._current_bridge()
        self.assertEqual(bridge.state, "running")
        self.assertEqual(app.clipboard().text(), "untouched")
        app.sendEvent(button, QtCore.QEvent(QtCore.QEvent.Enter))
        loop = QtCore.QEventLoop()
        QtCore.QTimer.singleShot(450, loop.quit)
        getattr(loop, "exec", getattr(loop, "exec_", None))()
        card = button.findChild(QtWidgets.QWidget, "mayaMCPHoverCard")
        self.assertTrue(card.isVisible())
        labels = [w.text() for w in card.findChildren(QtWidgets.QLabel)]
        for text in (bridge.session_id, "Stop server", "Copy session ID", "Version", "v" + maya_agent.__version__):
            self.assertIn(text, labels)
        self.assertGreater(card.grab().toImage().pixelColor(5, 5).alpha(), 240)
        app.sendEvent(button, QtCore.QEvent(QtCore.QEvent.Leave))
        self.assertFalse(card.isVisible())
        _qt_click(app, button, QtCore.Qt.RightButton)
        self.assertEqual(app.clipboard().text(), "Maya MCP | session_id=" + bridge.session_id)
        self.assertIsNone(app.activePopupWidget())
        pending = queue.Queue()
        self.maya.utils.executeDeferred.side_effect = pending.put
        _qt_click(app, button, QtCore.Qt.LeftButton)
        pending.get(timeout=2)()
        self.assertEqual(bridge.state, "stopped")
        self.plugin["uninitializePlugin"](None)
        self.assertFalse(button.isVisible())
        self.assertFalse(card.isVisible())
        pending.get(timeout=2)()
        self.info.assert_called_once_with("Maya MCP | Server running")

    @skipUnless(OFFSCREEN, "run mayapy with QT_QPA_PLATFORM=offscreen for real Qt input")
    def test_qt_hover_highlights_icon_without_background_box(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        if app.platformName() != "offscreen":
            self.skipTest("never use the desktop window in tests")
        # Mirror Maya 2024+ where formLayout stretches the 22x22 slot vertically (34x52 at 150% DPI).
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        host.resize(34, 52)
        host.show()
        self.maya.OpenMayaUI.MQtUtil.findControl.return_value = getCppPointer(host)[0]
        self.plugin["run_path"] = run_path
        self._load()
        button = host.findChild(QtWidgets.QAbstractButton, "mayaMCPStatus")
        idle = host.grab().toImage()
        bg = idle.pixelColor(0, 0)

        app.sendEvent(button, QtCore.QEvent(QtCore.QEvent.Enter))
        hovered = host.grab().toImage()
        changed = []
        brightened = 0
        for y in range(idle.height()):
            for x in range(idle.width()):
                c0, c1 = idle.pixelColor(x, y), hovered.pixelColor(x, y)
                if c0 != c1:
                    changed.append((x, y, c0, c1))
                    if c1.value() > c0.value():
                        brightened += 1
        # Top/bottom stretched padding and corners stay untouched (no hover rectangle).
        for pt in ((0, 0), (33, 0), (0, 51), (33, 51), (17, 2), (17, 49)):
            self.assertEqual(hovered.pixelColor(*pt), bg)
        self.assertGreater(brightened, 100)
        self.assertTrue(all(c0 != bg for _, _, c0, _ in changed))
        self.assertTrue(all(9 <= y < 43 for _, y, _, _ in changed))

        button.setDown(True)
        pressed = host.grab().toImage()
        self.assertEqual(pressed, idle)
        button.setDown(False)

        app.sendEvent(button, QtCore.QEvent(QtCore.QEvent.Leave))
        self.assertEqual(host.grab().toImage(), idle)
        self.plugin["uninitializePlugin"](None)

    def test_headless_never_schedules_or_loads_ui(self):
        self.cmds.about.side_effect = lambda **kw: "2024" if kw.get("version") else True
        with redirect_stdout(io.StringIO()):
            server.agent_server().stop()
        self._load()
        self.maya.utils.executeDeferred.assert_not_called()
        self.cmds.loadPlugin.assert_not_called()
        self.cmds.symbolButton.assert_not_called()
        self.cmds.optionVar.assert_not_called()
        self.assertFalse(self.module.exists())

    def test_unavailable_plugin_does_not_break_bridge(self):
        self.cmds.loadPlugin.side_effect = RuntimeError("not available")
        with redirect_stdout(io.StringIO()):
            bridge = server.agent_server()
        self.assertTrue(bridge.handle_health()[1]["ok"])
        self.assertFalse(self.options)
        self.assertFalse(maya_agent._bridge_listeners)
        bridge.stop()

    def test_missing_anchor_leaves_command_line_alone(self):
        self.controls["commandForm|editor"]["image"] = "anotherTool.png"
        self._load()
        self.cmds.warning.assert_called_once()
        self.assertNotIn("mayaMCPButton", self.controls)
        self.assertFalse(maya_agent._bridge_listeners)
        self.assertTrue(all(kw.get("query") for _, kw in self.cmds.formLayout.call_args_list))
        self.cmds.deleteUI.assert_not_called()
