# MCP 工具参考

[项目首页](../../README.zh-CN.md) | [连接 Maya](./usage.md) | [CLI 与 Python](./cli.md) | [开发与测试](./development.md) | [English](../en/mcp-tools.md)

以下示例用 Python 风格表示 MCP 调用参数，**不是**在 Maya Script Editor 中依次执行的函数。将 `<ID>` 换成目标 Bridge 的 `session_id`。

| 任务 | 工具 | 默认超时 |
| --- | --- | --- |
| 发现实例、查询场景 | [maya_context](#maya_context) | 30 秒 |
| 选择版本、启动或关闭 | [maya_manage](#maya_manage) | 启动 120 秒，关闭 30 秒 |
| 执行 Python | [maya_exec](#maya_exec) | 30 秒 |
| 获取一张 GUI 视口截图 | [maya_capture_viewport](#maya_capture_viewport) | 30 秒 |

## maya_context

```python
maya_context()
maya_context(session_id="<ID>", include=["scene", "selection", "timeline", "units"])
```

不传参数时只列出已接入的有效实例，每项包含 `session_id`、`mode`、`version`、`busy` 和 `pid`。没有实例时返回 `{"sessions":[]}`。`include` 只针对一个目标，在 Maya 主线程上按需读取场景、选择（数量及前 5 项）、时间轴和单位。

已知 ID 时直接调用目标工具，不需要先查询。省略 ID 时，执行、读取详情或截图必须能唯一确定目标；截图只考虑 GUI。多个候选会返回 `ambiguous_session`，不会根据忙闲状态或启动时间猜测。**关闭始终需要 ID。**

## maya_manage

### 选择版本

```python
maya_manage(action="config")
maya_manage(action="config", version="auto")
maya_manage(action="config", version="2024", sync_mcp_config=False)
```

仓库的 [config.json](../../config.json) 默认为 `{}`。首次启动前先查询配置。若 `initialized=false`，请用户选择已安装的年份，或选择 `"auto"` 跟随最新版本。已接入的窗口可以直接使用。

保存版本时默认同步仓库中**已有的** `mcp_config.json`。传 `sync_mcp_config=False` 可关闭同步。该选项不会替你修改 AI 客户端自己的全局配置。

### 启动与关闭

```python
maya_manage(action="start", mode="gui", version="2024")
maya_manage(action="start", mode="headless", version="2024", reuse=True)
maya_manage(action="shutdown", session_id="<ID>")
```

- 启动必须指定 `mode`，默认新建实例，返回包含 `session_id` 的摘要。单次启动可指定 `version`，或用 `maya_path`（GUI）/ `mayapy_path`（Headless）指定可执行文件。
- 只有允许沿用原场景时才传 `reuse=True`。只有唯一一个模式、版本均匹配的实例可以复用。启动超时后实例仍可能就绪，先查询再决定是否重新启动。
- 忙碌的实例拒绝关闭。GUI 返回 `modified`，只停止 Bridge，不退出 Maya。Headless 有未保存修改时拒绝关闭，否则由初始化线程清理并退出。`status: "accepted"` 只表示请求已受理，不表示进程已退出。

## maya_exec

```python
maya_exec(
    session_id="<ID>",
    code="import maya.cmds as c; j = c.ls(type='joint') or []; print(len(j), j[:5])",
)
maya_exec(session_id="<ID>", file_path="D:/pipeline/check.py", args=["--summary"], profile=True)
```

`code` 和 UTF-8 脚本的 `file_path` 必须二选一。只有文件模式接受字符串数组 `args`，脚本通过 `sys.argv[1:]` 读取。代码在 Maya 主线程的持久 `__main__` 命名空间中执行，可直接使用 `maya.cmds`、OpenMaya 和 MEL。

`session_id` 不标识场景。修改前在同一段 Python 中检查场景和操作前提。GUI 默认用 `undo_chunk=True` 把操作组合成一个撤销块，**失败时不会保证自动回滚**。

### 输出与性能

把中间数据留在 Maya，用 `print()` 返回结论、计数和少量样本。Python 输出和 Maya DISPLAY 消息按写入顺序采集，保留重复行。相同警告和错误合并计数。

- 默认最多返回 4096 个输出字符，每个日志级别最多 5 条样本，每条最多 320 个字符。
- 超限时返回 `truncated`、`stdout_chars`、`log_counts`，以及完整 UTF-8 日志的 `full_output_path`。写入失败时查看 `output_error`。执行失败也适用这些规则。
- 只有 `profile=True` 才返回 `performance`：`queue_ms`、`execute_ms`、`serialize_ms` 和 `result_bytes`。后两项衡量添加统计字段前的 Bridge JSON。

## maya_capture_viewport

```python
maya_capture_viewport(session_id="<GUI ID>", camera="persp", frame=12, return_image=True)
```

仅支持 GUI。每次生成一张 PNG，默认使用当前视口和当前帧，尺寸参数默认为 1280 × 720。可指定 `output_path`、`width`、`height`、`camera` 和 `frame`。默认在系统临时目录创建唯一文件，返回 `path`、`width`、`height`、`frame`；只有 `return_image=True` 才内联图片。

截图只使用本次临时目录里的 `playblast` 或 `M3dView` 结果，读取 PNG 的实际尺寸。恢复焦点、目标视口的相机和时间后才替换目标文件。失败时不会搜索或移动同名旧图。

日志和截图可能含场景信息。请按需清理系统临时目录 `maya-agent/` 下的相关文件。

## 超时与错误

`timeout` 单位为秒。stdio 按请求顺序处理，不是并发任务队列。失败时查看 `error_code`、`error_type`、`error`，以及可用的 HTTP 状态、`traceback` 和先前输出。

| `execution_state` | 含义 |
| --- | --- |
| `not_started` | 请求被拒绝、排队的回调被取消，或提交的脚本编译失败。脚本语句未执行。 |
| `running` | 等待超时时已经开始执行，代码可能仍在运行。 |
| `failed` | 运行时报错，可能已有部分修改。运行 `exec('if True')` 引发的 `SyntaxError` 也属于此类。 |
| `completed` | 操作已结束，但结果处理失败。 |
| `unknown` | 断连等原因导致执行结果不确定。 |

**不要盲目重放写操作。** 先核实当前场景和已有修改。脚本抛出 `KeyboardInterrupt` 或 `SystemExit` 不会终止 Headless 请求循环；后者另有 `exit_code`。空闲时的进程中断行为不变。
