"""Leveled output capture for in-Maya code execution.

Standard-library only at import; ``maya.api.OpenMaya`` is imported lazily in
:meth:`__enter__` so the module imports without Maya present.
"""

from __future__ import annotations

from . import protocol


class CommandOutputCapture:
    """Capture Maya command output by level.

    DISPLAY output (``print`` etc.) is line-buffered into :meth:`stdout`; every
    other message type becomes a structured ``logs`` entry. The callback MUST be
    removed on exit or Maya crashes on the next emit.
    """

    def __init__(self):
        self.stdout_parts: list[str] = []
        self.logs: list[dict] = []
        self._display_buf = ""
        self._cb_id = None
        self._om = None

    def __enter__(self):
        import maya.api.OpenMaya as om  # lazy: only reachable inside Maya

        self._om = om
        self._cb_id = om.MCommandMessage.addCommandOutputCallback(self._on_output)
        return self

    def _flush_display(self):
        if self._display_buf:
            self.stdout_parts.append(self._display_buf)
            self._display_buf = ""

    def _on_output(self, message, message_type, *args):
        if not message:
            return
        mtype = int(message_type)
        if mtype == protocol.MessageType.DISPLAY:
            self._display_buf += message
            while "\n" in self._display_buf:
                line, self._display_buf = self._display_buf.split("\n", 1)
                self.stdout_parts.append(line)
            return
        self._flush_display()
        self.logs.append(
            {"level": protocol.LEVEL_NAME.get(mtype, "info"), "text": message}
        )

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._flush_display()
        if self._cb_id is not None:
            self._om.MMessage.removeCallback(self._cb_id)
            self._cb_id = None
        return False

    def stdout(self) -> str:
        return "\n".join(self.stdout_parts)
