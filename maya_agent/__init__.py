"""maya_agent -- clean Maya control for AI.

The package top level never imports ``maya``; ``maya.*`` is imported lazily only
inside the server/capture code paths that run inside Maya, so this package
imports cleanly in any Python environment.

Public entry points (nothing else is re-exported at the top level):

* :func:`agent_server` -- start the in-Maya HTTP server (runs INSIDE Maya).
* :func:`run_maya` -- start a GUI or headless Bridge and return its session.
* :func:`exec_code` -- pure client: run a code file in a RUNNING server, return
  ``{stdout, logs, error}``.

Internals (submodules ``config``, ``protocol``, ``client``, ``server``,
``launcher`` and the ``MayaExecError`` / ``ServerNotRunning`` types) are reached
by explicit submodule import when genuinely needed, e.g.
``from maya_agent.client import MayaExecError``.
"""

from __future__ import annotations

import sys
from importlib import import_module

__version__ = "2.0.0"

# A host can subscribe before the first launch, without importing the HTTP stack.
_bridge_listeners = set()


def _current_bridge():
    return getattr(sys.modules.get(__name__ + ".server"), "_active_server", None)


# The stdio process never serves HTTP; Maya never needs the client or launcher.
_ENTRY_POINTS = {
    "agent_server": ".server",
    "run_maya": ".launcher",
    "exec_code": ".client",
}
__all__ = list(_ENTRY_POINTS)


def __getattr__(name):
    module = _ENTRY_POINTS.get(name)
    if module is None:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    entry = getattr(import_module(module, __name__), name)
    globals()[name] = entry
    return entry


def __dir__():
    return sorted(set(globals()) | set(__all__))
