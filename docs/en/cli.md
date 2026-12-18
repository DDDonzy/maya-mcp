# CLI and Python

[Home](../../README.md) | [Connect Maya](./usage.md) | [MCP tools](./mcp-tools.md) | [Development and testing](./development.md) | [简体中文](../zh-CN/cli.md)

You can use [cli.py](../../cli.py) or Python to work with the same Bridges without an AI client. Run the PowerShell examples from the repository root. Replace the `mayapy.exe` path and version with your local installation. `python -m maya_agent` is equivalent to `python cli.py`.

## Inspect configuration and live sessions

```powershell
$MAYAPY = "C:\Program Files\Autodesk\Maya2024\bin\mayapy.exe"
& $MAYAPY .\cli.py config
& $MAYAPY .\cli.py status
```

`config` shows installed versions and defaults. `status` lists connected instances. To **save** a default version, run the following command. Replace `2024` with `auto` to follow the latest version, or add `--no-sync-mcp` to skip updating an existing `mcp_config.json` in the repository.

```powershell
& $MAYAPY .\cli.py config --version 2024
```

`status` distinguishes the Maya `version` from the product `bridge_version`. A missing or different product version gives a diagnostic entry only. Operations fail with `version_mismatch` until you [update both ends](./usage.md#upgrade-both-ends).

## Choose a target

**Existing window:** [Connect Maya](./usage.md) first. Replace the example ID with the ID from `status` or the text copied by the plug button.

```powershell
$id = "m_0123456789abcdef0123456789abcdef"
```

**New window:** If you need a separate scene, use this command instead to start a new instance and retrieve its ID. Omit `--gui` for a headless instance. Pass either `--version` or a custom executable path (`--maya` / `--mayapy`), not both. Use `--reuse` only if you are willing to keep an existing scene.

```powershell
$gui = & $MAYAPY .\cli.py run_maya --gui --version 2024 | ConvertFrom-Json
$id = $gui.session_id
```

## Inspect, execute, and capture

```powershell
& $MAYAPY .\cli.py status --session-id $id
& $MAYAPY .\cli.py exec_code --session-id $id "import maya.cmds as cmds; print(cmds.about(version=True))"
& $MAYAPY .\cli.py capture_viewport --session-id $id --width 1280 --height 720
& $MAYAPY .\cli.py capture_viewport --session-id $id --view front_right --view back_right --view back_left --view front_left --shading smooth
& $MAYAPY .\cli.py capture_viewport --session-id $id --view front --target "|Hero_GRP|Hair_GRP" --isolate
```

`capture_viewport` uses `ogsRender` in both GUI and headless Maya. Pass `--session-id` for headless. Without `--camera` or `--view`, GUI uses the active panel camera and headless auto-frames a `three_quarter` view. This renders the scene, not panel overlays. A working VP2 graphics context is required. Output is JPEG by default, or PNG when `--output` ends with `.png`.

Repeat `--view` (1–6 presets or `x,y,z` vectors) or use `--frames` (2–12 frame numbers) for a contact sheet. `--target` frames objects without hiding others. Add `--isolate` to draw only visible DAG objects under the specified targets. Repeat `--target` for multiple branches, and repeat `--hide` (e.g. `--hide ui` or `--hide lights --hide cameras`) to hide VP2 object categories. In GUI mode, active `Ctrl+1` panel isolation is cleared before rendering. See [preview options and evaluation limits](./mcp-tools.md#maya_capture_viewport) for `--distance`, `--shading`, and frame changes.

To run a local UTF-8 script, substitute your file path below. Repeat `--arg` for each argument. `--profile` adds timing and result size metrics.

```powershell
& $MAYAPY .\cli.py exec_code --session-id $id --file D:/pipeline/check.py --arg=--summary --profile
```

Run the shutdown command only when you no longer need the connection. GUI shutdown stops the Bridge only. Headless instances refuse to exit with unsaved changes. See [session lifecycle](./mcp-tools.md#maya_session).

```powershell
& $MAYAPY .\cli.py shutdown --session-id $id
```

## Python API

Run this **outside Maya** from the repository root. `run_maya()` returns a summary of the new instance. This example opens a new window. If you already have a session, skip the launch and pass its ID directly to `exec_code()`.

```python
from maya_agent import exec_code, run_maya

info = run_maya(gui=True, version="2024")
result = exec_code(
    session_id=info["session_id"],
    code="import maya.cmds as cmds; print(cmds.about(version=True))",
)
print(result)
```
