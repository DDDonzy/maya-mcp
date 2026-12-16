"""One-time, per-user Maya plug-in registration. Never edit userSetup.py."""

from pathlib import Path

from maya import cmds, utils

_PLUGIN = Path(__file__).resolve().with_name("mayaMCP.py")
_CONFIGURED = "mayaMCPButtonConfigured"


def ensure_module(user_app_dir, version):
    """Make the plug-in discoverable by filename in this Maya version."""
    module = Path(user_app_dir) / str(version) / "modules" / "mayaMCP.mod"
    definition = "+ MayaMCP 1.0 " + _PLUGIN.parent.parent.as_posix()
    module.parent.mkdir(parents=True, exist_ok=True)
    try:
        with module.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(definition + "\n")
    except FileExistsError:
        if module.read_text(encoding="utf-8-sig").strip() != definition:
            raise RuntimeError("Conflicting Maya MCP module, check %s" % module)
    return module


def install(*, manual=False):
    if cmds.about(batch=True):
        return
    name = _PLUGIN.stem
    if cmds.pluginInfo(name, query=True, registered=True):
        if Path(cmds.pluginInfo(name, query=True, path=True)).resolve() != _PLUGIN:
            raise RuntimeError("Another plug-in already owns the name " + name)
    # pluginPrefs.mel only saves the filename, even after loadPlugin(absolute_path).
    ensure_module(cmds.internalVar(userAppDir=True), cmds.about(majorVersion=True))
    if not manual and cmds.optionVar(exists=_CONFIGURED):
        return
    if not cmds.pluginInfo(name, query=True, loaded=True):
        cmds.loadPlugin(_PLUGIN.as_posix(), quiet=True)
    cmds.pluginInfo(name, edit=True, autoload=True)
    cmds.pluginInfo(savePluginPrefs=True)
    # Respect a subsequent opt-out in the Plug-in Manager, even after a restart.
    cmds.optionVar(intValue=(_CONFIGURED, 1))


def uninstall():
    name = _PLUGIN.stem
    cmds.pluginInfo(name, edit=True, autoload=False)
    cmds.pluginInfo(savePluginPrefs=True)
    cmds.optionVar(intValue=(_CONFIGURED, 1))
    # Unload on the next idle cycle, outside any active UI callback.
    utils.executeDeferred(lambda: cmds.unloadPlugin(name))
