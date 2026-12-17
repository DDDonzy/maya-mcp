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
3. Discovery checks live session identity. Each operation verifies the ID again, so an old ID is rejected even if another process reuses the port. GUI requests run serially on the main thread via `executeDeferred`. In headless mode, the thread that initialized Maya processes the queue.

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

The tests use temporary directories, in-memory test doubles, and independent stdio processes. They do not launch or connect to a working Maya instance. You can also use Maya's `mayapy.exe` to run the available Qt interaction checks.

Offline tests cannot verify all behavior in Maya. Use an isolated blank scene to check main-thread dispatch, undo, plug-in auto-load, and viewport capture. Do not hot-reload the plug-in in a window with unsaved work.
