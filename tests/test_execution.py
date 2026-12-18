import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from maya_agent import __version__, capture, client, protocol
from tests.support import OfflineCase


class Execution(OfflineCase):
    def setUp(self):
        super().setUp()
        self.bridge = self.attach()
        self.sid = self.bridge.session_id

    def test_inline_file_args_undo_and_opt_in_profile(self):
        small = self.tool("maya_exec", session_id=self.sid, code="value = 42; print('OK')")
        self.assertEqual(small, {"ok": True, "stdout": "OK", "session_id": self.sid})
        self.assertEqual(self.cmds.undoInfo.call_count, 2)
        self.assertEqual(self.request.call_args_list[-1][0][3]["session_id"], self.sid)
        self.assertEqual([c[0][0] for c in self.request.call_args_list], ["GET", "POST"])

        argv, path = sys.argv, sys.path
        file = self.tmp / "example.py"
        file.write_text("import sys\nprint(value, *sys.argv[1:])", encoding="utf-8")
        # MCP maya_exec always enforces undo_chunk and rejects manual undo_chunk arg.
        self.assertEqual(
            self.tool("maya_exec", error=True, session_id=self.sid, code="pass", undo_chunk=False)["error_code"],
            "bad_request",
        )
        result = self.tool("maya_exec", session_id=self.sid, file_path=str(file),
                           args=["A", "中文"], profile=True)
        self.assertEqual(result["stdout"], "42 A 中文")
        self.assertEqual(result["session_id"], self.sid)
        self.assertIs(sys.argv, argv)
        self.assertIs(sys.path, path)
        self.assertFalse(hasattr(self.main, "__file__"))
        self.assertEqual(self.cmds.undoInfo.call_count, 4)
        stats = result["performance"]
        self.assertEqual(set(stats), {"queue_ms", "execute_ms", "serialize_ms", "result_bytes"})
        self.assertTrue(all(n >= 0 for n in stats.values()))
        self.assertEqual(stats["result_bytes"], len(protocol.encode_json(
            {"ok": True, "stdout": "42 A 中文", "logs": []})))
        # Python client API still supports opt-out undo_chunk=False.
        direct = client.exec_code(session_id=self.sid, code="pass", undo_chunk=False)
        self.assertEqual(direct["session_id"], self.sid)
        self.assertEqual(self.cmds.undoInfo.call_count, 4)

    def test_invalid_requests_never_dispatch(self):
        for args in ({}, {"code": "pass"},
                     {"session_id": self.sid}, {"session_id": self.sid, "code": "pass", "file_path": "no.py"},
                     {"session_id": self.sid, "code": "1", "args": []},
                     {"session_id": self.sid, "code": "1", "profile": "false"},
                     {"session_id": None, "code": "1"}, {"session_id": "", "code": "1"},
                     {"session_id": self.sid, "code": "1", "session": "typo"},
                     {"session_id": self.sid, "code": "1", "undo_chunk": False},
                     {"session_id": self.sid, "code": "1", "timeout": -1},
                     {"session_id": self.sid, "code": "1", "timeout": float("nan")}):
            self.assertEqual(self.tool("maya_exec", error=True, **args)["error_code"], "bad_request")
        self.request.assert_not_called()
        request = dict(session_id=self.sid, client_version=__version__, code="x")
        self.assertEqual(self.bridge.handle_exec(request)[0], 400)

    def test_pending_timeout_cancels_even_late_callback_and_releases_lock(self):
        pending = []
        self.maya.utils.executeDeferred.side_effect = pending.append
        error = self.tool("maya_exec", error=True, session_id=self.sid, code="late = True", timeout=0.01)
        self.assertEqual((error["http_status"], error["error_code"], error["execution_state"]),
                         (504, "timeout", "not_started"))
        self.assertTrue(self.bridge._exec_lock.acquire(False))
        pending.pop()()
        self.assertTrue(self.bridge._exec_lock.locked())
        self.bridge._exec_lock.release()
        self.assertFalse(hasattr(self.main, "late"))
        self.maya.utils.executeDeferred.side_effect = lambda cb: cb()
        self.assertTrue(self.tool("maya_exec", session_id=self.sid, code="pass")["ok"])

    def test_scheduling_exception_cannot_leave_a_live_callback(self):
        queued = []

        def reject(job):
            queued.append(job)
            raise RuntimeError("scheduler failure")

        self.maya.utils.executeDeferred.side_effect = reject
        error = self.tool("maya_exec", error=True, session_id=self.sid, code="late = True")
        self.assertEqual(error["execution_state"], "not_started")
        queued[0]()
        self.assertFalse(hasattr(self.main, "late"))
        self.assertFalse(self.bridge._exec_lock.locked())

    def test_encode_failure_does_not_claim_code_was_never_run(self):
        self.bridge._execute_captured = Mock(return_value={"ok": True, "bad": object()})
        for profile in (False, True):
            error = self.tool("maya_exec", error=True, session_id=self.sid, code="pass", profile=profile)
            self.assertEqual(error["execution_state"], "completed")

    def test_started_timeout_keeps_busy_until_completion_without_replay(self):
        entered, release = threading.Event(), threading.Event()
        def work(*args, **kwargs):
            entered.set()
            release.wait(2)
            return {"ok": True}
        self.bridge._execute_captured = Mock(side_effect=work)
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.maya.utils.executeDeferred.side_effect = pool.submit
            try:
                error = self.tool("maya_exec", error=True, session_id=self.sid, code="pass", timeout=0.15)
                self.assertTrue(entered.is_set())
                self.assertEqual((error["execution_state"], error["error_code"]), ("running", "timeout"))
                busy = self.tool("maya_exec", error=True, session_id=self.sid, code="pass")
                self.assertEqual((busy["error_code"], busy["execution_state"]), ("busy", "not_started"))
                self.assertEqual(self.tool("maya_session", error=True, action="shutdown",
                                           session_id=self.sid)["error_code"], "busy")
            finally:
                release.set()
        self.bridge._execute_captured.assert_called_once()
        self.assertFalse(self.bridge._exec_lock.locked())

    def test_transport_failure_and_http_errors_do_not_replay(self):
        for reply, code, state in (
            (ConnectionError("lost after POST"), "connection_error", "unknown"),
            ((504, {"ok": False, "error_code": "timeout", "error": "lost"}), "timeout", "unknown"),
            ((400, {"ok": False, "error_code": "bad_request", "execution_state": "not_started"}),
             "bad_request", "not_started"),
        ):
            self.request.reset_mock()
            self.request.side_effect = [self.bridge.handle_health(), reply]
            failure = self.tool("maya_exec", error=True, code="pass", session_id=self.sid)
            self.assertEqual((failure["error_code"], failure["execution_state"]), (code, state))
            self.assertEqual(self.request.call_count, 2)

    def test_system_exit_and_exceptions_preserve_output_logs_and_traceback(self):
        for name in ("SystemExit", "ValueError", "KeyboardInterrupt"):
            result = self.tool("maya_exec", error=True, session_id=self.sid,
                               code="print('before'); message('check', 3); raise %s(2)" % name)
            self.assertEqual(result["error_type"], name)
            self.assertEqual(result["error_code"], "execution_error")
            self.assertEqual(result["execution_state"], "failed")
            self.assertIn(name + ": 2", result["traceback"])
            self.assertEqual(result["stdout"], "before")
            self.assertEqual(result["logs"], [{"level": "warning", "text": "check"}])
            if name == "SystemExit":
                self.assertEqual(result["exit_code"], 2)
        self.assertEqual(self.cmds.undoInfo.call_count, 6)
        self.assertEqual(self.om.MMessage.removeCallback.call_count, 3)
        self.assertFalse(self.bridge._exec_lock.locked())

    def test_headless_interrupt_preserves_output_and_pump_serves_next_request(self):
        bridge = self.attach(mode="headless")
        bridge._httpd = object()  # run the real pump without binding a listener
        params = dict(session_id=bridge.session_id, client_version=__version__, filename="<agent>", argv=[], timeout=2)

        def requests():
            try:
                first = bridge.handle_exec(dict(params, code="print('before'); raise KeyboardInterrupt()"))
                return first, bridge.handle_exec(dict(params, code="print('after')"))
            finally:
                bridge._job_queue.put(lambda: setattr(bridge, "_httpd", None))

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(requests)
            try:
                bridge.wait_closed()
            except KeyboardInterrupt:
                self.fail("script interrupt escaped the main-thread callback")
            (status, error), (next_status, result) = future.result(timeout=2)
        self.assertEqual((status, error["ok"], error["error_type"]), (200, False, "KeyboardInterrupt"))
        self.assertEqual((error["error_code"], error["execution_state"]), ("execution_error", "failed"))
        self.assertEqual(error["stdout"], "before")
        self.assertIn("KeyboardInterrupt", error["traceback"])
        self.assertEqual((next_status, result["ok"], result["stdout"]), (200, True, "after"))
        self.assertFalse(bridge._exec_lock.locked())

    def test_active_callback_interrupt_is_relayed_but_idle_interrupt_propagates(self):
        self.bridge._execute_captured = Mock(side_effect=KeyboardInterrupt("callback"))
        failure = self.tool("maya_exec", error=True, session_id=self.sid, code="pass")
        self.assertEqual(failure["error_type"], "KeyboardInterrupt")
        self.assertFalse(self.bridge._exec_lock.locked())

        bridge = self.attach(mode="headless")
        bridge._httpd = object()
        bridge._job_queue.get = Mock(side_effect=[KeyboardInterrupt(), lambda: setattr(bridge, "_httpd", None)])
        with self.assertRaises(KeyboardInterrupt):
            bridge.wait_closed()

    def test_compile_failure_is_not_started_but_nested_syntax_error_is_failed(self):
        invalid = self.tool("maya_exec", error=True, session_id=self.sid, code="touched = True\nif True")
        self.assertEqual((invalid["error_type"], invalid["execution_state"]), ("SyntaxError", "not_started"))
        self.assertIn("SyntaxError", invalid["traceback"])
        self.assertFalse(hasattr(self.main, "touched"))
        self.cmds.undoInfo.assert_not_called()

        nested = self.tool("maya_exec", error=True, session_id=self.sid,
                           code="touched = True; print('before'); exec('if True')")
        self.assertEqual((nested["error_type"], nested["execution_state"]), ("SyntaxError", "failed"))
        self.assertEqual(nested["stdout"], "before")
        self.assertTrue(self.main.touched)

    def test_interleaved_output_order_and_intentional_repetitions(self):
        result = self.tool("maya_exec", session_id=self.sid, code=(
            "print('a'); message('b\\n', 1); print('c'); print('c'); message('c\\n', 1)"
        ))
        self.assertEqual(result["stdout"], "a\nb\nc\nc\nc")
        self.assertNotIn("error_log_count", result)
        self.assertEqual(list(self.tmp.glob("*.log")), [])

    def test_warning_flood_retains_counts_error_and_full_events(self):
        result = self.tool("maya_exec", session_id=self.sid, code=(
            "for i in range(1000): message('warning text', 3)\n"
            "message('last error', 4); print('OK')"
        ))
        self.assertTrue(result["truncated"])
        self.assertEqual(result["error_log_count"], 1)
        self.assertEqual(result["log_counts"], {"warning": 1000, "error": 1})
        self.assertEqual(result["logs"][0]["count"], 1000)
        self.assertEqual(result["logs"][1], {"level": "error", "text": "last error"})
        self.assertLess(len(protocol.encode_json(result)), 1024)
        report = Path(result["full_output_path"]).read_text(encoding="utf-8")
        self.assertEqual(report.count("[warning] warning text"), 1000)
        self.assertTrue(report.endswith("[error] last error\nOK\n"))

    def test_large_output_failure_is_bounded_and_full_report_survives(self):
        failure = self.tool("maya_exec", error=True, session_id=self.sid, profile=True, code=(
            "print('中'*10000); message('M'*10000, 3); raise ValueError('x'*10000)"
        ))
        self.assertTrue(failure["truncated"])
        self.assertIn("performance", failure)
        self.assertEqual(failure["stdout_chars"], 10001)
        self.assertEqual(len(failure["stdout"]), capture.STDOUT_LIMIT)
        self.assertLessEqual(len(failure["logs"][0]["text"]), capture.LOG_TEXT_LIMIT)
        self.assertLessEqual(len(failure["traceback"]), capture.TRACE_LIMIT)
        self.assertIn('File "<agent>"', failure["traceback"])
        report = Path(failure["full_output_path"]).read_text(encoding="utf-8")
        self.assertTrue(report.startswith("中"*10000))
        self.assertIn("M"*10000, report)
        self.assertIn("ValueError: " + "x"*10000, report)

    def test_report_write_failure_does_not_abort_user_work(self):
        self.replace(capture.tempfile, "NamedTemporaryFile", side_effect=OSError("full"))
        data = self.tool("maya_exec", session_id=self.sid, code="print('x'*9000); after = True")
        self.assertTrue(self.main.after)
        self.assertEqual(data["output_error"], "full")
        self.assertNotIn("full_output_path", data)

    def test_undo_chunk_open_and_close_failures_are_reported_without_masking(self):
        # 1. openChunk failure is reported alongside script success, closeChunk skipped.
        self.cmds.undoInfo.side_effect = lambda **kw: (_ for _ in ()).throw(RuntimeError("open boom")) if kw.get("openChunk") else None
        opened_fail = self.tool("maya_exec", session_id=self.sid, code="ran_open = True; print('ok')")
        self.assertTrue(self.main.ran_open)
        self.assertTrue(opened_fail["ok"])
        self.assertEqual(opened_fail["stdout"], "ok")
        self.assertIs(opened_fail["undo_opened"], False)
        self.assertIn("openChunk failed", opened_fail["undo_error"])
        self.assertEqual(self.cmds.undoInfo.call_count, 1)

        # 2. closeChunk failure on successful script keeps ok=True and stdout.
        self.cmds.undoInfo.reset_mock()
        self.cmds.undoInfo.side_effect = lambda **kw: (_ for _ in ()).throw(RuntimeError("close boom")) if kw.get("closeChunk") else None
        closed_fail = self.tool("maya_exec", session_id=self.sid, code="ran_close = True; print('done')")
        self.assertTrue(self.main.ran_close)
        self.assertTrue(closed_fail["ok"])
        self.assertEqual(closed_fail["stdout"], "done")
        self.assertIs(closed_fail["undo_closed"], False)
        self.assertIn("closeChunk failed", closed_fail["undo_error"])

        # 3. closeChunk failure after script error preserves original exception and traceback.
        both_fail = self.tool("maya_exec", error=True, session_id=self.sid, code="a = 1\nb = a / 0")
        self.assertEqual((both_fail["error_type"], both_fail["execution_state"]), ("ZeroDivisionError", "failed"))
        self.assertIn("line 2", both_fail["traceback"])
        self.assertNotIn("run_user_code", both_fail["traceback"])
        self.assertIs(both_fail["undo_closed"], False)
        self.assertIn("closeChunk failed", both_fail["undo_error"])

    def test_bom_script_encoding_and_no_future_annotations_inheritance(self):
        bom_file = self.tmp / "bom_typed.py"
        bom_file.write_bytes(
            "def typed(x: int): pass\nprint(typed.__annotations__['x'] is int)\n".encode("utf-8-sig")
        )
        res = self.tool("maya_exec", session_id=self.sid, file_path=str(bom_file))
        self.assertEqual(res["stdout"], "True")

        explicit_future = self.tool(
            "maya_exec", session_id=self.sid,
            code="from __future__ import annotations\ndef f(x: int): pass\nprint(f.__annotations__['x'])",
        )
        self.assertEqual(explicit_future["stdout"], "int")

        bad_encoding = self.tmp / "bad.py"
        bad_encoding.write_bytes(b"\xff\xfe\x00\x00invalid")
        err = self.tool("maya_exec", error=True, session_id=self.sid, file_path=str(bad_encoding))
        self.assertEqual((err["error_code"], err["execution_state"]), ("bad_request", "not_started"))
