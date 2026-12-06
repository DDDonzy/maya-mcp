"""maya_agent -- clean Maya control for AI.

The package top level never imports ``maya``; ``maya.*`` is imported lazily only
inside the server/capture code paths that run inside Maya, so this package
imports cleanly in any Python environment.

Public entry points (nothing else is re-exported at the top level):

* :func:`agent_server` -- start the in-Maya HTTP server (runs INSIDE Maya).
* :func:`run_maya` -- spawn a headless mayapy + server, poll until live.
* :func:`exec_code` -- pure client: run a code file in a RUNNING server, return
  ``{stdout, logs, error}``.

Internals (submodules ``config``, ``protocol``, ``client``, ``server``,
``launcher`` and the ``MayaExecError`` / ``ServerNotRunning`` types) are reached
by explicit submodule import when genuinely needed, e.g.
``from maya_agent.client import MayaExecError``.
"""

from __future__ import annotations

from .client import exec_code
from .launcher import run_maya
from .server import agent_server

__version__ = "1.2.0"

__all__ = [
    "agent_server",
    "run_maya",
    "exec_code",
]
