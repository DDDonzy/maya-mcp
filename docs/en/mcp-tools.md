# MCP tool reference

[Home](../../README.md) | [Connect Maya](./usage.md) | [CLI and Python](./cli.md) | [Development and testing](./development.md) | [简体中文](../zh-CN/mcp-tools.md)

The examples use Python-style notation for MCP tool arguments. They are **not** functions to run in Maya's Script Editor or a sequence to run in order. Replace `<ID>` with the target Bridge's `session_id`.

| Task | Tool | Default timeout |
| --- | --- | --- |
| List live sessions, choose a version, start or shut down | [maya_session](#maya_session) | 120 seconds to start, 30 otherwise |
| Inspect scene or run Python | [maya_exec](#maya_exec) | 30 seconds |
| Capture one GUI viewport image | [maya_capture_viewport](#maya_capture_viewport) | 30 seconds |

## maya_session

### List live sessions

```python
maya_session(action="list")
maya_session(action="list", session_id="<ID>")
```

Lists live Bridges without touching Maya's scene. Each summary contains `session_id`, `mode`, `version`, `busy`, and `pid`. An empty result is `{"sessions":[]}`. If any registered Bridge did not respond within the discovery budget, the result also includes `incomplete: true`, `unreachable_count`, and `unreachable`. Pass `session_id` to inspect one Bridge directly.

**`maya_exec` and `shutdown` always require `session_id`.** Without an ID, `maya_capture_viewport` requires exactly one eligible live GUI session and zero unreachable GUI candidates; multiple candidates or incomplete discovery produce `ambiguous_session`.

### Choose a version

```python
maya_session(action="config")
maya_session(action="config", version="auto")
maya_session(action="config", version="2024", sync_mcp_config=False)
```

Local defaults are stored in git-ignored `config.local.json` (template: [config.example.json](../../config.example.json)). Existing `config.json` files from 1.x are read as a fallback and migrated to `config.local.json` on the next save. Check the configuration before the first launch. If `initialized=false`, ask the user to choose an installed year or `"auto"` to follow the latest version. If a previously configured version was uninstalled, the summary still returns `installed_versions` alongside `resolution_error`. Corrupt config files return `config_error` and are never overwritten.

Saving a version reports `config_saved: true` and also updates `mcp_config.json` in the repository **if that file exists** (reporting `mcp_config_synced` and any `sync_error` separately). Set `sync_mcp_config=False` to skip this. It does not edit the AI client's global configuration.

### Start and shut down

```python
maya_session(action="start", mode="gui", version="2024")
maya_session(action="start", mode="headless", version="2024", reuse=True)
maya_session(action="shutdown", session_id="<ID>")
```

- Starting requires a `mode`. By default, it creates a new instance and returns a summary with its `session_id`. For one launch, pass **either** `version` **or** a specific executable via `maya_path` (GUI) / `mayapy_path` (headless); combining both is rejected before spawning.
- Use `reuse=True` only when keeping an existing scene is appropriate. Reuse requires exactly one live match for both mode and version (and fails with `ambiguous_session` if a matching Bridge is unreachable). An instance can become ready after a timeout, so check for it before launching another.
- Busy instances reject shutdown. GUI shutdown reports `modified` and stops only the Bridge, leaving Maya open. Headless instances reject shutdown if they have unsaved changes. Otherwise, the initializing thread cleans up and exits. `status: "accepted"` means the request was accepted, not that the process has exited.

## maya_exec

```python
maya_exec(
    session_id="<ID>",
    code="import maya.cmds as c; j = c.ls(type='joint') or []; print(len(j), j[:5])",
)
maya_exec(session_id="<ID>", file_path="D:/pipeline/check.py", args=["--summary"], profile=True)
```

`session_id` is **required** (and echoed in the result). Pass exactly one of `code` or a `file_path` to a UTF-8 script (with or without BOM). Only file mode accepts `args`, a list of strings available as `sys.argv[1:]`. Code runs on Maya's main thread in a persistent `__main__` namespace and can use `maya.cmds`, OpenMaya, and MEL.

A `session_id` does not identify a scene. Check the scene and any preconditions in the same Python block that makes the changes. In GUI mode, MCP **automatically wraps every execution in one Maya undo chunk** (`try / finally`)—**do not call `cmds.undoInfo(openChunk=...)` or `closeChunk=True` in your code**. **It does not guarantee automatic rollback on failure.** If opening or closing the undo chunk ever fails, the result reports `undo_opened: false` or `undo_closed: false` and `undo_error` without hiding script output or exceptions.

`ok: true` only means Python ran without raising. Check `logs`, `error_log_count` (included whenever Maya emitted error-level messages), and any `undo_error` for Maya-level diagnostics.

### Output and performance

Keep intermediate data inside Maya. Use `print()` for conclusions, counts, and a few examples. Python output and Maya DISPLAY messages are captured in order, including repeated lines. Identical warnings and errors are counted together.

- By default, results contain up to 4,096 output characters and five samples per log level, each up to 320 characters.
- Truncated results include `truncated`, `stdout_chars`, `log_counts`, and `full_output_path` for the full UTF-8 log. Check `output_error` if writing fails. The same rules apply when execution fails.
- Only `profile=True` adds `performance`: `queue_ms`, `execute_ms`, `serialize_ms`, and `result_bytes`. The last two describe the Bridge JSON before the metrics are added.

## maya_capture_viewport

```python
maya_capture_viewport(session_id="<GUI ID>", camera="persp", frame=12, return_image=True)
maya_capture_viewport(session_id="<GUI ID>", output_path="D:/captures/pose.png")
```

GUI only. Each call captures the target model panel via OpenMaya (`M3dView.getM3dViewFromModelPanel` + `readColorBuffer` + `MImage`, never `cmds.playblast`), producing one compressed **JPEG** (default, quality 85) or lossless **PNG** (when `output_path` ends with `.png`). Other extensions are rejected before touching Maya. Defaults are the active viewport, current frame, max bounds of 1280 by 720 (downscaled preserving aspect ratio when larger; smaller viewports are not upscaled), and a unique `.jpg` file in the system temporary directory. Results return `path`, `format`, `width`, `height`, `frame`, `camera`, `capture_method`, and `session_id`. Only `return_image=True` includes the image inline (`image/jpeg` or `image/png`).

Capture verifies the target panel, frame, and camera before reading the color buffer, validates the actual image bytes and dimensions in a private temporary directory, and restores focus, camera, and timeline frame before replacing the destination. A failed capture never overwrites or reuses older files.

Logs and captures can contain scene information. Remove them from `maya-agent/` in the system temporary directory when you no longer need them.

## Timeouts, cancellation, and errors

`timeout` is in seconds (discovery probes run in parallel under a shared budget). The stdio server processes requests in order, not as concurrent jobs; client-side cancellation or disconnect does **not** interrupt a running Maya script or guarantee that queued work never started. On failure, check `error_code`, `error_type`, `error`, and any available HTTP status, `traceback`, and earlier output.

| `execution_state` | Meaning |
| --- | --- |
| `not_started` | The request was rejected, the queued callback was canceled, or the submitted script failed to compile. No script statements ran. |
| `running` | Execution started before the wait timed out and may still be in progress. |
| `failed` | A runtime error occurred, possibly after partial changes. This includes a `SyntaxError` raised at runtime by `exec('if True')`. |
| `completed` | The operation finished, but result processing failed. |
| `unknown` | The outcome is uncertain, for example after a disconnection. |

**Do not blindly retry writes.** Inspect the scene and any changes first. A script raising `KeyboardInterrupt` or `SystemExit` does not terminate the headless request loop. `SystemExit` also reports `exit_code`. Interrupt handling while idle is unchanged.
