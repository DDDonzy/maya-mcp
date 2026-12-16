import io
import json
import os
import subprocess
import sys
from urllib.error import HTTPError

import mcp_server
from maya_agent import client, config, viewport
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

    def test_real_stdio_four_tool_surface_and_framing(self):
        frames = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "ping"},
        ]
        for name, args in (("maya_context", {}), ("maya_manage", {"action": "shutdown"}),
                           ("maya_exec", {"code": "pass", "file_path": "x.py"}),
                           ("maya_capture_viewport", {"return_image": "false"}), ("maya_status", {})):
            frames.append({"id": len(frames), "method": "tools/call", "params": {"name": name, "arguments": args}})
        raw = b"".join(json.dumps(dict(f, jsonrpc="2.0")).encode() + b"\n" for f in frames)
        env = dict(os.environ, TEMP=str(self.tmp), TMP=str(self.tmp), TMPDIR=str(self.tmp))
        proc = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "mcp_server.py")], input=raw,
                              cwd=str(ROOT), env=env, capture_output=True, timeout=10, check=True)
        self.assertEqual(proc.stderr, b"")
        lines = proc.stdout.splitlines()
        answers = [json.loads(line) for line in lines]
        self.assertEqual([reply["id"] for reply in answers], list(range(1, 9)))
        self.assertEqual(answers[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertLess(len(answers[0]["result"]["instructions"].encode()), 900)
        self.assertLess(len(lines[1]), 4000)
        self.assertEqual([tool["name"] for tool in answers[1]["result"]["tools"]],
                         ["maya_context", "maya_manage", "maya_exec", "maya_capture_viewport"])
        for tool in answers[1]["result"]["tools"]:
            self.assertNotIn("port", tool["inputSchema"]["properties"])
            self.assertNotRegex(tool["description"], r"\bport\b")
        schema = answers[1]["result"]["tools"][2]["inputSchema"]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(set(schema), {"type", "properties", "additionalProperties"})
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(answers[2]["result"], {})
        self.assertEqual(answers[3]["result"]["content"][0]["text"], '{"sessions":[]}')
        self.assertTrue(all(reply["result"]["isError"] for reply in answers[4:7]))
        self.assertEqual(answers[-1]["error"]["code"], -32602)

    def test_all_four_tools_via_in_memory_stdio(self):
        sid = self.attach().session_id
        self.cmds.file.return_value = False
        image = self.tmp / "capture.png"
        image.touch()
        self.replace(viewport, "capture_active_viewport", return_value={"path": str(image)})
        frames = []
        for name, args in (("maya_context", {}), ("maya_exec", {"session_id": sid, "code": "print('OK')"}),
                           ("maya_capture_viewport", {"session_id": sid}),
                           ("maya_manage", {"session_id": sid, "action": "shutdown"})):
            frame = {"jsonrpc": "2.0", "method": "tools/call", "id": len(frames),
                     "params": {"name": name, "arguments": args}}
            frames.append(json.dumps(frame).encode() + b"\n")
        self.replace(mcp_server, "_RAW_IN", io.BytesIO(b"".join(frames)))
        output = self.replace(mcp_server, "_RAW_OUT", io.BytesIO())
        self.assertEqual(mcp_server.main(), 0)
        results = [json.loads(json.loads(line)["result"]["content"][0]["text"])
                   for line in output.getvalue().splitlines()]
        self.assertEqual(results[0]["sessions"][0]["session_id"], sid)
        self.assertEqual(results[1], {"ok": True, "stdout": "OK"})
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
        for name, params in (("maya_context", {}), ("maya_manage", {"action": "config"}),
                             ("maya_manage", {"action": "start", "mode": "gui"}),
                             ("maya_manage", {"action": "shutdown", "session_id": bridge.session_id}),
                             ("maya_exec", {"code": "pass"}), ("maya_capture_viewport", {})):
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
        first = self.tool("maya_manage", action="config")
        self.assertFalse(first["initialized"])
        self.assertEqual(first["installed_versions"], ["2024"])
        self.assertFalse(config.PROJECT_CONFIG_PATH.exists())
        self.assertNotIn("port", first)
        legacy = '{"port":45001,"other":"keep"}'
        config.PROJECT_CONFIG_PATH.write_text(legacy, encoding="utf-8")
        self.assertNotIn("port", self.cli("config")[1])
        self.assertEqual(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"), legacy)
        saved = self.tool("maya_manage", action="config", version="2024", sync_mcp_config=False)
        self.assertTrue(saved["initialized"])
        self.assertNotIn("port", saved)
        written = json.loads(config.PROJECT_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(written, {"maya_version": "2024", "other": "keep"})
        self.assertFalse(config.MCP_CONFIG_PATH.exists())
        self.tool("maya_manage", action="start", error=True)
        self.tool("maya_manage", action="config", mode="gui", error=True)
        self.request.assert_not_called()
