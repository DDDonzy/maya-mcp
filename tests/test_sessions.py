import io
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock

from maya_agent import __version__, client, config, launcher, registry, server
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
        self.assertEqual(client.list_sessions(), {"sessions": []})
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
        self.assertEqual(client.list_sessions()["sessions"][0]["session_id"], old)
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
        self.assertEqual(self.tool("maya_session", action="list"), {"sessions": []})
        gui = self.attach()
        other = self.attach(mode="headless")
        other._exec_lock.acquire()
        self.cmds.reset_mock()
        sessions = self.tool("maya_session", action="list")["sessions"]
        self.assertEqual({item["session_id"] for item in sessions}, {gui.session_id, other.session_id})
        self.assertTrue(all("port" not in item for item in sessions))
        detail = self.tool("maya_session", action="list", session_id=other.session_id)
        self.assertTrue(detail["busy"])
        self.assertNotIn("port", detail)
        self.assertEqual(self.cli("status", "--session-id", other.session_id), (0, detail))
        self.assertTrue(all("port" not in item for item in self.cli("status")[1]["sessions"]))
        failure = self.tool("maya_exec", error=True, code="print(1)")
        self.assertEqual((failure["error_code"], failure["execution_state"]), ("bad_request", "not_started"))
        with self.assertRaises(client.MayaExecError) as err:
            client.exec_code(code="print(1)")
        self.assertEqual((err.exception.error_code, len(err.exception.details["candidates"])),
                         ("ambiguous_session", 2))
        self.assertEqual(self.tool("maya_capture_viewport", error=True,
                                   session_id=other.session_id)["error_code"], "busy")
        self.assertEqual(self.cmds.mock_calls, [])
        self.assertNotIn("/context", server.Handler.routes)
        self.assertEqual(self.tool("maya_exec", session_id=gui.session_id, code="print(1)")["stdout"], "1")

    def test_headless_capture_requires_an_explicit_id_even_with_only_one_live_bridge(self):
        self.attach(mode="headless")
        failure = self.tool("maya_capture_viewport", error=True, camera="persp")
        self.assertEqual((failure["error_code"], failure["execution_state"]), ("wrong_mode", "not_started"))
        self.assertIn("session_id", failure["error"])
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))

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

    def test_dead_or_invalid_records_are_not_operable(self):
        bridge = self.attach()
        del self.endpoints[bridge.port]
        folder = self.tmp / "sessions"
        (folder / (registry.new_id() + ".json")).write_text("broken", encoding="utf-8")
        self.assertEqual(client.list_sessions()["sessions"], [])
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
        result = self.tool("maya_session", action="start", mode="headless", version="2024", reuse=True)
        self.assertEqual(result["session_id"], launched[0].session_id)
        self.assertEqual(result["mode"], "headless")
        self.assertNotIn("port", result)
        reused = self.tool("maya_session", action="start", mode="headless", version="2024", reuse=True)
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
        # Custom path and explicit version are mutually exclusive before spawning.
        for kw in (dict(mayapy_path=exe, version="2024"), dict(gui=True, maya_path=exe, version="2024"),
                   dict(mayapy_path=exe, version="auto")):
            with self.assertRaises(client.protocol.BadRequest):
                launcher.run_maya(**kw)
        launcher.subprocess.Popen.assert_not_called()
        launcher._spawn_windows_interactive.assert_not_called()

        self.installs.return_value = [dict(version="2024", mayapy=str(exe), maya=str(exe))]
        for mode, version in (("gui", "2024"), ("headless", "2023")):
            def spawn(cmd, **kwargs):
                self.attach(mode=mode, version=version, launch_id=re.search("[a-f0-9]{32}", cmd[-1]).group())
                return Mock()
            launcher.subprocess.Popen.side_effect = spawn
            with self.assertRaises(client.MayaExecError) as err:
                launcher.run_maya(version="2024")
            self.assertEqual(err.exception.error_code, "unexpected_session")
            self.assertEqual(err.exception.execution_state, "completed")
            self.assertEqual(err.exception.details["session"]["version"], version)

    def test_partial_discovery_timeout_never_routes_implicitly_to_other_window(self):
        first = self.attach()
        second = self.attach()
        timed_out = {first.port}

        def flaky(method, path, port, payload=None, timeout=None):
            if port in timed_out:
                raise ConnectionError("timed out") from TimeoutError("timed out")
            return self.route(method, path, port, payload, timeout)

        self.request.side_effect = flaky
        listed = self.tool("maya_session", action="list")
        self.assertEqual([s["session_id"] for s in listed["sessions"]], [second.session_id])
        self.assertTrue(listed["incomplete"])
        self.assertEqual(listed["unreachable_count"], 1)
        self.assertEqual([s["session_id"] for s in listed["unreachable"]], [first.session_id])

        # Implicit operations must refuse rather than silently picking B.
        with self.assertRaises(client.MayaExecError) as err:
            client.exec_code(code="touched = True")
        self.assertEqual((err.exception.error_code, err.exception.execution_state),
                         ("ambiguous_session", "not_started"))
        self.assertTrue(err.exception.details["incomplete"])
        self.assertEqual(self.tool("maya_capture_viewport", error=True)["error_code"], "ambiguous_session")
        reuse_err = self.tool("maya_session", error=True, action="start", mode="gui", version="2024", reuse=True)
        self.assertEqual((reuse_err["error_code"], reuse_err["incomplete"]), ("ambiguous_session", True))

        # Explicit target A fails cleanly without falling over to B.
        direct_a = self.tool("maya_exec", error=True, session_id=first.session_id, code="touched = True")
        self.assertEqual((direct_a["error_code"], direct_a["execution_state"], direct_a["session_id"]),
                         ("session_unreachable", "not_started", first.session_id))
        self.assertFalse(hasattr(self.main, "touched"))

        # Explicit target B still succeeds and echoes its session_id.
        ok_b = self.tool("maya_exec", session_id=second.session_id, code="print('B')")
        self.assertEqual(ok_b, {"ok": True, "stdout": "B", "session_id": second.session_id})

        # Once A is definitively dead (ConnectionRefusedError), implicit discovery cleanly selects B.
        del self.endpoints[first.port]
        timed_out.clear()
        clean = self.tool("maya_session", action="list")
        self.assertEqual([s["session_id"] for s in clean["sessions"]], [second.session_id])
        self.assertNotIn("incomplete", clean)

    def test_parallel_discovery_uses_shared_budget_not_serial_sum(self):
        import time

        bridges = [self.attach() for _ in range(4)]

        def slow(method, path, port, payload=None, timeout=None):
            time.sleep(0.06)
            raise ConnectionError("timed out") from TimeoutError("timed out")

        self.request.side_effect = slow
        start = time.perf_counter()
        result = client.list_sessions(timeout=0.05)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.2)
        self.assertEqual(result["sessions"], [])
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["unreachable_count"], len(bridges))

    def test_cli_json_output_survives_narrow_cp1252_stdout(self):
        from maya_agent import __main__ as cli_mod

        bridge = self.attach()
        raw = io.BytesIO()
        wrapper = io.TextIOWrapper(raw, encoding="cp1252")
        with redirect_stdout(wrapper):
            code = cli_mod.main(["exec_code", "--session-id", bridge.session_id, "print('中文成功')"])
            wrapper.flush()
        self.assertEqual(code, 0)
        parsed = json.loads(raw.getvalue().decode("cp1252"))
        self.assertEqual(parsed["stdout"], "中文成功")
        self.assertEqual(parsed["session_id"], bridge.session_id)

    def test_scene_snapshot_cached_in_health_refreshed_on_exec_and_watchers_cleaned_up(self):
        state = {"file": "", "modified": False, "up_axis": "y", "linear_unit": "cm", "fps": 24.0}
        self.cmds.file.side_effect = lambda **kw: state["file"] if kw.get("sceneName") else state["modified"]
        self.cmds.upAxis.side_effect = lambda **kw: state["up_axis"]
        self.cmds.currentUnit.side_effect = lambda **kw: state["linear_unit"] if kw.get("linear") else "film"
        self.om.MTime.return_value.asUnits.side_effect = lambda unit: state["fps"]
        next_cid = iter(range(101, 200))
        registered = {}
        removed = []

        def add_cb(event, fn):
            cid = next(next_cid)
            registered[event] = (cid, fn)
            return cid

        self.om.MEventMessage.addEventCallback.side_effect = add_cb
        self.om.MMessage.removeCallback.side_effect = lambda cid: removed.append(cid)
        self.bind.side_effect = [Mock(server_address=(config.DEFAULT_HOST, 49201))]
        with redirect_stdout(io.StringIO()):
            bridge = server.agent_server()
        self.endpoints[bridge.port] = bridge
        self.assertEqual(len(bridge._scene_callbacks), len(server._SCENE_EVENTS))
        self.cmds.scriptJob.assert_not_called()

        # list reads cached snapshot from /health without touching Maya cmds.
        self.cmds.reset_mock()
        listed = self.tool("maya_session", action="list")["sessions"]
        self.assertEqual(self.cmds.mock_calls, [])
        self.assertEqual(listed[0]["scene"], {
            "file": None, "modified": False, "up_axis": "y", "linear_unit": "cm", "fps": 24.0,
        })

        # OpenMaya event callback refreshes the snapshot without needing an exec call.
        state.update(linear_unit="m", fps=30.0)
        registered["linearUnitChanged"][1](None)
        self.cmds.reset_mock()
        after_event = self.tool("maya_session", action="list", session_id=bridge.session_id)
        self.assertEqual(self.cmds.mock_calls, [])
        self.assertEqual((after_event["scene"]["linear_unit"], after_event["scene"]["fps"]), ("m", 30.0))

        # Exec updates the scene; Bridge refreshes snapshot on main thread after execution.
        def mutate_scene():
            state.update(file="D:/scenes/hero.ma", modified=True, up_axis="z", linear_unit="m", fps=60.0)
        self.main.mutate_scene = mutate_scene
        self.tool("maya_exec", session_id=bridge.session_id, code="mutate_scene()")
        self.cmds.reset_mock()
        detail = self.tool("maya_session", action="list", session_id=bridge.session_id)
        self.assertEqual(self.cmds.mock_calls, [])
        self.assertEqual(detail["scene"], {
            "file": "D:/scenes/hero.ma", "modified": True, "up_axis": "z", "linear_unit": "m", "fps": 60.0,
        })

        # Stopping the Bridge cleans up all registered MEventMessage callbacks.
        expected_cids = list(bridge._scene_callbacks)
        removed.clear()
        bridge.stop()
        self.assertEqual(removed, expected_cids)
        self.assertEqual(bridge._scene_callbacks, [])
        self.cmds.scriptJob.assert_not_called()


class ProductVersions(OfflineCase):
    def test_mismatch_is_diagnostic_only_even_for_plain_capture_and_reuse(self):
        bridge = self.attach()
        bridge._scene_snapshot = {"file": "scene.ma"}
        _, live = bridge.handle_health()
        health = self.replace(bridge, "handle_health")
        for version in ("2.1.0", "2.1.2", __version__ + " ", None):
            with self.subTest(version=version):
                body = dict(live, server_version=version)
                if version is None:
                    del body["server_version"]
                health.return_value = 200, body
                sid = bridge.session_id
                diagnostic = self.tool("maya_session", action="list", session_id=sid)
                self.assertEqual(self.tool("maya_session", action="list")["sessions"], [diagnostic])
                self.assertEqual(self.cli("status", "--session-id", sid), (0, diagnostic))
                self.assertEqual(diagnostic["version"], "2024")
                self.assertNotIn("scene", diagnostic)
                self.assertNotIn("port", diagnostic)
                status, cli_error = self.cli("capture_viewport")
                self.assertNotEqual(status, 0)
                errors = [
                    diagnostic, cli_error,
                    self.tool("maya_capture_viewport", error=True, session_id=sid),
                    self.tool("maya_capture_viewport", error=True, frames=[1, 12, 24]),
                    self.tool("maya_exec", error=True, session_id=sid, code="pass"),
                    self.tool("maya_session", error=True, action="shutdown", session_id=sid),
                    self.tool("maya_session", error=True, action="start", mode="gui", version="2024", reuse=True),
                ]
                for error in errors:
                    self.assertEqual((error["error_code"], error["execution_state"]), ("version_mismatch", "not_started"))
                    self.assertEqual((error["session_id"], error["client_version"], error["bridge_version"]),
                                     (sid, __version__, version))
                    self.assertIn("reconnect", error["error"])
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))
        launcher.subprocess.Popen.assert_not_called()
        launcher._spawn_windows_interactive.assert_not_called()
        self.maya.utils.executeDeferred.assert_not_called()

    def test_bridge_rejects_old_clients_before_scheduling_any_operation(self):
        bridge = self.attach()
        schedule = self.replace(bridge, "_schedule", side_effect=AssertionError("unexpected dispatch"))
        for path, method in server.Handler.routes.items():
            for version in (None, "2.1.0", "2.1.2", 2024):
                with self.subTest(path=path, version=version):
                    body = {"session_id": bridge.session_id}
                    if version is not None:
                        body["client_version"] = version
                    if path == "/exec":
                        body.update(code="pass", filename="<agent>", argv=[])
                    code, reply = getattr(bridge, method)(body)
                    self.assertEqual((code, reply["ok"], reply["error_code"], reply["execution_state"]),
                                     (409, False, "version_mismatch", "not_started"))
                    self.assertEqual((reply["session_id"], reply["bridge_version"]), (bridge.session_id, __version__))
                    self.assertEqual(reply["client_version"], version if isinstance(version, str) else None)
        schedule.assert_not_called()
        self.assertFalse(bridge._closing)

    def test_incompatible_window_is_not_dropped_from_implicit_selection(self):
        old = self.attach()
        current = self.attach()
        _, body = old.handle_health()
        body.pop("server_version")
        self.replace(old, "handle_health", return_value=(200, body))
        listed = self.tool("maya_session", action="list")["sessions"]
        self.assertEqual({item["session_id"] for item in listed}, {old.session_id, current.session_id})
        self.assertEqual(self.tool("maya_capture_viewport", error=True)["error_code"], "ambiguous_session")
        reuse = self.tool("maya_session", error=True, action="start", mode="gui", version="2024", reuse=True)
        self.assertEqual(reuse["error_code"], "ambiguous_session")
        error = self.tool("maya_exec", error=True, session_id=old.session_id, code="pass")
        self.assertEqual(error["error_code"], "version_mismatch")
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))
        self.assertTrue(self.tool("maya_exec", session_id=current.session_id, code="pass")["ok"])
        launcher.subprocess.Popen.assert_not_called()
        launcher._spawn_windows_interactive.assert_not_called()

    def test_wrong_product_loaded_at_startup_is_not_retried(self):
        exe = self.tmp / "mayapy.exe"
        exe.touch()
        self.replace(server, "__version__", "2.1.0")

        def spawn(cmd, **kwargs):
            self.attach(mode="headless", launch_id=re.search("[a-f0-9]{32}", cmd[-1]).group())
            return Mock()

        launcher.subprocess.Popen.side_effect = spawn
        error = self.tool("maya_session", error=True, action="start", mode="headless", mayapy_path=str(exe))
        self.assertEqual((error["error_code"], error["bridge_version"]), ("version_mismatch", "2.1.0"))
        launcher.subprocess.Popen.assert_called_once()
        self.assertTrue(all(args[0] == "GET" for args, _ in self.request.call_args_list))


class Shutdown(OfflineCase):
    def test_reject_busy_dirty_and_require_id(self):
        bridge = self.attach(mode="headless")
        self.assertEqual(self.tool("maya_session", error=True, action="shutdown")["error_code"], "bad_request")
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
            failure = self.tool("maya_session", error=True, action="shutdown", session_id=bridge.session_id)
            self.assertNotIn("shutdown", failure)
        self.request.side_effect = self.route
        self.cmds.file.return_value = True
        accepted = self.tool("maya_session", action="shutdown", session_id=bridge.session_id)
        self.assertEqual((accepted["status"], accepted["scope"]), ("accepted", "bridge"))
        self.assertTrue(accepted["modified"])
        self.assertTrue(bridge._closing)
        self.assertEqual(bridge.handle_exec({"session_id": bridge.session_id, "client_version": __version__, "code": "pass",
                                             "filename": "<agent>", "argv": []})[0], 503)
        self.maya.standalone.uninitialize.assert_not_called()

    def test_abandoned_dirty_check_does_not_close_later(self):
        bridge = self.attach(mode="headless")
        release = threading.Event()
        self.cmds.file.side_effect = lambda **kw: release.wait(2) and False
        with ThreadPoolExecutor(max_workers=1) as pool:
            bridge._schedule = pool.submit
            try:
                error = self.tool("maya_session", error=True, action="shutdown",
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
            raw = json.dumps({"session_id": bridge.session_id, "client_version": __version__}).encode()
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
