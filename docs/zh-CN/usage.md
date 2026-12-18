# 连接 Maya

[安装](../../README.zh-CN.md) | [MCP 工具](./mcp-tools.md) | [CLI 与 Python](./cli.md) | [开发与测试](./development.md) | [English](../en/usage.md)

安装 MCP 服务后，AI 客户端能列出工具，但还没有连接到你的场景。**Bridge** 是在 Maya 进程内运行的本地服务。先决定要用哪个 Maya：

- **继续使用已打开的窗口**：查看底部命令行、Script Editor 左侧的 ![插头](../../plug-ins/icons/bridge.svg) 按钮。灰灯时左键启动，绿灯时已可使用。没有按钮时，按下方步骤首次接入。
- **新建 GUI 或 Headless 实例**：让 AI [启动 Maya](./mcp-tools.md#maya_session)。新实例会启动自己的 Bridge，无需在 Script Editor 中执行代码。

## 首次接入已打开的窗口

在目标窗口的 **Script Editor → Python** 标签页运行以下代码。把 `D:\tools\maya-mcp` 替换为包含 `mcp_server.py` 的本地安装目录。

```python
import sys

maya_agent_dir = r"D:\tools\maya-mcp"
if maya_agent_dir not in sys.path:
    sys.path.insert(0, maya_agent_dir)

from maya_agent import agent_server
agent_server()
```

看到 `[maya_agent] ready session_id=m_...` 即表示 Bridge 已启动。让 AI 调用 `maya_session(action="list")` 即可发现该窗口。已有连接时不要重复运行 `agent_server()`。

如果打开了多个 Maya，右键点击目标窗口的插头，将复制的内容发给 AI，例如：

```text
Maya MCP | session_id=m_0123456789abcdef0123456789abcdef
```

`session_id` 标识 Bridge 的一次运行，不是场景文件。切换场景不等于更换会话；停止再启动 Bridge 后需使用新 ID。

## 状态按钮

| 指示灯 | 当前窗口的状态 | 左键操作 |
| --- | --- | --- |
| 灰色 | 未启动 | 启动 Bridge |
| 绿色 | 运行中 | 停止 Bridge，保留 Maya 和场景 |
| 橙色 | 忙碌 | 无操作 |
| 红色 | 服务异常 | 无操作，不自动重试 |

指示灯反映本窗口的 Bridge 状态，不表示 AI 已连接。运行时小灯会呼吸，隐藏按钮后动画暂停。悬停可分行查看状态、会话 ID 和按键说明。右键直接复制当前会话；没有有效会话时不会修改剪贴板。

### 自动加载与修复

首次在 GUI 中成功启动 Bridge 后，安装器会在 Maya 空闲时注册 [mayaMCP.py](../../plug-ins/mayaMCP.py)，并在 `<MAYA_APP_DIR>/<版本>/modules/mayaMCP.mod` 登记安装根目录，不修改 `Maya.env` 或 `userSetup.py`。下次正常打开 Maya 时**只加载按钮，不启动 Bridge**。Headless 不加载界面。

- 要关闭自动加载，在 Maya Plug-in Manager 中取消 `mayaMCP` 的 **Auto load**。
- 如果移动过安装目录，检查 `mayaMCP.mod` 是否指向新的安装根目录，而非 `plug-ins` 子目录。安装器不会覆盖冲突的文件。
- 如果升级后按钮缺失，或想重新启用它，在**空白 Maya 窗口**的 Script Editor（Python）中运行以下代码，先替换安装路径。这会补齐模块文件并启用自动加载，不会启动 Bridge 或卸载已加载的插件。

```python
from runpy import run_path

run_path(r"D:\tools\maya-mcp\plug-ins\ui_installer.py")["install"](manual=True)
```

如果自定义布局使插件找不到 Script Editor 按钮，插件会提示并跳过布局修改。仍可用首次接入脚本单独启动 Bridge。

## 同时更新两端

遇到 `version_mismatch` 时请先保存工作。只更新磁盘文件或重启 AI 客户端，不能替换 Maya 已加载的 Python 模块。

1. 确认 MCP 启动命令、Maya 插件或接入脚本指向同一版安装目录。重启 MCP 服务，保存工作后重启 Maya，不在工作场景中热重载。
2. 确认 `initialize` 返回的 `serverInfo.version` 为 `2.1.1`，`tools/list` 列出 `maya_session`、`maya_exec`、`maya_capture_viewport` 三个工具。
3. 重新接入 Bridge，调用 `maya_session(action="list")`，确认目标的 `bridge_version` 与服务版本完全一致，再使用新的 `session_id`。`version` 字段表示 Maya 版本，不是产品版本。

## 从 1.x 升级到 2.x

删除旧启动命令和脚本中的端口参数。本机默认配置改为保存在已加入 `.gitignore` 的 `config.local.json`（仍兼容读取旧版 `config.json` 并在下次保存时迁移，同时忽略并清理遗留的 `port` 键）。

| 1.x 接口 | 2.x 接口 | 关键变化 |
| --- | --- | --- |
| `maya_config` | `maya_session(action="config", ...)` | 不传 `version` 只读、传 `version` 写入；分离报告 `config_saved` 与 `sync_error` |
| `maya_status` | `maya_session(action="list", ...)` | 列举在线会话并附带缓存场景环境头（`file`、`modified`、`up_axis`、`linear_unit`、`fps`）；部分超时返回 `incomplete` / `unreachable` |
| `maya_start` | `maya_session(action="start", mode=...)` | 必须显式传 `mode`；`version` 与自定义路径互斥；默认新建，`reuse=True` 按需复用 |
| `maya_shutdown` | `maya_session(action="shutdown", session_id=...)` | 必须传 `session_id`；GUI 保持打开；有未保存修改的 Headless 拒绝退出 |
| `maya_exec_code` / `maya_exec_file` | `maya_exec(session_id=..., ...)` | 合并为同一入口；`session_id` 必填；兼顾场景查询与编辑；GUI 强制自动包裹单个撤销块 |
| `maya_capture_viewport` | `maya_capture_viewport(...)` | 统一用 `ogsRender` 离屏生成相机预览或拼图，不截取面板；默认内联出图；Headless 需指定 `session_id` |

## 测量接入耗时

在已经打开但**尚未接入**的 Maya 中，保留首次接入脚本设置 `sys.path` 的部分，用下方代码替换最后两行。它只测量导入和启动 Bridge 的时间，不包含启动 Maya 程序本身的时间。

```python
from time import perf_counter

t0 = perf_counter()
from maya_agent import agent_server
t1 = perf_counter()
agent_server()
t2 = perf_counter()
print("import %.1f ms, bridge %.1f ms" % ((t1 - t0) * 1000, (t2 - t1) * 1000))
```
