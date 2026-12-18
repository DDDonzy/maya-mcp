import io
import json
import os
import subprocess
import sys
from urllib.error import HTTPError

import mcp_server
from maya_agent import __version__, client, config, viewport
from maya_agent.client import request as raw_request
from tests.support import OfflineCase, ROOT


class Stdio(OfflineCase):
    def test_each_process_only_loads_its_own_side_of_the_bridge(self):
        # Fresh interpreters: imports performed by the test harness would hide regressions.
        for entry, unwanted in (
            ("import mcp_server; from maya_agent import exec_code, run_maya",
             ("http.server", "maya_agent.server")),
            ("from maya_agent import agent_server",
             ("maya_agent.client", "maya_agent.launcher")),
        ):
            with self.subTest(entry=entry):
                script = ("import sys; sys.path.insert(0, sys.argv[1]); " + entry
                          + "; print([m for m in sys.argv[2:] if m in sys.modules])")
                proc = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(ROOT), *unwanted],
                                      capture_output=True, timeout=10, check=True)
                self.assertEqual(proc.stdout.strip(), b"[]")

    def test_real_stdio_three_tool_surface_and_framing(self):
        frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "ping"},
        ]
        for name, args in (("maya_session", {"action": "list"}),
                           ("maya_session", {"action": "shutdown"}),
                           ("maya_exec", {"session_id": "m_" + "0" * 32, "code": "pass", "file_path": "x.py"}),
                           ("maya_capture_viewport", {"return_image": "false"}),
                           ("maya_status", {}), ("maya_context", {}), ("maya_manage", {})):
            frames.append({"id": len(frames), "method": "tools/call", "params": {"name": name, "arguments": args}})
        raw = b"".join(json.dumps(dict(f, jsonrpc="2.0")).encode() + b"\n" for f in frames)
        env = dict(os.environ, TEMP=str(self.tmp), TMP=str(self.tmp), TMPDIR=str(self.tmp))
        proc = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "mcp_server.py")], input=raw,
                              cwd=str(ROOT), env=env, capture_output=True, timeout=10, check=True)
        self.assertEqual(proc.stderr, b"")
        lines = proc.stdout.splitlines()
        answers = [json.loads(line) for line in lines]
        self.assertEqual([reply["id"] for reply in answers], list(range(1, 11)))
        self.assertEqual(answers[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(answers[0]["result"]["serverInfo"]["version"], __version__)
        self.assertIn("resources", answers[0]["result"]["capabilities"])
        self.assertLess(len(answers[0]["result"]["instructions"].encode()), 900)
        self.assertIn("module", answers[0]["result"]["instructions"])
        self.assertLess(len(lines[1]), 4000)
        self.assertEqual([tool["name"] for tool in answers[1]["result"]["tools"]],
                         ["maya_session", "maya_exec", "maya_capture_viewport"])
        self.assertEqual(answers[1]["result"]["tools"][2]["_meta"]["ui"]["resourceUri"],
                         "ui://maya-agent/viewport")
        for tool in answers[1]["result"]["tools"]:
            self.assertNotIn("port", tool["inputSchema"]["properties"])
            self.assertNotRegex(tool["description"], r"\bport\b")
        schema = answers[1]["result"]["tools"][1]["inputSchema"]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(set(schema), {"type", "properties", "additionalProperties", "required"})
        self.assertEqual(schema["required"], ["session_id"])
        self.assertNotIn("undo_chunk", schema["properties"])
        self.assertFalse(schema["additionalProperties"])
        cap_props = answers[1]["result"]["tools"][2]["inputSchema"]["properties"]
        self.assertEqual(cap_props["width"]["minimum"], 1)
        self.assertEqual(cap_props["height"]["minimum"], 1)
        self.assertEqual(cap_props["session_id"]["minLength"], 1)
        self.assertTrue(cap_props["return_image"]["default"])
        self.assertEqual(cap_props["isolate"]["type"], "boolean")
        self.assertIs(cap_props["isolate"]["default"], False)
        self.assertIn("anyOf", cap_props["views"]["items"])
        self.assertEqual(cap_props["frames"]["minItems"], 2)
        self.assertEqual(cap_props["shading"]["enum"], ["smooth", "wireframe", "wireframe_on_shaded", "xray"])
        self.assertEqual(cap_props["hide"]["minItems"], 1)
        self.assertEqual(cap_props["hide"]["items"]["enum"], list(mcp_server.protocol.HIDE_CATEGORIES))
        self.assertNotIn("error_log_count", answers[1]["result"]["tools"][1]["description"])
        self.assertNotIn("undo_error", answers[1]["result"]["tools"][1]["description"])
        self.assertEqual(answers[2]["result"], {})
        self.assertEqual(answers[3]["result"]["content"][0]["text"], '{"sessions":[]}')
        self.assertTrue(all(reply["result"]["isError"] for reply in answers[4:7]))
        self.assertTrue(all(reply["error"]["code"] == -32602 for reply in answers[7:]))

    def test_protocol_negotiation_and_schema_bounds(self):
        for requested, expected in (("2025-11-25", "2025-06-18"), ("2025-06-18", "2025-06-18"),
                                    ("2025-03-26", "2025-06-18"), ("2024-11-05", "2024-11-05")):
            reply = mcp_server._handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": requested},
            })
            self.assertEqual(reply["result"]["protocolVersion"], expected)
        for name, bad in (("maya_capture_viewport", {"width": 0}),
                          ("maya_capture_viewport", {"height": -5}),
                          ("maya_capture_viewport", {"views": []}),
                          ("maya_capture_viewport", {"views": ["front"] * 7}),
                          ("maya_capture_viewport", {"views": ["bogus_view"]}),
                          ("maya_capture_viewport", {"views": [[0, 0, 0]]}),
                          ("maya_capture_viewport", {"views": ["front"], "camera": "persp"}),
                          ("maya_capture_viewport", {"frames": [1]}),
                          ("maya_capture_viewport", {"frames": list(range(13))}),
                          ("maya_capture_viewport", {"frames": [1, 2], "frame": 1}),
                          ("maya_capture_viewport", {"frames": [1, 2], "views": ["front", "back"]}),
                          ("maya_capture_viewport", {"target": []}),
                          ("maya_capture_viewport", {"isolate": True}),
                          ("maya_capture_viewport", {"isolate": 1, "target": ["Body"]}),
                          ("maya_capture_viewport", {"isolate": True, "target": ["hero:*"]}),
                          ("maya_capture_viewport", {"isolate": True, "target": ["Body.f[4]"]}),
                          ("maya_capture_viewport", {"distance": 0}),
                          ("maya_capture_viewport", {"shading": "rendered"}),
                          ("maya_capture_viewport", {"hide": []}),
                          ("maya_capture_viewport", {"hide": ["bogus"]}),
                          ("maya_session", {"action": "list", "session_id": ""}),
                          ("maya_session", {"action": "list", "mode": "gui"}),
                          ("maya_exec", {"code": "pass"})):
            err = self.tool(name, error=True, **bad)
            self.assertEqual((err["error_code"], err["execution_state"]), ("bad_request", "not_started"))
        self.request.assert_not_called()

    def test_viewport_mcp_app_resource_is_self_contained_and_zero_extra_tools(self):
        listed = mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
        resources = listed["result"]["resources"]
        self.assertEqual(len(resources), 1)
        self.assertEqual(resources[0]["uri"], "ui://maya-agent/viewport")
        self.assertEqual(resources[0]["mimeType"], "text/html;profile=mcp-app")
        self.assertFalse(resources[0]["_meta"]["ui"]["prefersBorder"])

        read = mcp_server._handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "resources/read",
            "params": {"uri": "ui://maya-agent/viewport"},
        })
        content = read["result"]["contents"][0]
        html = content["text"]
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/initialize", html)
        self.assertIn('name: "maya-agent-viewport", version: "%s"' % __version__, html)
        self.assertIn("maya_capture_viewport", html)
        self.assertIn("com.google.antigravity/toggle-aux-pane", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)

        missing = mcp_server._handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "resources/read",
            "params": {"uri": "ui://maya-agent/unknown"},
        })
        self.assertEqual(missing["error"]["code"], -32002)

    def test_all_three_tools_via_in_memory_stdio(self):
        sid = self.attach().session_id
        self.cmds.file.return_value = False
        image = self.tmp / "capture.jpg"
        image.touch()
        self.replace(viewport, "capture_active_viewport", return_value={"path": str(image)})
        frames = []
        for name, args in (("maya_session", {"action": "list"}),
                           ("maya_exec", {"session_id": sid, "code": "print('OK')"}),
                           ("maya_capture_viewport", {"session_id": sid}),
                           ("maya_session", {"session_id": sid, "action": "shutdown"})):
            frame = {"jsonrpc": "2.0", "method": "tools/call", "id": len(frames),
                     "params": {"name": name, "arguments": args}}
            frames.append(json.dumps(frame).encode() + b"\n")
        self.replace(mcp_server, "_RAW_IN", io.BytesIO(b"".join(frames)))
        output = self.replace(mcp_server, "_RAW_OUT", io.BytesIO())
        self.assertEqual(mcp_server.main(), 0)
        results = [json.loads(json.loads(line)["result"]["content"][0]["text"])
                   for line in output.getvalue().splitlines()]
        self.assertEqual(results[0]["sessions"][0]["session_id"], sid)
        self.assertEqual(results[0]["sessions"][0]["bridge_version"], __version__)
        self.assertEqual(results[1], {"ok": True, "stdout": "OK", "session_id": sid})
        self.assertEqual(results[2]["path"], str(image))
        self.assertEqual(results[3]["status"], "accepted")

    def test_urllib_success_and_http_error_are_read_without_network(self):
        good = io.BytesIO(b'{"ok":true}')
        good.code = 200
        failure = HTTPError("http://127.0.0.1", 503, "busy", {}, io.BytesIO(b'{"error_code":"busy"}'))
        opener = self.replace(client._OPENER, "open", side_effect=[good, failure])
        port = self.attach().port
        self.assertEqual(raw_request("GET", "/health", port), (200, {"ok": True}))
        self.assertEqual(raw_request("POST", "/exec", port, {"session_id": "xyz"}),
                         (503, {"error_code": "busy"}))
        self.assertEqual(opener.call_count, 2)

    def test_port_cannot_select_a_session_or_change_config(self):
        bridge = self.attach()
        for name, params in (("maya_session", {"action": "list"}), ("maya_session", {"action": "config"}),
                             ("maya_session", {"action": "start", "mode": "gui"}),
                             ("maya_session", {"action": "shutdown", "session_id": bridge.session_id}),
                             ("maya_exec", {"session_id": bridge.session_id, "code": "pass"}),
                             ("maya_capture_viewport", {})):
            with self.subTest(name=name, params=params):
                failure = self.tool(name, error=True, port=bridge.port, **params)
                self.assertEqual(failure["error_code"], "bad_request")
        self.request.assert_not_called()
        self.assertFalse(config.PROJECT_CONFIG_PATH.exists())

    def test_connection_failure_identifies_the_session_not_the_endpoint(self):
        bridge = self.attach()
        self.request.side_effect = [bridge.handle_health(), ConnectionError("Bridge on port %s: lost" % bridge.port)]
        failure = self.tool("maya_exec", error=True, session_id=bridge.session_id, code="pass")
        self.assertEqual(failure["session_id"], bridge.session_id)
        self.assertEqual(failure["execution_state"], "unknown")
        self.assertNotIn(str(bridge.port), failure["error"])

    def test_config_is_compact_and_writes_only_on_explicit_update(self):
        self.installs.return_value = [dict(version="2024", mayapy=str(self.tmp / "mayapy.exe"),
                                            maya=str(self.tmp / "maya.exe"))]
        first = self.tool("maya_session", action="config")
        self.assertFalse(first["initialized"])
        self.assertEqual(first["installed_versions"], ["2024"])
        self.assertFalse(config.PROJECT_CONFIG_PATH.exists())
        self.assertNotIn("port", first)
        legacy = '{"port":45001,"other":"keep"}'
        config.PROJECT_CONFIG_PATH.write_text(legacy, encoding="utf-8")
        self.assertNotIn("port", self.cli("config")[1])
        self.assertEqual(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"), legacy)
        saved = self.tool("maya_session", action="config", version="2024", sync_mcp_config=False)
        self.assertTrue(saved["initialized"])
        self.assertNotIn("port", saved)
        written = json.loads(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(written, {"maya_version": "2024", "other": "keep"})
        self.assertTrue(saved["config_saved"])
        self.assertFalse(config.MCP_CONFIG_PATH.exists())
        self.tool("maya_session", action="start", error=True)
        self.tool("maya_session", action="config", mode="gui", error=True)
        self.request.assert_not_called()

    def test_config_bom_legacy_corrupt_uninstalled_and_sync_failure(self):
        exe23 = self.tmp / "m23" / "mayapy.exe"
        exe24 = self.tmp / "m24" / "mayapy.exe"
        exe23.parent.mkdir()
        exe24.parent.mkdir()
        exe23.touch()
        exe24.touch()
        self.installs.return_value = [
            dict(version="2024", mayapy=str(exe24), maya=str(exe24.with_name("maya.exe"))),
            dict(version="2023", mayapy=str(exe23), maya=str(exe23.with_name("maya.exe"))),
        ]
        # 1. UTF-8 BOM in legacy config.json is read properly; save migrates to config.local.json keeping extras.
        config.LEGACY_CONFIG_PATH.write_bytes(
            '{"maya_version":"2023","studio":"keep"}'.encode("utf-8-sig")
        )
        read = self.tool("maya_session", action="config")
        self.assertTrue(read["initialized"])
        self.assertEqual((read["configured_version"], read["effective_version"]), ("2023", "2023"))
        saved = self.tool("maya_session", action="config", version="2024", sync_mcp_config=False)
        self.assertTrue(saved["config_saved"])
        self.assertEqual(json.loads(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8")),
                         {"maya_version": "2024", "studio": "keep"})

        # 2. Secondary mcp_config.json sync failure reports config_saved=True + sync_error, never not_started.
        config.MCP_CONFIG_PATH.write_text("{broken json", encoding="utf-8")
        synced = self.tool("maya_session", action="config", version="2023", sync_mcp_config=True)
        self.assertTrue(synced["config_saved"])
        self.assertFalse(synced["mcp_config_synced"])
        self.assertIn("sync_error", synced)
        self.assertEqual(json.loads(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"))["maya_version"], "2023")

        # 3. Uninstalled configured version still returns structured installed_versions + resolution_error.
        self.installs.return_value = [dict(version="2024", mayapy=str(exe24), maya=str(exe24.with_name("maya.exe")))]
        uninstalled = self.tool("maya_session", action="config")
        self.assertTrue(uninstalled["initialized"])
        self.assertEqual(uninstalled["configured_version"], "2023")
        self.assertEqual(uninstalled["installed_versions"], ["2024"])
        self.assertIn("resolution_error", uninstalled)

        # 4. Corrupt or non-object config raises config_error and refuses to overwrite.
        for bad in ("{not valid", '["list"]'):
            config.PROJECT_CONFIG_PATH.write_text(bad, encoding="utf-8")
            err = self.tool("maya_session", error=True, action="config")
            self.assertEqual((err["error_code"], err["execution_state"]), ("config_error", "not_started"))
            save_err = self.tool("maya_session", error=True, action="config", version="2024")
            self.assertEqual((save_err["error_code"], save_err["execution_state"]), ("config_error", "not_started"))
            self.assertEqual(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"), bad)
