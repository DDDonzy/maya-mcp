# Connect Maya

[Installation](../../README.md) | [MCP tools](./mcp-tools.md) | [CLI and Python](./cli.md) | [Development and testing](./development.md) | [简体中文](../zh-CN/usage.md)

Installing the MCP server makes the tools available to your AI client. It does not connect the client to a scene. The **Bridge** is a local service that runs inside a Maya process. Choose which Maya instance to use:

- **Work in an open window:** Look for the ![plug](../../plug-ins/icons/bridge.svg) button to the left of the Script Editor button on Maya's command line. Click it if the light is gray. Green means the Bridge is already running. If the button is missing, follow the first-time setup below.
- **Start a new GUI or headless instance:** Ask your AI client to [launch Maya](./mcp-tools.md#maya_manage). The new instance starts its own Bridge. You do not need to run a script in Maya.

## Connect an open window for the first time

In the target window, open **Script Editor**, select the **Python** tab, and run the following code. Replace `D:\tools\maya-mcp` with the local directory containing `mcp_server.py`.

```python
import sys

maya_agent_dir = r"D:\tools\maya-mcp"
if maya_agent_dir not in sys.path:
    sys.path.insert(0, maya_agent_dir)

from maya_agent import agent_server
agent_server()
```

When you see `[maya_agent] ready session_id=m_...`, the Bridge is running. Your AI client can now discover the window with `maya_context()`. Do not call `agent_server()` again while the Bridge is running.

If you have several Maya windows open, right-click the plug in the target window and paste the copied text into your AI client. For example:

```text
Maya MCP | session_id=m_0123456789abcdef0123456789abcdef
```

A `session_id` identifies one run of the Bridge, not a scene file. Changing scenes does not change the session. Stopping and restarting the Bridge gives you a new ID.

## Status button

| Light | Status in this window | Left-click action |
| --- | --- | --- |
| Gray | Stopped | Start the Bridge |
| Green | Running | Stop the Bridge without closing Maya or the scene |
| Orange | Busy | None |
| Red | Bridge error | None; no automatic retry |

The light shows the state of the Bridge in this window, not whether an AI client is connected. It pulses while running and pauses when the button is hidden. Hover for a card showing the status, session ID, and mouse actions. Right-click to copy the current session. If no session is available, the clipboard stays unchanged.

### Auto-load and repair

After the first successful GUI Bridge start, the installer registers [mayaMCP.py](../../plug-ins/mayaMCP.py) when Maya is idle. It records the installation root in `<MAYA_APP_DIR>/<version>/modules/mayaMCP.mod` without editing `Maya.env` or `userSetup.py`. On subsequent launches, Maya **loads the button, not the Bridge**. Headless instances do not load the UI.

- To disable automatic loading, clear **Auto load** for `mayaMCP` in Maya's Plug-in Manager.
- If you moved the installation, check that `mayaMCP.mod` points to the new project root, not its `plug-ins` subdirectory. The installer will not overwrite a conflicting file.
- If the button is missing after an upgrade, or you want to re-enable it, run the following in the Python tab of the Script Editor in a **blank Maya window**. Replace the installation path first. This restores the module file and enables auto-load without starting the Bridge or unloading an existing plug-in.

```python
from runpy import run_path

run_path(r"D:\tools\maya-mcp\plug-ins\ui_installer.py")["install"](manual=True)
```

If a custom layout hides the Script Editor button from the plug-in, the plug-in warns you and leaves the layout alone. You can still start the Bridge with the first-time setup script.

## Upgrade from a port-based version

Restart the MCP client and reconnect using the updated Bridge. Remove port arguments from scripts and launch commands. Discover sessions with `maya_context()` or the CLI `status` command, then target one with `session_id` or `--session-id`. The old `port` key in `config.json` is ignored and removed the next time you explicitly save a version.

## Measure connection time

In an open Maya window **without a running Bridge**, keep the `sys.path` setup from the first script and replace its last two lines with the code below. This measures import and Bridge startup time, not the time it takes to launch Maya itself.

```python
from time import perf_counter

t0 = perf_counter()
from maya_agent import agent_server
t1 = perf_counter()
agent_server()
t2 = perf_counter()
print("import %.1f ms, bridge %.1f ms" % ((t1 - t0) * 1000, (t2 - t1) * 1000))
```
