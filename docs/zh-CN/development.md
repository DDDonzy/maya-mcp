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
3. 发现实例时核实在线身份，并读取 `/health` 的 `server_version`。只有与本地 `__version__` 完全一致时才可发送操作请求或复用 Bridge。每个操作请求携带 `session_id` 和 `client_version`，Bridge 在调度前再次核验两者。产品版本缺失或不同均返回 `version_mismatch`（Bridge 端为 HTTP 409），与 Maya 年份及 MCP 的 `protocolVersion` 无关。
4. GUI 通过 `executeDeferred` 将任务串行调度到主线程；Headless 由初始化 Maya 的线程处理队列。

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

测试使用临时目录、内存替身和独立的 stdio 进程，不启动或连接工作中的 Maya。没有 PySide 时会跳过图像合成和按钮交互测试。如需覆盖这些测试，请为测试进程设置 `QT_QPA_PLATFORM=offscreen`，并用 Maya 自带的 `mayapy.exe` 或装有 PySide6 的 Python 运行同一命令。

离线测试不能代替真实 Maya 验收。请在独立空白场景中检查主线程调度、撤销、按钮自动加载和视口截图。不要在有未保存修改的工作窗口中热重载插件。

截图验收时，请在独立测试项目中分别用 GUI、Headless 预览尚未保存的动画场景。核实画面中的实际姿势，并对比成功出图和中途打断拼图前后的选择、时间、Undo/Redo、渲染设置、修改标志和项目图片。

验收 `isolate=True` 时，先拍无遮挡基准，再添加挡板，按相同帧序分别测试只传 `target` 和追加绘制隔离。核对动画可见性、实例路径、Cached Playback 范围，以及成功和中断后 VP2 覆盖是否释放。若用户面板已处于可能导致错帧的孤立状态，请求仍应被拒绝，面板状态不变。
