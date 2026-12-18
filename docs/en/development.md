# Development and testing

[Home](../../README.md) | [Connect Maya](./usage.md) | [MCP tools](./mcp-tools.md) | [CLI and Python](./cli.md) | [简体中文](../zh-CN/development.md)

## How requests reach Maya

```text
AI client -- MCP / stdio --> mcp_server.py --+
                                             +-- local HTTP / JSON --> Maya Bridge
CLI or Python -------------------------------+
```

1. The MCP server processes JSON-RPC 2.0 requests over stdio. Clients get guidance from `instructions` in the `initialize` response and tool definitions from `tools/list`. No separate `SKILL.md`, `AGENTS.md`, or client-specific plug-in is required.
2. Each time a Bridge starts, the operating system assigns it a loopback port. The Bridge registers connection details in `maya-agent/sessions/` under the system temporary directory. MCP, CLI, and Python callers select a target by `session_id`, not a global active instance.
3. Discovery checks identity and reads `server_version` from `/health`. The client requires an exact match with its `__version__` before posting or reusing a Bridge. Every operation carries `session_id` and `client_version`; the Bridge checks both before scheduling. A missing or different product version returns `version_mismatch` (HTTP 409 at the Bridge), independently of the Maya year and MCP `protocolVersion`.
4. GUI requests run serially on the main thread via `executeDeferred`. In headless mode, the thread that initialized Maya processes the queue.

**Use only on a trusted local machine.** The Bridge can execute arbitrary Python. A `session_id` identifies an instance; it is not an access credential.

## Repository layout

| Path | Purpose |
| --- | --- |
| [mcp_server.py](../../mcp_server.py) | MCP stdio server, instructions, and tool definitions |
| [cli.py](../../cli.py) | Command-line entry point |
| [maya_agent/](../../maya_agent/) | Configuration, launching, session registry, transport, execution, and viewport capture |
| [plug-ins/](../../plug-ins/) | Maya plug-in entry point, button, icons, and installer |
| [mcp_config.example.json](../../mcp_config.example.json) | MCP client configuration template |
| [config.example.json](../../config.example.json) | Default Maya version template (local overrides live in git-ignored `config.local.json`) |
| [tests/](../../tests/) | Offline regression tests |
| [docs/](../) | Guides in [English](./usage.md) and [Chinese](../zh-CN/usage.md) |

## Offline regression tests

Run from the repository root:

```bash
python -B -m unittest discover -s tests -v
```

The tests use temporary directories, in-memory test doubles, and independent stdio processes. They do not launch or connect to a working Maya instance. Without PySide, the image composition and button interaction tests are skipped. To include them, run the same command with Maya's `mayapy.exe` or a Python with PySide6 and set `QT_QPA_PLATFORM=offscreen` for the test process.

Offline tests cannot verify all behavior in Maya. Use an isolated blank scene to check main-thread dispatch, undo, plug-in auto-load, and viewport capture. Do not hot-reload the plug-in in a window with unsaved work.

For capture, try GUI and headless previews of an unsaved, animated scene in a dedicated test project. Compare the actual poses, selection, time, Undo/Redo, render settings, modified flag and project images before and after a successful capture and an interrupted strip.

For `isolate=True`, capture the unobstructed target first, add an occluder, then compare `target` alone and `target` with isolation at the same frames. Check animated visibility, instance paths, Cached Playback ranges, and VP2 override cleanup on success and interruption. A risky pre-existing panel isolation must still reject the request without changing the panel.
