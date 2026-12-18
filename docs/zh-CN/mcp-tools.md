# MCP 工具参考

[项目首页](../../README.zh-CN.md) | [连接 Maya](./usage.md) | [CLI 与 Python](./cli.md) | [开发与测试](./development.md) | [English](../en/mcp-tools.md)

以下示例用 Python 风格表示 MCP 调用参数，**不是**在 Maya Script Editor 中依次执行的函数。将 `<ID>` 换成目标 Bridge 的 `session_id`。

| 任务 | 工具 | 默认超时 |
| --- | --- | --- |
| 发现实例、选择版本、启动或关闭 | [maya_session](#maya_session) | 启动 120 秒，其余 30 秒 |
| 查询场景或执行 Python | [maya_exec](#maya_exec) | 30 秒 |
| 渲染 GUI 或 Headless 场景的相机预览、拼图 | [maya_capture_viewport](#maya_capture_viewport) | 30 秒 |

## maya_session

### 发现在线会话

```python
maya_session(action="list")
maya_session(action="list", session_id="<ID>")
```

列出已接入的在线 Bridge，不阻塞 Maya 主线程。每项包含 `session_id`、`mode`、`version`（Maya 版本）、`bridge_version`（Maya MCP 产品版本）、`busy`、`pid`。同版 Bridge 可附带缓存的场景摘要 `scene`（`file`、`modified`、`up_axis`、`linear_unit`、`fps`，在 Bridge 启动、执行或截图后以及场景/单位/轴向事件触发时刷新）。没有实例时返回 `{"sessions":[]}`。若发现预算内有已登记 Bridge 未及时响应，还会额外返回 `incomplete: true`、`unreachable_count` 和 `unreachable`。传入 `session_id` 可直接查询单个 Bridge 的状态。

**两端的 Maya MCP 产品版本必须完全一致，包括补丁号。** 版本不同或缺失时，`list` 对该实例只返回诊断信息，不返回 `scene`。执行、截图（包括普通单图）、复用和关闭均报 `version_mismatch`，附带 `execution_state="not_started"`、`session_id`、`client_version` 和 `bridge_version`（缺失为 `null`）。不会跳过不匹配的窗口改选其他窗口，也不会自动重启、重试或降级。请[同时更新两端并重新接入](./usage.md#同时更新两端)。

**`maya_exec` 和关闭（`shutdown`）始终必须传入 `session_id`。** `maya_capture_viewport` 可指定 GUI 或 Headless 的 ID。省略 ID 时，只会选择唯一在线且没有其他不可达候选的 GUI；多个 GUI 或 GUI 探测不完整时返回 `ambiguous_session`。不会自动选择 Headless。

### 选择版本

```python
maya_session(action="config")
maya_session(action="config", version="auto")
maya_session(action="config", version="2024", sync_mcp_config=False)
```

本机默认配置保存在已加入 `.gitignore` 的 `config.local.json`（模板见 [config.example.json](../../config.example.json)）。兼容读取 1.x 遗留的 `config.json`，下次保存时迁移写入 `config.local.json`。首次启动前先查询配置：若 `initialized=false`，请用户选择已安装的年份或 `"auto"`。若先前配置的版本已被卸载，仍会结构化返回 `installed_versions` 与 `resolution_error`。配置文件损坏时返回 `config_error` 且绝不覆盖原文件。

保存版本时返回 `config_saved: true`，并默认同步仓库中**已有的** `mcp_config.json`（独立报告 `mcp_config_synced` 与任何 `sync_error`）。传 `sync_mcp_config=False` 可关闭同步。该选项不会替你修改 AI 客户端自己的全局配置。

### 启动与关闭

```python
maya_session(action="start", mode="gui", version="2024")
maya_session(action="start", mode="headless", version="2024", reuse=True)
maya_session(action="shutdown", session_id="<ID>")
```

- 启动必须指定 `mode`，默认新建实例，返回包含 `session_id` 的摘要。单次启动可在 `version` 与自定义可执行路径（GUI 用 `maya_path`、Headless 用 `mayapy_path`）之间**二选一**，同时传入会在启动前直接拒绝。
- 只有允许沿用原场景时才传 `reuse=True`。必须存在唯一匹配的在线实例且无同类不可达候选才能复用。启动超时后实例仍可能就绪，先查询再决定是否重新启动。
- 忙碌的实例拒绝关闭。GUI 返回 `modified`，只停止 Bridge，不退出 Maya。Headless 有未保存修改时拒绝关闭，否则由初始化线程清理并退出。`status: "accepted"` 只表示请求已受理，不表示进程已退出。

## maya_exec

```python
maya_exec(
    session_id="<ID>",
    code="import maya.cmds as c; j = c.ls(type='joint') or []; print(len(j), j[:5])",
)
maya_exec(session_id="<ID>", file_path="D:/pipeline/check.py", args=["--summary"], profile=True)
```

**`session_id` 为必填项**（并在结果中回显）。`code` 和 UTF-8 脚本（兼容有无 BOM）的 `file_path` 必须二选一。只有文件模式接受字符串数组 `args`，脚本通过 `sys.argv[1:]` 读取。代码在 Maya 主线程的持久 `__main__` 命名空间中执行，可直接使用 `maya.cmds`、OpenMaya 和 MEL。

`session_id` 不标识场景。修改前在同一段 Python 中检查场景和操作前提。在 GUI 模式下，MCP **自动用 `try / finally` 把整次执行打包为一个撤销块**——**请勿在代码中手写 `cmds.undoInfo(openChunk/closeChunk)`**。**这不保证失败时自动回滚。** 若极少数情况下撤销块打开或关闭报错，结果会在保留原输出/异常的同时附带 `undo_opened: false` 或 `undo_closed: false` 与 `undo_error`。

`ok: true` 仅表示 Python 脚本未抛出未捕获异常。若 Maya 产生了 `error` 级消息，结果会附带 `error_log_count` 与 `logs`，请一并检查。

### 输出与性能

把中间数据留在 Maya，用 `print()` 返回结论、计数和少量样本。Python 输出和 Maya DISPLAY 消息按写入顺序采集，保留重复行。相同警告和错误合并计数。

- 默认最多返回 4096 个输出字符，每个日志级别最多 5 条样本，每条最多 320 个字符。
- 超限时返回 `truncated`、`stdout_chars`、`log_counts`，以及完整 UTF-8 日志的 `full_output_path`。写入失败时查看 `output_error`。执行失败也适用这些规则。
- 只有 `profile=True` 才返回 `performance`：`queue_ms`、`execute_ms`、`serialize_ms` 和 `result_bytes`。后两项衡量添加统计字段前的 Bridge JSON。

## maya_capture_viewport

```python
maya_capture_viewport(session_id="<ID>", camera="persp", frame=12)
maya_capture_viewport(
    session_id="<ID>",
    views=["front_right", "back_right", "back_left", "front_left"],
    shading="smooth",
)
maya_capture_viewport(
    session_id="<ID>",
    views=["front_right", "top"],
    target=["Hero_GRP"],
    shading="wireframe_on_shaded",
)
maya_capture_viewport(session_id="<ID>", target=["|Hero_GRP|Hair_GRP"], isolate=True, views=["front"])
maya_capture_viewport(session_id="<ID>", frames=[1, 12, 24, 36], camera="shotCam")
maya_capture_viewport(session_id="<ID>", output_path="D:/captures/pose.png", return_image=False)
```

单图和拼图统一用 Viewport 2.0 的 `cmds.ogsRender()` 渲染当前内存场景（`capture_method="ogs_vp2"`）。**这不是屏幕截图**，不会复刻面板里的网格、HUD、选择高亮或 Isolate Select。GUI 和 Headless 都无需先保存场景，都需要可用的 VP2 图形设备和上下文。渲染失败时直接报错，不改读面板、不启动 GUI，也不换会话重试。

- `camera`：唯一的相机 transform 或 shape 名，可用完整 DAG 路径。不传 `camera` 或 `views` 时，GUI 读取活动面板机位，不切换视角或焦点；Headless 用临时 `three_quarter` 相机自动框选可见几何体。
- `views`：1–6 个预设视角名（`front`、`back`、`left`、`right`、`top`、`bottom`、`three_quarter`、`front_right`、`front_left`、`back_right`、`back_left`，自动适配 `up_axis`）或世界坐标 `[x, y, z]` 观察方向；与 `camera` 互斥。
- `frame`：单帧，默认当前时间。`frames`：按请求顺序拼接 2–12 帧，支持小数帧，不能同时传 `frame` 或多个 `views`。
- `target`：对指定节点或组构图，默认保留其他对象。`distance`：正数视距，按场景线性单位计算，默认自动适配。传入任意一项时，临时相机沿指定视角或原机位方向构图。多帧按首帧包围盒构图，不跟随物体移动。返回 `framed_count`，有有效包围盒时附带 `bbox`、`size`、`center`。
- `isolate=True`（默认 `False`）：必须传入非空 `target`，使用无歧义的 DAG 节点名或路径。只绘制目标分支中所有可见的非中间 DAG 对象（网格、NURBS 曲面/曲线、骨骼、Locator、IK Handle、变形器、插件形状等），行为与 Maya 原生隔离一致。指定某个实例时使用完整路径。返回 `isolate: true`；`framed_count` 是首帧去重后的可见目标数量。不接受组件、通配符或不含可绘制 DAG 节点的目标。
- `shading`：`"smooth"`（默认，带贴图着色）、`"wireframe"`、`"wireframe_on_shaded"`（带贴图+线框叠加）或 `"xray"`（半透明+骨骼透视）。
- `hide`：可选的 VP2 对象类别隐藏数组（默认显示全部场景对象，仅排除 GUI 装饰项 `Ornaments`）。可选值：`"ui"`（一键隐藏全部非几何辅助项）、`"meshes"`、`"nurbs_surfaces"`、`"curves"`、`"joints"`、`"ik_handles"`、`"locators"`、`"lights"`、`"cameras"`、`"deformers"`、`"dynamics"`、`"image_planes"`。可与 `isolate=True` 正交叠加，未指定 `target` 时也会联动跳过已隐藏类别进行自动构图。
- `width` / `height`：单图的原生渲染尺寸（默认 `1280 × 720`），拼图则限制**整张画布**的最大尺寸。返回实际尺寸；多格时附带 `grid`、`tiles` 和按顺序排列的 `frames` 或 `views`。拼图元数据与请求不符时客户端报 `invalid_response`，不返回内联图片；此时 Bridge 可能已写入文件。

默认生成 **JPEG**（质量 85，临时目录唯一 `.jpg`）。`output_path` 以 `.png` 结尾时生成无损 **PNG**；仅接受 `.jpg`、`.jpeg` 和 `.png`。默认 `return_image=True`，同时返回元数据和内联图片；传 `False` 仍会写文件，但只返回元数据。支持 MCP Apps 的客户端可放大图片，或用 **Refresh** 重拍，重拍不会复用显式输出路径。

渲染期间暂停撤销记录但不清空历史，使用私有临时目录，逐格检查机位、时间和尺寸。只有状态恢复和图像校验都成功后，才原子替换目标文件。若恢复失败，错误会指出失败步骤，请先检查会话状态再重试。

**绘制隔离不等于 Ctrl+1。** 每次先切到目标帧，再解析当帧可见对象，只在这一次绘制期间启用临时 VP2 过滤器。不选中目标，也不改对象的可见性。场景灯光和绑定依赖仍然生效。若某帧没有可见目标或 VP2 未应用过滤器，整次请求报错，不回退到全场图。

**求值限制**：切帧会暂时移动共享时间轴。请先停止播放。若 GUI 模型面板开启了隔离显示（`Ctrl+1`），工具会先将其强制取消且不恢复，避免不可见对象求值器跳过面板外动画导致姿态过期。工具不主动清空 Cached Playback，但切帧、绑定、引用和插件回调仍可能影响求值或场景，不保证任意场景完全只读。

日志和截图可能含场景信息。请按需清理系统临时目录 `maya-agent/` 下的相关文件。

## 超时、取消与错误

`timeout` 单位为秒（发现阶段在共享总预算下并行探测）。stdio 按请求顺序处理，不是并发任务队列；客户端取消或断开**不会**中断已在 Maya 中运行的脚本，也不能保证排队中的写操作未开始。失败时查看 `error_code`、`error_type`、`error`，以及可用的 HTTP 状态、`traceback` 和先前输出。

| `execution_state` | 含义 |
| --- | --- |
| `not_started` | 请求被拒绝、排队的回调被取消，或提交的脚本编译失败。脚本语句未执行。 |
| `running` | 等待超时时已经开始执行，代码可能仍在运行。 |
| `failed` | 运行时报错，可能已有部分修改。运行 `exec('if True')` 引发的 `SyntaxError` 也属于此类。 |
| `completed` | 操作已结束，但结果处理失败。 |
| `unknown` | 断连等原因导致执行结果不确定。 |

**不要盲目重放写操作。** 先核实当前场景和已有修改。脚本抛出 `KeyboardInterrupt` 或 `SystemExit` 不会终止 Headless 请求循环；后者另有 `exit_code`。空闲时的进程中断行为不变。
