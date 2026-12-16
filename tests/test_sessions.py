import io
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock

from maya_agent import client, config, launcher, registry, server
from maya_agent.server import BridgeHTTPServer
from tests.support import OfflineCase


class Sessions(OfflineCase):
    def test_loopback_bind_keeps_assigned_address_without_hostname_lookup(self):
        self.replace(server.socket, "getfqdn", side_effect=AssertionError("unexpected hostname lookup"))
        sock = self.replace(server.socket, "socket").return_value
        endpoint = (config.DEFAULT_HOST, 49173)
        sock.getsockname.return_value = endpoint
        with BridgeHTTPServer((config.DEFAULT_HOST, 0), server.Handler) as listener:
            self.assertEqual(listener.server_address, endpoint)
            self.assertEqual((listener.server_name, listener.server_port), endpoint)

    def test_bind_failure_does_not_probe_or_take_over_another_bridge(self):
        other = self.attach()
        self.bind.side_effect = OSError("bind failed")
        with self.assertRaisesRegex(OSError, "bind failed"):
            server.agent_server()
        with self.assertRaises(ValueError):
            server.agent_server(force=True)
        self.bind.assert_called_once_with((config.DEFAULT_HOST, 0), server.Handler)
        self.request.assert_not_called()
        self.assertEqual([r["session_id"] for r in registry.entries()], [other.session_id])
        self.assertFalse(other._closing)

    def test_attach_and_restart_publish_only_the_os_assigned_endpoint(self):
        config.PROJECT_CONFIG_PATH.write_text('{"port":45001}', encoding="utf-8")
        self.assertEqual(client.context(), {"sessions": []})
        self.request.assert_not_called()
        self.bind.side_effect = [Mock(server_address=(config.DEFAULT_HOST, p)) for p in (47900, 48100)]
        with redirect_stdout(io.StringIO()) as banner:
            bridge = server.agent_server()
        self.assertIn(bridge.session_id, banner.getvalue())
        self.assertNotIn(":47900", banner.getvalue())
        self.bind.assert_called_once_with((config.DEFAULT_HOST, 0), server.Handler)
        self.endpoints[bridge.port] = bridge
        old = bridge.session_id
        self.assertEqual(next(registry.entries(old))["port"], 47900)
        self.assertEqual(client.context()["sessions"][0]["session_id"], old)
        with self.assertRaisesRegex(RuntimeError, "already running"):
            server.agent_server()
        bridge.stop()
        self.assertEqual(list(registry.entries()), [])
        self.bind.reset_mock()
        with redirect_stdout(io.StringIO()):
            bridge.start()
        self.bind.assert_called_once_with((config.DEFAULT_HOST, 0), server.Handler)
        self.assertNotEqual(bridge.session_id, old)
        self.assertEqual(next(registry.entries(bridge.session_id))["port"], 48100)
        bridge.stop()

    def test_stale_record_and_port_reuse_before_or_after_health(self):
        first = self.attach()
        second = self.attach(port=first.port)
        old = first.session_id
        self.assertEqual([s["session_id"] for s in client.sessions()], [second.session_id])
        with self.assertRaises(client.MayaExecError) as err:
            client.exec_code(session_id=old, code="touched = True")
        self.assertEqual(err.exception.error_code, "session_mismatch")
        # Health can race a restart; the new server must still reject the POST.
        self.request.side_effect = lambda *a, **k: first.handle_health() if a[0] == "GET" else self.route(*a, **k)
        failure = self.tool("maya_exec", error=True, session_id=old, code="touched = True")
        self.assertEqual((failure["http_status"], failure["execution_state"]), (409, "not_started"))
        self.assertFalse(hasattr(self.main, "touched"))
        for handler in server.Handler.routes.values():
            self.assertEqual(getattr(second, handler)({})[0], 400)
            self.assertEqual(getattr(second, handler)({"session_id": old})[0], 409)
        self.assertFalse(second._closing)
        self.maya.utils.executeDeferred.assert_not_called()

    def test_discovery_never_guesses_or_touches_scene(self):
        self.assertEqual(self.tool("maya_context"), {"sessions": []})
        gui = self.attach()
        other = self.attach(mode="headless")
        other._exec_lock.acquire()
        self.cmds.reset_mock()
        sessions = self.tool("maya_context")["sessions"]
        self.assertEqual({item["session_id"] for item in sessions}, {gui.session_id, other.session_id})
        self.assertTrue(all("port" not in item for item in sessions))
        detail = self.tool("maya_context", session_id=other.session_id)
        self.assertTrue(detail["busy"])
        self.assertNotIn("port", detail)
        self.assertEqual(self.cli("status", "--session-id", other.session_id), (0, detail))
        self.assertTrue(all("port" not in item for item in self.cli("status")[1]["sessions"]))
        failure = self.tool("maya_exec", error=True, code="print(1)")
        self.assertEqual((failure["error_code"], len(failure["candidates"])), ("ambiguous_session", 2))
        self.assertEqual(self.tool("maya_context", error=True, include=["scene"])["error_code"],
                         "ambiguous_session")
        self.assertEqual(self.tool("maya_capture_viewport", error=True,
                                   session_id=other.session_id)["error_code"], "wrong_mode")
        self.assertEqual(self.cmds.mock_calls, [])
        self.assertEqual(self.tool("maya_exec", session_id=gui.session_id, code="print(1)")["stdout"], "1")

    def test_cli_never_silently_routes_a_legacy_port_argument(self):
        bridge = self.attach()
        for args in (("config",), ("run_maya",), ("status",), ("exec_code", "pass"),
                     ("capture_viewport",), ("shutdown", "--session-id", bridge.session_id)):
            with self.subTest(command=args[0]), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.cli(*args, "--port", str(bridge.port))
                self.assertEqual(error.exception.code, 2)
        self.request.assert_not_called()
        self.assertFalse(config.PROJECT_CONFIG_PATH.exists())
        launcher.subprocess.Popen.assert_not_called()

    def test_scene_fields_run_in_main_thread_pump_only_when_requested(self):
        bridge = self.attach(mode="headless")
        ids = []
        self.cmds.ls.side_effect = lambda **kw: ids.append(threading.get_ident()) or list(range(12))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(client.context, bridge.session_id, include=["selection"], timeout=2)
            bridge._job_queue.get(timeout=2)()
            result = future.result(timeout=2)
        self.assertEqual(ids, [threading.get_ident()])
        self.assertEqual(result["selection"], {"count": 12, "sample": [0, 1, 2, 3, 4]})
        self.cmds.file.assert_not_called()
        self.cmds.currentTime.assert_not_called()
        self.cmds.currentUnit.assert_not_called()
        self.assertEqual(self.tool("maya_context", error=True, include=["all"])["error_code"], "bad_request")

    def test_gui_context_scene_units_timeline_without_selection_or_exec(self):
        bridge = self.attach()
        self.cmds.file.side_effect = lambda **kw: "asset.ma" if "sceneName" in kw else True
        self.cmds.currentTime.return_value = 2
        self.cmds.playbackOptions.side_effect = lambda **kw: 1 if "minTime" in kw else 24
        self.cmds.currentUnit.side_effect = ["cm", "deg", "film"]
        details = self.tool("maya_context", session_id=bridge.session_id, include=["scene", "units", "timeline"])
        self.assertNotIn("port", details)
        self.assertEqual(details["scene"], {"path": "asset.ma", "modified": True})
        self.assertEqual(details["timeline"], {"current": 2, "min": 1, "max": 24})
        self.assertEqual(details["units"], {"linear": "cm", "angle": "deg", "time": "film"})
        self.cmds.ls.assert_not_called()
        self.maya.utils.executeDeferred.assert_called_once()
        self.om.MCommandMessage.addCommandOutputCallback.assert_not_called()

    def test_dead_or_invalid_records_are_not_operable(self):
        bridge = self.attach()
        del self.endpoints[bridge.port]
        folder = self.tmp / "sessions"
        (folder / (registry.new_id() + ".json")).write_text("broken", encoding="utf-8")
        self.assertEqual(client.context()["sessions"], [])
        with self.assertRaises(client.ServerNotRunning):
            client.shutdown(bridge.session_id)
        self.assertTrue(all(c[0][0] == "GET" for c in self.request.call_args_list))

    def test_startup_is_independent_and_verifies_the_launch_nonce(self):
        gui = self.attach()
        old = self.attach(mode="headless", version="2023")
        exe = self.tmp / "mayapy.exe"
        exe.touch()
        self.installs.return_value = [dict(version="2024", mayapy=str(exe), maya=str(exe))]
        launched = []

        def spawn(cmd, **kwargs):
            nonce = re.search("[a-f0-9]{32}", cmd[-1]).group()
            launched.append(self.attach(mode="headless", version="2024.1", launch_id=nonce))
            return Mock()

        launcher.subprocess.Popen.side_effect = spawn
        result = self.tool("maya_manage", action="start", mode="headless", version="2024", reuse=True)
        self.assertEqual(result["session_id"], launched[0].session_id)
        self.assertEqual(result["mode"], "headless")
        self.assertNotIn("port", result)
        reused = self.tool("maya_manage", action="start", mode="headless", version="2024", reuse=True)
        self.assertEqual(reused, dict(result, reused=True))
        self.assertFalse(gui._closing or old._closing)
        status, reused = self.cli("run_maya", "--version", "2024", "--reuse")
        self.assertEqual((status, reused), (0, dict(result, reused=True)))
        launcher.subprocess.Popen.assert_called_once()
        # A new GUI launch cannot return the compatible one already registered.
        self.replace(launcher, "sys", SimpleNamespace(platform="win32"))
        def spawn_gui(cmd, cwd, env):
            self.attach(launch_id=re.search("[a-f0-9]{32}", cmd[-1]).group())
            return True
        launcher._spawn_windows_interactive.side_effect = spawn_gui
        new_gui = launcher.run_maya(gui=True, version="2024")
        self.assertNotEqual(new_gui["session_id"], gui.session_id)
        self.assertNotIn("port", new_gui)
        with self.assertRaises(client.MayaExecError):
            launcher.run_maya(gui=True, version="2024", reuse=True)
        self.assertTrue(all(c[0][0] == "GET" for c in self.request.call_args_list))

    def test_failed_launch_does_not_affect_existing_session(self):
        busy = self.attach(mode="headless")
        busy._exec_lock.acquire()
        with self.assertRaises(FileNotFoundError):
            launcher.run_maya(gui=True, version="2099")
        exe = self.tmp / "empty.exe"
        exe.touch()
        self.request.assert_not_called()
        launcher.subprocess.Popen.assert_not_called()
        launcher._spawn_windows_interactive.assert_not_called()
        # A healthy unrelated Bridge cannot make startup look successful.
        launcher.subprocess.Popen.return_value.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "exited"):
            launcher.run_maya(mayapy_path=exe)
        self.assertFalse(busy._closing)
        self.assertTrue(busy._exec_lock.locked())

    def test_started_mode_and_version_must_match(self):
        exe = self.tmp / "empty.exe"
        exe.touch()
        for mode, version in (("gui", "2024"), ("headless", "2023")):
            def spawn(cmd, **kwargs):
                self.attach(mode=mode, version=version, launch_id=re.search("[a-f0-9]{32}", cmd[-1]).group())
                return Mock()
            launcher.subprocess.Popen.side_effect = spawn
            with self.assertRaisesRegex(RuntimeError, "unexpected Maya identity"):
                launcher.run_maya(mayapy_path=exe, version="2024")


class Shutdown(OfflineCase):
    def test_reject_busy_dirty_and_require_id(self):
        bridge = self.attach(mode="headless")
        self.assertEqual(self.tool("maya_manage", error=True, action="shutdown")["error_code"], "bad_request")
        bridge._exec_lock.acquire()
        status, failure = self.cli("shutdown", "--session-id", bridge.session_id)
        self.assertNotEqual(status, 0)
        self.assertEqual((failure["http_status"], failure["error_code"]), (503, "busy"))
        with self.assertRaises(server.Busy):
            bridge.stop()
        bridge._exec_lock.release()
        self.cmds.file.return_value = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(client.shutdown, bridge.session_id, timeout=2)
            bridge._job_queue.get(timeout=2)()
            self.assertEqual(future.exception(timeout=2).error_code, "unsaved_changes")
        self.assertFalse(bridge._closing)
        self.maya.standalone.uninitialize.assert_not_called()

    def test_shutdown_not_reported_on_bad_http_or_false_ok(self):
        bridge = self.attach()
        for code, body in ((503, {"ok": True}), (200, {"ok": False}), (200, {"ok": True})):
            self.request.side_effect = [bridge.handle_health(), (code, body)]
            failure = self.tool("maya_manage", error=True, action="shutdown", session_id=bridge.session_id)
            self.assertNotIn("shutdown", failure)
        self.request.side_effect = self.route
        self.cmds.file.return_value = True
        accepted = self.tool("maya_manage", action="shutdown", session_id=bridge.session_id)
        self.assertEqual((accepted["status"], accepted["scope"]), ("accepted", "bridge"))
        self.assertTrue(accepted["modified"])
        self.assertTrue(bridge._closing)
        self.assertEqual(bridge.handle_context({"session_id": bridge.session_id})[0], 503)
        self.maya.standalone.uninitialize.assert_not_called()

    def test_abandoned_dirty_check_does_not_close_later(self):
        bridge = self.attach(mode="headless")
        release = threading.Event()
        self.cmds.file.side_effect = lambda **kw: release.wait(2) and False
        with ThreadPoolExecutor(max_workers=1) as pool:
            bridge._schedule = pool.submit
            try:
                error = self.tool("maya_manage", error=True, action="shutdown",
                                  session_id=bridge.session_id, timeout=0.15)
                self.assertEqual(error["execution_state"], "running")
            finally:
                release.set()
        self.assertFalse(bridge._closing)
        self.assertFalse(bridge._exec_lock.locked())

    def test_http_handler_stops_only_after_accepted_and_never_uninitializes(self):
        bridge = self.attach(mode="headless")
        bridge._schedule = lambda cb: cb()
        bridge.stop = Mock()
        handler = object.__new__(server.Handler)
        handler.path = "/shutdown"
        handler.server = SimpleNamespace(agent=bridge)
        handler._send = Mock()
        for dirty, expected in ((True, 409), (False, 202)):
            self.cmds.file.return_value = dirty
            raw = json.dumps({"session_id": bridge.session_id}).encode()
            handler.headers = {"Content-Length": str(len(raw))}
            handler.rfile = io.BytesIO(raw)
            handler.do_POST()
            self.assertEqual(handler._send.call_args[0][0], expected)
            self.assertEqual(bridge.stop.called, not dirty)
        bridge.stop.assert_called_once()
        self.maya.standalone.uninitialize.assert_not_called()

    def test_standalone_owner_cleans_up_once_even_if_binding_failed(self):
        attach = self.replace(server, "agent_server")
        server._run_standalone("nonce")
        attach.assert_called_once_with(_launch_id="nonce")
        attach.return_value.wait_closed.assert_called_once()
        self.maya.standalone.uninitialize.assert_called_once()
        self.maya.standalone.reset_mock()
        attach.side_effect = RuntimeError("bind failed")
        with self.assertRaises(RuntimeError):
            server._run_standalone("nonce")
        self.maya.standalone.uninitialize.assert_called_once()
