# CLI 与 Python

[项目首页](../../README.zh-CN.md) | [连接 Maya](./usage.md) | [MCP 工具](./mcp-tools.md) | [开发与测试](./development.md) | [English](../en/cli.md)

不使用 AI 客户端时，也可以通过 [cli.py](../../cli.py) 或 Python 操作同一批 Bridge。以下 PowerShell 示例在仓库根目录运行。将 `mayapy.exe` 路径和版本号改为本机安装的版本。`python -m maya_agent` 与 `python cli.py` 等价。

## 查看配置和在线实例

```powershell
$MAYAPY = "C:\Program Files\Autodesk\Maya2024\bin\mayapy.exe"
& $MAYAPY .\cli.py config
& $MAYAPY .\cli.py status
```

`config` 查看已安装版本和默认配置，`status` 列出已接入的实例。要**保存**默认版本，运行以下命令。可以将 `2024` 换为 `auto`，或加 `--no-sync-mcp` 跳过同步仓库内已有的 `mcp_config.json`。

```powershell
& $MAYAPY .\cli.py config --version 2024
```

`status` 中的 `version` 表示 Maya 版本，`bridge_version` 表示产品版本。产品版本不同或缺失时只列出诊断信息，操作会报 `version_mismatch`，需先[同时更新两端](./usage.md#同时更新两端)。

## 选择目标

**已有窗口**：先[接入 Maya](./usage.md)，从 `status` 结果或按钮复制的文本中取出 ID，把下面的示例 ID 替换掉。

```powershell
$id = "m_0123456789abcdef0123456789abcdef"
```

**另开窗口**：如果需要独立场景，改用以下命令启动新实例并取得 ID。省略 `--gui` 会启动 Headless。`--version` 与自定义路径（`--maya` / `--mayapy`）二选一，不可同时传入。仅在允许沿用场景时才使用 `--reuse`。

```powershell
$gui = & $MAYAPY .\cli.py run_maya --gui --version 2024 | ConvertFrom-Json
$id = $gui.session_id
```

## 查询、执行和截图

```powershell
& $MAYAPY .\cli.py status --session-id $id
& $MAYAPY .\cli.py exec_code --session-id $id "import maya.cmds as cmds; print(cmds.about(version=True))"
& $MAYAPY .\cli.py capture_viewport --session-id $id --width 1280 --height 720
& $MAYAPY .\cli.py capture_viewport --session-id $id --view front_right --view back_right --view back_left --view front_left --shading smooth
& $MAYAPY .\cli.py capture_viewport --session-id $id --view front --target "|Hero_GRP|Hair_GRP" --isolate
```

`capture_viewport` 在 GUI 和 Headless 中都使用 `ogsRender`，Headless 必须指定 `--session-id`。不传 `--camera` 或 `--view` 时，GUI 沿用活动面板机位，Headless 用 `three_quarter` 自动构图。预览渲染的是场景，不复刻面板叠加信息，需要可用的 VP2 图形上下文。默认输出 JPEG，`--output` 以 `.png` 结尾时输出 PNG。

重复传 `--view`（1–6 个预设或 `x,y,z` 方向）或使用 `--frames`（2–12 个帧号）生成拼图。`--target` 默认只构图，追加 `--isolate` 后仅绘制目标下的所有可见 DAG 对象。可重复传 `--target` 指定多个分支，并可重复传 `--hide`（例如 `--hide ui` 或 `--hide lights --hide cameras`）隐藏指定 VP2 对象类别；GUI 面板若开着 `Ctrl+1` 会在渲染前强制取消。`--distance`、`--shading` 和切帧限制详见[预览参数与求值限制](./mcp-tools.md#maya_capture_viewport)。

要执行本地 UTF-8 脚本，替换下方文件路径；每个参数使用一个 `--arg`，`--profile` 额外返回耗时和结果大小。

```powershell
& $MAYAPY .\cli.py exec_code --session-id $id --file D:/pipeline/check.py --arg=--summary --profile
```

仅在不再需要连接时执行关闭命令。GUI 只停止 Bridge，Headless 若有未保存修改则拒绝退出。详见[会话生命周期](./mcp-tools.md#maya_session)。

```powershell
& $MAYAPY .\cli.py shutdown --session-id $id
```

## Python 接口

在 Maya **外部**、仓库根目录运行。`run_maya()` 返回新实例摘要。以下示例会打开新窗口；已有会话时可跳过启动，直接把已知 ID 传给 `exec_code()`。

```python
from maya_agent import exec_code, run_maya

info = run_maya(gui=True, version="2024")
result = exec_code(
    session_id=info["session_id"],
    code="import maya.cmds as cmds; print(cmds.about(version=True))",
)
print(result)
```
