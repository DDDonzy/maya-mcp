# Maya MCP

[English](./README.md) | **简体中文**

Maya MCP（`maya-agent`）通过 Model Context Protocol 将 AI 客户端连接到本机的 Autodesk Maya。你可以让 AI 检查当前场景、运行 Maya Python 脚本、在 GUI 或 Headless 中渲染相机预览，或启动独立的无界面实例处理批量任务。

项目使用 Maya 自带的 Python 和 Qt，无需另装 Python 包或客户端插件。目标兼容 Maya 2022–2027（Python 3.7–3.13）。由于服务可以执行 Python 代码，请仅在可信的本机环境中使用。

## 安装

需要已安装的 Maya 和支持 **stdio MCP** 的客户端，例如 Claude Code、Claude Desktop、Cursor、Windsurf、Codex 或 Cline。以下以 Windows 为例，两种方式任选其一。

### 方式一：让 AI 安装（推荐）

将下面的提示词发给能访问本机文件、执行命令的 AI 助手：

```text
请帮我安装并配置 Maya MCP：https://github.com/DDDonzy/maya-mcp.git

1. 将仓库克隆到本地目录（例如 ~/mcp/maya-mcp），已有副本则复用。
2. 查找已安装的 Maya 版本及其 bin/mayapy.exe，列出可选版本并与我确认默认版本。
3. 在当前客户端的 MCP 配置中添加 maya-agent，保留其他服务和设置。
   command 使用选定的 mayapy.exe，args 只包含 mcp_server.py 的绝对路径，env 设置 PYTHONUTF8=1。
4. 在仓库的 config.local.json（已加入 .gitignore，格式见 config.example.json）中设置 maya_version（例如 "2024"），保留其他设置。
5. 无需启动 Maya，验证 initialize 的 serverInfo.version 为 2.1.1，且 tools/list 返回 3 个工具（maya_session、maya_exec、maya_capture_viewport）。
```

### 方式二：手动配置

1. 克隆或下载[本仓库](https://github.com/DDDonzy/maya-mcp)到本机，例如 `D:\tools\maya-mcp`。
2. 将以下 [配置示例](./mcp_config.example.json) 中的 `maya-agent` 合并到客户端的 `mcpServers`，保留其他服务。把 `command` 和 `args` 中的路径改为本机的绝对路径。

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

3. 重新加载客户端的 MCP 配置，确认 `maya-agent` 已连接并列出 3 个工具。首次让 AI 启动新实例前，[选择默认 Maya 版本](./docs/zh-CN/mcp-tools.md#maya_session)。

**升级时**，MCP 服务或 CLI 与 Maya 内的 Bridge 必须使用完全相同的产品版本，补丁号也必须一致。请[同时更新两端](./docs/zh-CN/usage.md)后重新接入。

---

**安装后**：[连接 Maya 与状态按钮](./docs/zh-CN/usage.md) · [MCP 工具参考](./docs/zh-CN/mcp-tools.md) · [CLI 与 Python](./docs/zh-CN/cli.md) · [开发与测试](./docs/zh-CN/development.md)
