"""One local Bridge button beside Maya's native Script Editor button."""

import threading

from maya import OpenMaya, OpenMayaUI, cmds, mel, utils

import maya_agent


def _command_line_controls():
    line = mel.eval("$mayaMCPLine = $gCommandLine")
    form = line.rpartition("|")[0] or cmds.commandLine(line, query=True, parent=True)
    for child in reversed(cmds.formLayout(form, query=True, childArray=True) or []):
        path = form + "|" + child.rsplit("|", 1)[-1]
        if cmds.symbolButton(path, exists=True):
            image = cmds.symbolButton(path, query=True, image=True)
            if image and image.endswith("cmdWndIcon.png"):
                return form, line, path
    raise RuntimeError("Script Editor button not found in the command line")


class BridgeButton:
    def __init__(self, view_type):
        self._view_type = view_type
        self.view = None
        self.control = None
        self._start_failed = False
        self._stop_thread = None
        self._reported_session = None

    def mount(self):
        if self.control:
            return
        self.form, self.line, self.editor = _command_line_controls()
        # Maya's initCommandLine.mel changed the feedback field gap in 2024.
        self.gap = 7 if int(cmds.about(apiVersion=True)) >= 20240000 else 4
        # Keep Maya's native layout slot; only its Qt child handles input and paint.
        self.control = cmds.symbolButton("mayaMCPButton", parent=self.form, width=22,
                                         height=22, preventOverride=True)
        cmds.formLayout(
            self.form, edit=True,
            attachForm=[(self.control, "top", 1), (self.control, "bottom", 1)],
            attachControl=[(self.control, "right", 2, self.editor),
                           (self.line, "right", self.gap, self.control)],
        )
        ptr = OpenMayaUI.MQtUtil.findControl(self.control)
        if not ptr:
            raise RuntimeError("Maya did not create the command line control")
        self.view = self._view_type(int(ptr), self._toggle, self._copy_text, version=maya_agent.__version__)
        maya_agent._bridge_listeners.add(self.refresh)
        self.refresh()

    def remove(self):
        maya_agent._bridge_listeners.discard(self.refresh)
        if self.view is not None:
            self.view.dispose()
        if self.control and cmds.symbolButton(self.control, exists=True):
            if cmds.symbolButton(self.editor, exists=True):
                cmds.formLayout(self.form, edit=True,
                                attachControl=[(self.line, "right", self.gap, self.editor)])
            cmds.deleteUI(self.control, control=True)
        self.view = None
        self.control = None

    def refresh(self):
        if not self.control or not cmds.symbolButton(self.control, exists=True):
            maya_agent._bridge_listeners.discard(self.refresh)
            return
        bridge = maya_agent._current_bridge()
        state = bridge.state if bridge else ("error" if self._start_failed else "stopped")
        if state == "running":
            self._start_failed = False
        session_id = bridge.session_id if state in ("running", "busy") else None
        self.view.set_status(state, session_id)
        if state not in ("running", "stopped") or session_id == self._reported_session:
            return

        # Wait for the Bridge's stdout to finish before writing Maya's feedback line.
        def report():
            if not self.control or bridge is not maya_agent._current_bridge():
                return
            if session_id != self._reported_session and (bridge is None or bridge.state == state):
                self._reported_session = session_id
                OpenMaya.MGlobal.displayInfo("Maya MCP | Server " + state)

        utils.executeDeferred(report)

    def _copy_text(self):
        bridge = maya_agent._current_bridge()
        if bridge is not None and bridge.state in ("running", "busy"):
            return "Maya MCP | session_id=" + bridge.session_id

    def _toggle(self, *_):
        if self._stop_thread and self._stop_thread.is_alive():
            return
        bridge = maya_agent._current_bridge()
        if bridge is None or bridge.state == "stopped":
            if self._start_failed:
                return
            try:
                maya_agent.agent_server()
            except Exception as exc:
                self._start_failed = True
                self.refresh()
                cmds.warning("Maya MCP: %s" % exc)
            return
        if bridge.state != "running":
            return

        def stop():
            try:
                bridge.stop()
            except Exception as exc:
                utils.executeDeferred(cmds.warning, "Maya MCP: %s" % exc)
                utils.executeDeferred(self.refresh)

        # HTTP shutdown waits for the listener. Never block Maya's UI on it.
        self.view.set_status("busy", None)
        self._stop_thread = threading.Thread(target=stop, daemon=True)
        self._stop_thread.start()
