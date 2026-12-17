"""Test-only Maya modules, isolated storage and in-memory HTTP routing."""

import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import mcp_server
from maya_agent import __main__ as cli
from maya_agent import client, config, launcher, registry, server

ROOT = Path(__file__).resolve().parents[1]


class OfflineCase(unittest.TestCase):
    def replace(self, obj, key, *args, **kwargs):
        p = patch.object(obj, key, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix=".maya-test-", dir=str(ROOT))
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.replace(config, "get_log_dir", return_value=self.tmp)
        self.replace(config, "PROJECT_CONFIG_PATH", self.tmp / "config.local.json")
        self.replace(config, "LEGACY_CONFIG_PATH", self.tmp / "config.json")
        self.replace(config, "MCP_CONFIG_PATH", self.tmp / "mcp.json")
        self.installs = self.replace(config, "discover_maya_installations", return_value=[])

        self.endpoints = {}
        self.request = self.replace(client, "request", side_effect=self.route)
        self.bind = self.replace(server, "BridgeHTTPServer", side_effect=AssertionError("unexpected bind"))
        self.replace(server, "_active_server", None)
        self.replace(launcher, "subprocess", Mock(CREATE_NEW_PROCESS_GROUP=512))
        self.replace(launcher, "_spawn_windows_interactive", side_effect=AssertionError("unexpected GUI"))

        modules = {"__main__": types.ModuleType("__main__"), "maya": types.ModuleType("maya")}
        for name in ("cmds", "utils", "api", "api.OpenMaya", "OpenMaya", "OpenMayaUI", "standalone"):
            full = "maya." + name
            parent, attr = full.rsplit(".", 1)
            modules[full] = Mock()
            setattr(modules[parent], attr, modules[full])
        p = patch.dict(sys.modules, modules)
        p.start()
        self.addCleanup(p.stop)
        self.main = modules["__main__"]
        self.maya = modules["maya"]
        self.cmds = self.maya.cmds
        self.cmds.about.side_effect = lambda **kw: "2024" if kw.get("version") else False
        self.maya.utils.executeDeferred.side_effect = lambda fn: fn()
        self.om = self.maya.api.OpenMaya
        self.om.MCommandMessage.addCommandOutputCallback.return_value = 7
        self.main.message = lambda *args: self.om.MCommandMessage.addCommandOutputCallback.call_args[0][0](*args)

    def attach(self, *, mode="gui", version="2024", launch_id=None, port=None):
        bridge = server.MayaAgentServer()
        bridge.port = port if port is not None else max(self.endpoints, default=50000) + 1
        bridge._maya_version = version
        bridge._mode = mode
        bridge._headless = mode == "headless"
        self.endpoints[bridge.port] = bridge
        self.addCleanup(registry.register(bridge._identity(), launch_id))
        return bridge

    def route(self, method, path, port, payload=None, timeout=None):
        if port not in self.endpoints:
            raise ConnectionRefusedError("offline")
        bridge = self.endpoints[port]
        if method == "GET" and path == "/health":
            return bridge.handle_health()
        self.assertEqual(method, "POST")
        return getattr(bridge, server.Handler.routes[path])(payload)

    def tool(self, name, error=False, **args):
        result = mcp_server._call_tool(name, args)
        self.assertEqual(result.get("isError", False), error, result)
        return json.loads(result["content"][0]["text"])

    def cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main(list(args))
        return status, json.loads(output.getvalue())
