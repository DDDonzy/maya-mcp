# MCP tool reference

[Home](../../README.md) | [Connect Maya](./usage.md) | [CLI and Python](./cli.md) | [Development and testing](./development.md) | [简体中文](../zh-CN/mcp-tools.md)

The examples use Python-style notation for MCP tool arguments. They are **not** functions to run in Maya's Script Editor or a sequence to run in order. Replace `<ID>` with the target Bridge's `session_id`.

| Task | Tool | Default timeout |
| --- | --- | --- |
| Discover instances or inspect a scene | [maya_context](#maya_context) | 30 seconds |
| Choose a version, start or shut down | [maya_manage](#maya_manage) | 120 seconds to start, 30 to shut down |
| Run Python | [maya_exec](#maya_exec) | 30 seconds |
| Capture one GUI viewport image | [maya_capture_viewport](#maya_capture_viewport) | 30 seconds |

## maya_context

```python
maya_context()
maya_context(session_id="<ID>", include=["scene", "selection", "timeline", "units"])
```

With no arguments, this lists live sessions. Each summary contains `session_id`, `mode`, `version`, `busy`, and `pid`. An empty result is `{"sessions":[]}`. For a single target, `include` reads the requested scene, selection (count and first five items), timeline, or units on Maya's main thread.

If you know the ID, call the target tool directly. Without an ID, execution, scene details, and capture require exactly one eligible session. Only GUI sessions qualify for capture. Multiple candidates produce `ambiguous_session`; neither idle status nor launch time breaks the tie. **Shutdown always requires an ID.**

## maya_manage

### Choose a version

```python
maya_manage(action="config")
maya_manage(action="config", version="auto")
maya_manage(action="config", version="2024", sync_mcp_config=False)
```

The repository ships with an empty [config.json](../../config.json) (`{}`). Check the configuration before the first launch. If `initialized=false`, ask the user to choose an installed year or `"auto"` to follow the latest version. Already connected windows can be used immediately.

Saving a version also updates `mcp_config.json` in the repository **if that file exists**. Set `sync_mcp_config=False` to skip this. It does not edit the AI client's global configuration.

### Start and shut down

```python
maya_manage(action="start", mode="gui", version="2024")
maya_manage(action="start", mode="headless", version="2024", reuse=True)
maya_manage(action="shutdown", session_id="<ID>")
```

- Starting requires a `mode`. By default, it creates a new instance and returns a summary with its `session_id`. For one launch, pass `version` or a specific executable via `maya_path` (GUI) or `mayapy_path` (headless).
- Use `reuse=True` only when keeping an existing scene is appropriate. Reuse requires exactly one match for both mode and version. An instance can become ready after a timeout, so check for it before launching another.
- Busy instances reject shutdown. GUI shutdown reports `modified` and stops only the Bridge, leaving Maya open. Headless instances reject shutdown if they have unsaved changes. Otherwise, the initializing thread cleans up and exits. `status: "accepted"` means the request was accepted, not that the process has exited.

## maya_exec

```python
maya_exec(
    session_id="<ID>",
    code="import maya.cmds as c; j = c.ls(type='joint') or []; print(len(j), j[:5])",
)
maya_exec(session_id="<ID>", file_path="D:/pipeline/check.py", args=["--summary"], profile=True)
```

Pass exactly one of `code` or a `file_path` to a UTF-8 script. Only file mode accepts `args`, a list of strings available as `sys.argv[1:]`. Code runs on Maya's main thread in a persistent `__main__` namespace and can use `maya.cmds`, OpenMaya, and MEL.

A `session_id` does not identify a scene. Check the scene and any preconditions in the same Python block that makes the changes. In GUI mode, `undo_chunk=True` groups operations into one undo chunk by default. **It does not guarantee rollback on failure.**

### Output and performance

Keep intermediate data inside Maya. Use `print()` for conclusions, counts, and a few examples. Python output and Maya DISPLAY messages are captured in order, including repeated lines. Identical warnings and errors are counted together.

- By default, results contain up to 4,096 output characters and five samples per log level, each up to 320 characters.
- Truncated results include `truncated`, `stdout_chars`, `log_counts`, and `full_output_path` for the full UTF-8 log. Check `output_error` if writing fails. The same rules apply when execution fails.
- Only `profile=True` adds `performance`: `queue_ms`, `execute_ms`, `serialize_ms`, and `result_bytes`. The last two describe the Bridge JSON before the metrics are added.

## maya_capture_viewport

```python
maya_capture_viewport(session_id="<GUI ID>", camera="persp", frame=12, return_image=True)
```

GUI only. Each call produces one PNG. Defaults are the active viewport, current frame, and a requested size of 1280 by 720. You can set `output_path`, `width`, `height`, `camera`, and `frame`. By default, Maya MCP creates a unique file in the system temporary directory and returns `path`, `width`, `height`, and `frame`. Only `return_image=True` includes the image inline.

Capture uses only `playblast` or `M3dView` output from the current request's temporary directory and reads the actual PNG dimensions. It restores focus, the target viewport camera, and the time before replacing the destination. A failed capture never searches for or moves older files with matching names.

Logs and captures can contain scene information. Remove them from `maya-agent/` in the system temporary directory when you no longer need them.

## Timeouts and errors

`timeout` is in seconds. The stdio server processes requests in order, not as concurrent jobs. On failure, check `error_code`, `error_type`, `error`, and any available HTTP status, `traceback`, and earlier output.

| `execution_state` | Meaning |
| --- | --- |
| `not_started` | The request was rejected, the queued callback was canceled, or the submitted script failed to compile. No script statements ran. |
| `running` | Execution started before the wait timed out and may still be in progress. |
| `failed` | A runtime error occurred, possibly after partial changes. This includes a `SyntaxError` raised at runtime by `exec('if True')`. |
| `completed` | The operation finished, but result processing failed. |
| `unknown` | The outcome is uncertain, for example after a disconnection. |

**Do not blindly retry writes.** Inspect the scene and any changes first. A script raising `KeyboardInterrupt` or `SystemExit` does not terminate the headless request loop. `SystemExit` also reports `exit_code`. Interrupt handling while idle is unchanged.
