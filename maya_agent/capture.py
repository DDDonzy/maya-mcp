"""Leveled output capture for in-Maya code execution.

Standard-library only at import; ``maya.api.OpenMaya`` is imported lazily in
:meth:`__enter__` so the module imports without Maya present.
"""

from __future__ import annotations

import tempfile
from collections import Counter

from . import config, protocol

STDOUT_LIMIT = 4096
LOG_LIMIT = 5  # per level, so noisy commands cannot crowd out later errors
LOG_TEXT_LIMIT = 320
TRACE_LIMIT = 4096


class CommandOutputCapture:
    """Capture Maya command output by level.

    DISPLAY and Python writes share :meth:`stdout`; other message types become
    structured ``logs`` samples. The callback MUST be
    removed on exit or Maya crashes on the next emit.
    """

    encoding = "utf-8"

    def __init__(self):
        self.stdout_parts = []
        self.logs = []
        self._stdout_chars = 0
        self._counts = Counter()
        self._pending = []
        self._file = None
        self._file_error = None
        self._cb_id = None
        self._om = None

    def __enter__(self):
        import maya.api.OpenMaya as om  # lazy: only reachable inside Maya

        self._om = om
        self._cb_id = om.MCommandMessage.addCommandOutputCallback(self._on_output)
        return self

    def _write_event(self, level, text):
        if level:
            self._file.write("[%s] " % level)
        self._file.write(text)
        if level and not text.endswith("\n"):
            self._file.write("\n")

    def _record(self, level, text, overflow):
        """Keep only the small prefix in memory. Spill in original event order."""
        if self._file_error:
            return
        if not self._file and not overflow:
            self._pending.append((level, text))
            return
        try:
            if not self._file:
                self._file = tempfile.NamedTemporaryFile(
                    dir=str(config.get_log_dir()), prefix="exec-", suffix=".log",
                    mode="w", encoding="utf-8", newline="", delete=False,
                )
                for event in self._pending:
                    self._write_event(*event)
                self._pending.clear()
            self._write_event(level, text)
        except (OSError, UnicodeError) as exc:
            # A full disk must not interrupt the user's script or imply a complete log.
            self._file_error = str(exc)

    def write(self, text):
        """Shared stream for Python print and Maya DISPLAY; never deduplicate it."""
        if not isinstance(text, str):
            raise TypeError("write() requires a string")
        if text:
            remaining = max(0, STDOUT_LIMIT - self._stdout_chars)
            self._stdout_chars += len(text)
            if remaining:
                self.stdout_parts.append(text[:remaining])
            self._record(None, text, len(text) > remaining)
        return len(text)

    def flush(self):
        if self._file:
            try:
                self._file.flush()
            except OSError as exc:
                self._file_error = str(exc)

    def isatty(self):
        return False

    def _on_output(self, message, message_type, *args):
        if not message:
            return
        mtype = int(message_type)
        if mtype == protocol.MessageType.DISPLAY:
            self.write(message)
            return
        level = protocol.LEVEL_NAME.get(mtype, "info")
        self._counts[level] += 1
        over_limit = len(message) > LOG_TEXT_LIMIT
        self._record(level, message, over_limit or self._counts[level] > LOG_LIMIT)
        samples = [entry for entry in self.logs if entry["level"] == level]
        if not over_limit and level in ("warning", "error"):
            for entry in samples:
                if entry["text"] == message and not entry.get("truncated"):
                    entry["count"] = entry.get("count", 1) + 1
                    return
        if len(samples) < LOG_LIMIT:
            entry = {"level": level, "text": message[:LOG_TEXT_LIMIT]}
            if over_limit:
                entry["truncated"] = True
            self.logs.append(entry)

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self._cb_id is not None:
                self._om.MMessage.removeCallback(self._cb_id)
                self._cb_id = None
        finally:
            if self._file:
                try:
                    self._file.close()
                except OSError as exc:
                    self._file_error = str(exc)

    def stdout(self) -> str:
        text = "".join(self.stdout_parts)
        return text[:-1] if text.endswith("\n") else text

    def record_error(self, outcome):
        if outcome.error:
            self._record("exception", outcome.error, len(outcome.error) > 1024)
            self._record("traceback", outcome.traceback, len(outcome.traceback) > TRACE_LIMIT)

    def result(self, outcome):
        result = {"ok": not outcome.error, "stdout": self.stdout(), "logs": self.logs}
        if outcome.error:
            trace = outcome.traceback
            if len(trace) > TRACE_LIMIT:
                # Keep stack context even if the exception message alone fills the tail.
                trace = trace[:TRACE_LIMIT // 2 - 5] + "\n...\n" + trace[-TRACE_LIMIT // 2:]
            result.update(error_code=protocol.ERR_EXECUTION, execution_state=outcome.execution_state,
                          error_type=outcome.error_type, error=outcome.error[:1024],
                          traceback=trace)
            if outcome.exit_code is not None:
                result["exit_code"] = outcome.exit_code
        if outcome.undo_opened is False:
            result["undo_opened"] = False
        if outcome.undo_closed is False:
            result["undo_closed"] = False
        if outcome.undo_error:
            result["undo_error"] = outcome.undo_error[:512]
        if self._counts.get("error"):
            result["error_log_count"] = self._counts["error"]
        if self._file or self._file_error:
            result.update(truncated=True, stdout_chars=self._stdout_chars,
                          log_counts=dict(self._counts))
            if self._file_error:
                result["output_error"] = self._file_error
            else:
                result["full_output_path"] = self._file.name
        return result
