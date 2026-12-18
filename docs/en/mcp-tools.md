# MCP tool reference

[Home](../../README.md) | [Connect Maya](./usage.md) | [CLI and Python](./cli.md) | [Development and testing](./development.md) | [简体中文](../zh-CN/mcp-tools.md)

The examples use Python-style notation for MCP tool arguments. They are **not** functions to run in Maya's Script Editor or a sequence to run in order. Replace `<ID>` with the target Bridge's `session_id`.

| Task | Tool | Default timeout |
| --- | --- | --- |
| List live sessions, choose a version, start or shut down | [maya_session](#maya_session) | 120 seconds to start, 30 otherwise |
| Inspect scene or run Python | [maya_exec](#maya_exec) | 30 seconds |
| Render a GUI or headless camera preview or contact sheet | [maya_capture_viewport](#maya_capture_viewport) | 30 seconds |

## maya_session

### List live sessions

```python
maya_session(action="list")
maya_session(action="list", session_id="<ID>")
```

Lists live Bridges without blocking Maya's main thread. Each summary contains `session_id`, `mode`, `version` (Maya), `bridge_version` (Maya MCP), `busy` and `pid`. A compatible Bridge may include a cached `scene` snapshot (`file`, `modified`, `up_axis`, `linear_unit`, `fps`) refreshed on Bridge start, after execution or capture, and on Maya scene/unit/axis events. An empty result is `{"sessions":[]}`. If any registered Bridge did not respond within the discovery budget, the result also includes `incomplete: true`, `unreachable_count`, and `unreachable`. Pass `session_id` to inspect one Bridge directly.

**Both ends must run the same Maya MCP release, including the patch number.** If either version is missing or different, `list` shows diagnostics only for that Bridge, without `scene`. Execution, capture (even a single image), reuse and shutdown fail with `version_mismatch`, `execution_state="not_started"`, `session_id`, `client_version` and `bridge_version` (`null` if missing). The client will not skip an incompatible window to select another one, restart, retry or downgrade. [Update both ends and reconnect](./usage.md#upgrade-both-ends).

**`maya_exec` and `shutdown` always require `session_id`.** For `maya_capture_viewport`, specify the ID to select a GUI or headless Bridge. Omitting it only selects a unique live GUI with no unreachable GUI candidates. Multiple or unreachable GUI candidates produce `ambiguous_session`; a headless session is never selected implicitly.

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

All previews render the current in-memory scene through Viewport 2.0 `cmds.ogsRender()` (`capture_method="ogs_vp2"`). **This is not a screen grab.** It does not reproduce the panel's grid, HUD, selection highlight or Isolate Select. Neither mode requires saving the scene. Both require a working VP2 graphics device and context; render errors do not trigger a panel capture, a GUI launch or a retry on another Bridge.

- `camera`: unambiguous camera transform or shape, including a full DAG path. Without `camera` or `views`, GUI reads the active panel's camera without switching views or focus. Headless uses a temporary `three_quarter` camera fitted to visible geometry.
- `views`: 1–6 presets (`front`, `back`, `left`, `right`, `top`, `bottom`, `three_quarter`, `front_right`, `front_left`, `back_right`, `back_left`, adapted to `up_axis`) or world `[x, y, z]` eye directions. Mutually exclusive with `camera`.
- `frame`: one frame (default: current time). `frames`: 2–12 frame numbers in request order, including subframes. Do not combine `frames` with `frame` or multiple views.
- `target`: frame these nodes/groups, keeping the rest of the scene by default. `distance`: positive distance in scene units (default: auto-fit). Either option uses a temporary camera, taking the direction from the specified view or camera. Framing uses first-frame bounds; it does not follow moving objects. The result includes `framed_count` and, when available, `bbox`, `size`, `center`.
- `isolate=True` (default `False`): require a non-empty `target` of literal, unambiguous DAG names or paths. Draw only visible, non-intermediate DAG objects under those targets (meshes, NURBS surfaces, curves, joints, locators, IK handles, deformers, plugin shapes, etc.). Use full paths to pick individual instances. The result includes `isolate: true`; `framed_count` counts unique visible drawable targets on the first frame. Components, wildcards and targets with no drawable DAG nodes are rejected.
- `shading`: `"smooth"` (default, textured), `"wireframe"`, `"wireframe_on_shaded"` (textured with wireframe overlay) or `"xray"` (textured translucent with X-ray joints).
- `hide`: optional list of VP2 object categories to hide for this capture (default shows all scene objects, excluding only GUI ornaments). Supported values: `"ui"` (hides all non-geometry helpers at once), `"meshes"`, `"nurbs_surfaces"`, `"curves"`, `"joints"`, `"ik_handles"`, `"locators"`, `"lights"`, `"cameras"`, `"deformers"`, `"dynamics"`, `"image_planes"`. Combines orthogonally with `isolate=True` and updates auto-framing when `target` is omitted.
- `width` / `height`: native size for one image (default `1280 × 720`), maximum **total** canvas size for a contact sheet. The response includes actual dimensions and, for multiple tiles, `grid`, `tiles` and the ordered `frames` or `views`. The client rejects inconsistent sheet metadata as `invalid_response` without returning inline pixels. The Bridge may already have written the file.

The default is **JPEG** (quality 85, unique temporary `.jpg`). Set `output_path` to a `.png` for lossless **PNG**; only `.jpg`, `.jpeg` and `.png` are accepted. `return_image=True` includes an inline image alongside metadata; `False` returns metadata only and still writes the file. MCP Apps clients can zoom and **Refresh** the preview without reusing the explicit output path.

Capture suspends undo recording without flushing it, renders to private paths, and checks each tile's camera, time and dimensions. The destination is replaced atomically only after restoration and image validation succeed. A restoration error names the failed step; inspect the session before retrying.

**Draw isolation is not Ctrl+1.** Each frame updates before the tool resolves visibility and applies a temporary VP2 object filter for that draw only. It does not select objects or edit their visibility. Scene lighting and rig dependencies still apply. If a frame has no visible targets or VP2 cannot apply the filter, the request fails instead of returning an unfiltered image.

**Evaluation limits:** changing frames temporarily moves Maya's shared timeline. Stop playback before capturing. If any GUI model panel has Isolate Select (`Ctrl+1`) active, the tool turns it off (without restoring it) so Maya's invisibility evaluator does not leave off-panel poses stale. The tool does not flush Cached Playback. Time changes, rigs, references and plug-in callbacks can still affect evaluation or the scene; this is not a read-only sandbox.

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
