# Maya MCP (`maya-agent`)

纯 Python 标准库实现的通用 **Autodesk Maya MCP（Model Context Protocol, stdio JSON-RPC 2.0）** 服务与 CLI，适用于任意支持 MCP 的 AI Agent（Claude Code / Claude Desktop / Cursor / Windsurf / Codex / Cline 等）。

无需外部 `SKILL.md`、`AGENTS.md` 或特定客户端插件，所有工作流指引与工具 Schema 均通过标准 MCP `initialize.instructions` 和 `tools/list` 原生提供。

---

## 特性

- **零外部依赖、免装系统 Python**：直接用 Maya 自带的 `mayapy.exe` 运行（兼容 Maya 2022–2027 / Python 3.7–3.13）。
- **多版本自动探测与首次询问**：自动扫描本机已安装的 Maya 版本；首次使用时通过 `maya_config` 列出本地版本并询问默认版本，后续也支持单次指定任意版本启动（如 `version="2024"`），内置跨版本环境变量隔离。
- **主线程安全与原子撤销**：GUI 模式下通过 `executeDeferred` 串行调度到主线程并包裹单个 `cmds.undoInfo` 撤销块；支持无头 `mayapy` 与交互式 GUI `maya.exe` 双模式平滑切换。
- **干净的视口截图**：独立 `/capture_viewport` 接口（`playblast` + `M3dView` 兜底），不污染 Maya `__main__` 命名空间，默认仅返回文件路径元数据（`return_image=false`）节省上下文。

---

## 快速安装

### 方式一：让 AI 自动安装（推荐）

直接把下面这段提示词复制发给你正在使用的任意 AI Agent，即可自动完成克隆、探测本地 Maya 与写入 MCP 配置：

```text
请帮我安装并配置 Maya MCP：https://github.com/DDDonzy/maya-mcp.git

要求：
1. 将仓库克隆到合适的本地目录（例如 ~/mcp/maya-mcp）。
2. 自动探测我电脑上已安装的所有 Autodesk Maya 版本（查找各安装目录下的 bin/mayapy.exe），直接使用 Maya 自带的 mayapy.exe，不需要依赖系统 Python。
3. 如果检测到多个 Maya 版本，列出全部版本并询问我默认使用哪一个；如果只有一个版本，确认后直接使用。
4. 直接将标准 mcpServers 配置写入当前客户端的 MCP 配置文件（command 为目标版本的 mayapy.exe，args 为 <本地目录>/mcp_server.py，env 设置 PYTHONUTF8=1），无需运行 PowerShell 脚本。
5. 将我选定的默认版本写入 <本地目录>/config.json（例如 {"port": 45719, "maya_version": "2024"}），并测试 mcp_server.py 能正常响应 initialize 和 tools/list。
```

### 方式二：手动配置（免跑任何脚本）

1. 克隆或下载本仓库到本地任意目录（例如 `D:\tools\maya-mcp`）。
2. 将下面这段标准配置加入你的 MCP 客户端（可参考 [mcp_config.example.json](./mcp_config.example.json)，把 `command` 和 `args` 替换为你本机的真实路径）：

```json
{
  "mcpServers": {
    "maya-agent": {
      "command": "C:\\Program Files\\Autodesk\\Maya2024\\bin\\mayapy.exe",
      "args": [
        "D:\\tools\\maya-mcp\\mcp_server.py"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

3. 重载客户端即可。首次使用时 AI 会自动探测本机所有 Maya 版本并询问你的默认版本偏好。

### 方式三：Windows 辅助脚本（可选）

如果不方便手动改 JSON，也可以在仓库目录运行一次可选脚本自动探测最新 Maya 并生成本地 `mcp_config.json`：

```powershell
.\install.ps1                    # 自动探测最新已安装的 Maya
.\install.ps1 -Version 2024      # 指定固定使用 Maya 2024
.\install.ps1 -MayaDir "D:\Autodesk\Maya2025"
```

---

## MCP 工具列表

| 工具 | 说明 |
| --- | --- |
| `maya_config` | 探测本机所有已安装 Maya 版本与当前默认配置（返回 `initialized` 状态），或持久化保存默认 `maya_version`（如 `"2024"` / `"auto"`）与 `port` |
| `maya_status` | 查询服务运行状态、模式（`gui` / `headless`）、`busy` 状态、Maya 版本、PID 和端口 |
| `maya_start` | 启动无头 `mayapy` 或交互式 GUI `maya.exe`（支持 `gui`、`version`、`port`） |
| `maya_exec_code` | 在 Maya 主线程串行执行内联 Python，返回 `{stdout, logs, error}`（GUI 模式自动包裹 undo chunk） |
| `maya_exec_file` | 在 Maya 中执行 UTF-8 `.py` 脚本，支持 `args` 作为 `sys.argv[1:]` |
| `maya_capture_viewport` | 截取当前 GUI 视口 PNG（默认 `return_image=false` 仅返回 `{path, width, height, frame}`，传 `return_image=true` 附带图片） |
| `maya_shutdown` | 干净停止 `agent_server`（无头模式下同时退出 `mayapy` 进程） |

---

## 连接已经打开的 Maya

如果你想让 AI 直接控制当前已经打开的 GUI Maya，在 Maya 的 **Script Editor（Python 标签页）** 中运行：

```python
import sys
maya_agent_dir = r"<本地 maya-mcp 目录路径>"
if maya_agent_dir not in sys.path:
    sys.path.insert(0, maya_agent_dir)
from maya_agent import agent_server
agent_server()  # 如需自定义端口：agent_server(port=45720)
```

看到 `[maya_agent] ✅ listening on 127.0.0.1:45719` 后即可直接对话控制。

---

## CLI 用法（可选）

可直接用任意版本 Maya 自带的 `mayapy.exe` 调用 `cli.py`：

```powershell
$MAYAPY = "C:\Program Files\Autodesk\Maya2024\bin\mayapy.exe"

& $MAYAPY cli.py config
& $MAYAPY cli.py config --version 2024
& $MAYAPY cli.py status
& $MAYAPY cli.py run_maya --gui --version 2024
& $MAYAPY cli.py exec_code "import maya.cmds as cmds; print(cmds.about(version=True))"
& $MAYAPY cli.py capture_viewport --width 1280 --height 720
& $MAYAPY cli.py shutdown
```

---

## 目录结构

```text
maya-mcp/
├── mcp_server.py            # Stdio JSON-RPC 2.0 MCP 服务（内置标准 instructions）
├── cli.py                   # CLI 入口（通过 mayapy.exe 运行）
├── install.ps1              # 可选 Windows 自动探测配置脚本
├── mcp_config.example.json  # 标准 MCP 客户端配置模板
├── config.json              # 默认端口与 Maya 版本配置
├── README.md
└── maya_agent/              # 核心纯标准库包（config / launcher / server / client / viewport / executor / capture / protocol）
```
