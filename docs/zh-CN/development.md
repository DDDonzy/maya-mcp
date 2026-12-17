# 开发与测试

[项目首页](../../README.zh-CN.md) | [连接 Maya](./usage.md) | [MCP 工具](./mcp-tools.md) | [CLI 与 Python](./cli.md) | [English](../en/development.md)

## 请求如何到达 Maya

```text
AI 客户端 ── MCP / stdio ──> mcp_server.py ──┐
                                             ├── 本机 HTTP / JSON ──> Maya Bridge
CLI 或 Python ───────────────────────────────┘
```

1. MCP 服务通过标准输入输出处理 JSON-RPC 2.0 请求。客户端从 `initialize` 响应的 `instructions` 和 `tools/list` 获取指引与工具定义，不需要单独的 `SKILL.md`、`AGENTS.md` 或专用客户端插件。
2. 每次启动 Bridge 时，操作系统分配本机回环端口。Bridge 在系统临时目录的 `maya-agent/sessions/` 下登记连接信息。MCP、CLI 和 Python 接口都通过 `session_id` 选择目标，不维护全局活动实例。
3. 发现实例时会核实在线身份，每次操作再校验 ID。即使端口被其他进程复用，旧 ID 也会被拒绝。GUI 通过 `executeDeferred` 将任务串行调度到主线程；Headless 由初始化 Maya 的线程处理队列。

**仅限可信本机。** Bridge 可执行任意 Python。`session_id` 用于识别实例，不是访问凭据。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| [mcp_server.py](../../mcp_server.py) | MCP stdio 服务、指引和工具定义 |
| [cli.py](../../cli.py) | 命令行入口 |
| [maya_agent/](../../maya_agent/) | 配置、启动、会话登记、通信、执行和视口截图 |
| [plug-ins/](../../plug-ins/) | Maya 插件入口、按钮、图标和自动安装 |
| [mcp_config.example.json](../../mcp_config.example.json) | MCP 客户端配置模板 |
| [config.example.json](../../config.example.json) | 默认 Maya 版本配置模板（本机配置保存在 `.gitignore` 的 `config.local.json`） |
| [tests/](../../tests/) | 离线回归测试 |
| [docs/](../) | [中文使用指南](./usage.md)和[英文使用指南](../en/usage.md) |

## 离线回归测试

在仓库根目录运行：

```bash
python -B -m unittest discover -s tests -v
```

测试使用临时目录、内存替身和独立的 stdio 进程，不启动或连接工作中的 Maya。还可以用 Maya 自带的 `mayapy.exe` 运行测试来覆盖可用的 Qt 交互检查。

离线测试不能代替真实 Maya 验收。请在独立空白场景中检查主线程调度、撤销、按钮自动加载和视口截图。不要在有未保存修改的工作窗口中热重载插件。
