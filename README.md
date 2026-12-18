# Maya MCP

**English** | [简体中文](./README.zh-CN.md)

Maya MCP (`maya-agent`) connects AI clients to Autodesk Maya on your machine through the Model Context Protocol. Ask your assistant to inspect a scene, run Maya Python scripts, render camera previews in GUI or headless Maya, or launch a separate headless instance for batch work.

Maya MCP uses the Python and Qt libraries bundled with Maya. No additional Python packages or client plug-ins are required. It targets Maya 2022-2027 (Python 3.7-3.13). The service can execute Python code, so use it only on a trusted local machine.

## Installation

You need Maya and a client that supports **MCP over stdio**, such as Claude Code, Claude Desktop, Cursor, Windsurf, Codex, or Cline. The examples below use Windows. Choose one installation method.

### Option 1: Ask your AI assistant to install it (recommended)

Send this prompt to an assistant that can access local files and run commands:

```text
Please install and configure Maya MCP: https://github.com/DDDonzy/maya-mcp.git

1. Clone the repository locally (for example, into ~/mcp/maya-mcp), or reuse an existing copy.
2. Find installed Maya versions and their bin/mayapy.exe files. List the options and confirm my preferred default.
3. Add maya-agent to this client's MCP configuration, preserving other servers and settings.
   Set command to the selected mayapy.exe, args to a list containing only the absolute path to mcp_server.py, and PYTHONUTF8=1 in env.
4. Set maya_version (for example, "2024") in the repository's config.local.json (git-ignored; see config.example.json), preserving other settings.
5. Without launching Maya, verify initialize (serverInfo.version 2.1.1) and the three tools in tools/list (maya_session, maya_exec, maya_capture_viewport).
```

### Option 2: Configure the client manually

1. Clone or download [this repository](https://github.com/DDDonzy/maya-mcp) to a local folder such as `D:\tools\maya-mcp`.
2. Merge the `maya-agent` entry from this [example configuration](./mcp_config.example.json) into your client's `mcpServers` without replacing other servers. Use your own absolute paths in `command` and `args`.

```json
{
  "mcpServers": {
    "maya-agent": {
      "command": "C:\\Program Files\\Autodesk\\Maya2024\\bin\\mayapy.exe",
      "args": ["D:\\tools\\maya-mcp\\mcp_server.py"],
      "env": { "PYTHONUTF8": "1" }
    }
  }
}
```

3. Reload the client's MCP configuration and check that `maya-agent` is connected and lists three tools. [Select a default Maya version](./docs/en/mcp-tools.md#maya_session) before asking your assistant to launch a new instance for the first time.

**Upgrading?** The MCP server or CLI and the in-Maya Bridge must use the exact same release, including the patch number. [Update both ends](./docs/en/usage.md) before reconnecting.

---

**After installation:** [Connect Maya and use the status button](./docs/en/usage.md) · [MCP tools](./docs/en/mcp-tools.md) · [CLI and Python](./docs/en/cli.md) · [Development and testing](./docs/en/development.md)
