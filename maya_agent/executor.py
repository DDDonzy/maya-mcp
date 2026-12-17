"""Server-side code execution for maya_agent.

Standard-library only at import. Runs Python in the ``__main__`` namespace so
imports/variables persist across requests (like Maya's Script Editor).
"""

from __future__ import annotations

import os
import sys
import traceback

# This function's name as it appears in tracebacks; used to strip the executor's
# own frames so users see only frames from their own code.
_EXEC_ENTRY_NAME = "run_user_code"


class ExecOutcome:
    """Result of executing one snippet: an error trace, undo warnings, or nothing."""

    __slots__ = (
        "error", "error_type", "traceback", "exit_code", "execution_state",
        "undo_opened", "undo_closed", "undo_error",
    )

    def __init__(self):
        self.error = None
        self.error_type = None
        self.traceback = None
        self.exit_code = None
        self.execution_state = None
        self.undo_opened = None
        self.undo_closed = None
        self.undo_error = None


def _trim_internal_frames(tb):
    """Drop :data:`_EXEC_ENTRY_NAME` and frames above it from a traceback."""
    node = tb
    while node is not None:
        if node.tb_frame.f_code.co_name == _EXEC_ENTRY_NAME:
            return node.tb_next or node
        node = node.tb_next
    return tb


def run_user_code(
    code: str,
    filename: str = "<agent>",
    argv=None,
    *,
    undo_chunk: bool = True,
    is_gui: bool = False,
) -> ExecOutcome:
    """Execute ``code`` in ``__main__`` with a temporary script context.

    Output (``print``, warnings, errors) is captured by the server's
    :class:`~.capture.CommandOutputCapture`, not here. User exceptions are
    captured into the outcome, not raised. The caller validates ``filename``
    and ``argv`` before dispatch.

    When ``is_gui and undo_chunk`` is True, execution is wrapped in a single
    Maya undo chunk so the entire script can be undone atomically.
    """
    out = ExecOutcome()
    if not code.strip():
        return out

    argv = [] if argv is None else argv
    g = sys.modules["__main__"].__dict__
    had_file = "__file__" in g
    saved_file = g.get("__file__")
    saved_argv = sys.argv
    saved_path = sys.path
    saved_argv_contents = list(saved_argv)
    saved_path_contents = list(saved_path)

    g["__file__"] = filename
    sys.argv = [filename] + list(argv)
    if filename == "<agent>":
        sys.path = list(saved_path)
    else:
        script_dir = os.path.dirname(os.path.realpath(filename))
        sys.path = [script_dir] + list(saved_path)

    chunk_opened = False
    started = False
    try:
        compiled = compile(code, filename, "exec", dont_inherit=True)
        if is_gui and undo_chunk:
            try:
                import maya.cmds as cmds
                cmds.undoInfo(openChunk=True, chunkName="maya_agent:%s" % os.path.basename(filename))
                chunk_opened = True
            except Exception as exc:
                out.undo_opened = False
                out.undo_error = "openChunk failed: %s: %s" % (type(exc).__name__, exc)
        # A nested exec() or import can raise SyntaxError after earlier writes.
        started = True
        exec(compiled, g, g)
    except (Exception, SystemExit, KeyboardInterrupt) as e:
        out.execution_state = "failed" if started else "not_started"
        if isinstance(e, SystemExit):
            out.exit_code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        tb = _trim_internal_frames(e.__traceback__)
        out.error_type = type(e).__name__
        detail = str(e)
        out.error = "%s: %s" % (out.error_type, detail) if detail else out.error_type
        out.traceback = (
            "Traceback (most recent call last):\n"
            + "".join(traceback.format_tb(tb))
            + "".join(traceback.format_exception_only(type(e), e))
        )
    finally:
        if chunk_opened:
            try:
                import maya.cmds as cmds
                cmds.undoInfo(closeChunk=True)
            except Exception as exc:
                out.undo_closed = False
                out.undo_error = "closeChunk failed: %s: %s" % (type(exc).__name__, exc)
        if had_file:
            g["__file__"] = saved_file
        else:
            g.pop("__file__", None)
        saved_argv[:] = saved_argv_contents
        saved_path[:] = saved_path_contents
        sys.argv = saved_argv
        sys.path = saved_path

    return out
