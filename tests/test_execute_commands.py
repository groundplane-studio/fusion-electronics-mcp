"""Fusion 2707.1.23: EcadDrawing.executeCommands runs a write as ONE undo step (verified live),
and autoroute runs its AUTO call inside the job's own lock hold."""

import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from test_server import load_addin
from test_ungrouped_undo import Ungrouped, VIAS, ok

from fusion_mcp.session import Session, Snapshot, WriteFailed


class _Msg:
    def __init__(self, text):
        self.text = text


class _Res:
    def __init__(self, i, cmd, status, msgs=()):
        self.commandIndex, self.command, self.status = i, cmd, status
        self.messages = [_Msg(m) for m in msgs]


class _Input:
    def __init__(self):
        self.cmds, self.stopOnError, self.rollbackOnError = [], True, True

    def addRange(self, cmds):
        self.cmds += cmds
        return True


class _Batch:
    def __init__(self, inp, fail_on):
        self.commandResults, msgs, failed = [], [], False
        for i, c in enumerate(inp.cmds):
            if failed:
                self.commandResults.append(_Res(i, c, 3))
            elif c.split()[0] == fail_on:
                failed = True
                self.commandResults.append(_Res(i, c, 2, [f"Unknown command: {fail_on}"]))
                msgs.append(f"Unknown command: {fail_on}")
            else:
                self.commandResults.append(_Res(i, c, 0))
        self.success = not failed
        self.startedCommandCount = sum(1 for r in self.commandResults if r.status != 3)
        self.messages = [_Msg(m) for m in msgs]


class _Board:
    objectType = "adsk::electron::Board"

    def __init__(self, batches=True, fail_on=None):
        self.inputs, self.fail_on = [], fail_on
        if batches:
            self.createCommandInput = lambda: _Input()
            self.executeCommands = self._execute

    def _execute(self, inp):
        self.inputs.append(inp)
        return _Batch(inp, self.fail_on)


class AddinBatchTest(unittest.TestCase):
    def setUp(self):
        self.a = load_addin()
        self.text = []
        self.board = _Board()
        for k in ("Board", "Schematic", "Library"):
            setattr(sys.modules["adsk.electron"], k, types.SimpleNamespace(cast=lambda p: p))
        self.a._app = types.SimpleNamespace(activeProduct=self.board,
                                            executeTextCommand=lambda line: self.text.append(line) or "")

    def test_write_runs_as_one_batch_and_is_grouped(self):
        res = self.a.op_run({"commands": VIAS})
        self.assertTrue(res["grouped"])
        self.assertEqual(self.text, [])
        inp = self.board.inputs[0]
        self.assertEqual(len(inp.cmds), 4)
        self.assertTrue(inp.stopOnError)
        self.assertFalse(inp.rollbackOnError)      # Fusion's rollback leaves net names taken
        self.assertTrue(res["batch"]["success"])

    def test_failed_batch_names_the_command(self):
        self.board.fail_on = "MOVE"
        res = self.a.op_run({"commands": "VIA 'N' 0.3 (1 1); MOVE 'R9' (1 1); VIA 'N' 0.3 (2 2);"})
        self.assertFalse(res["batch"]["success"])
        self.assertEqual(res["batch"]["failed"]["command"], "MOVE 'R9' (1 1)")
        self.assertIn("Unknown command", res["raw"])

    def test_auto_stays_a_text_command(self):
        res = self.a.op_run({"commands": "AUTO;"})
        self.assertFalse(res["grouped"])
        self.assertEqual(self.board.inputs, [])
        self.assertEqual(len(self.text), 1)

    def test_without_execute_commands_falls_back_ungrouped(self):
        self.a._app.activeProduct = _Board(batches=False)
        res = self.a.op_run({"commands": VIAS})
        self.assertFalse(res["grouped"])
        self.assertEqual(len(self.text), 1)

    def test_script_runs_as_a_batch(self):
        res = self.a.op_run_script({"script": "VIA 'N' 0.3 (1 1);\nVIA 'N' 0.3 (2 2);\n"})
        self.assertTrue(res["grouped"])
        self.assertEqual(self.board.inputs[0].cmds, ["VIA 'N' 0.3 (1 1)", "VIA 'N' 0.3 (2 2)"])
        self.assertEqual(self.text, [])

    def test_library_script_with_edit_keeps_run_script(self):
        self.board.objectType = "adsk::electron::Library"
        res = self.a.op_run_script({"script": "EDIT 'X.sym';\nWIRE 0.25 (0 0) (1 1);\n"})
        self.assertFalse(res["grouped"])
        self.assertEqual(self.board.inputs, [])
        self.assertTrue(self.text[0].startswith("Electron.runScript"))


class BatchFailure(Ungrouped):
    """Grouped like executeCommands, but the batch stops at its 3rd command with 2 applied."""
    def __init__(self):
        super().__init__(grouped=True)

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        if op == "run" and args["commands"].strip() != "UNDO;":
            self.ran.append(args["commands"])
            self.steps += 1                        # partial changes: still one undo step
            return {"raw": "Unknown command: FROBNICATE", "grouped": True,
                    "batch": {"success": False, "started": 3,
                              "failed": {"index": 2, "command": "FROBNICATE",
                                         "messages": ["Unknown command: FROBNICATE"]}}}
        return super().call(op, args, timeout, answers, forms)


class SessionBatchTest(unittest.TestCase):
    def test_failed_batch_fails_the_write_and_one_undo_restores(self):
        fb = BatchFailure()
        with self.assertRaises(WriteFailed) as cm:
            Session(fb).verified_write("board", VIAS, ok, schematic=False)
        self.assertIn("FROBNICATE", str(cm.exception))
        self.assertEqual(fb.undos(), 1)
        self.assertEqual(fb.steps, 0)

    def test_autoroute_record_undoes_invisible_steps_too(self):
        """History: an earlier via, then autoroute's LOAD job, route, LOAD saved, then a failed
        rerun's stray step. Only the via and the route show in the export."""
        fb = Invisible(["via", "load_job", "route", "load_saved", "stray"])
        s = Session(fb)
        before = Snapshot(fb.export_for(["via"]), None)
        s.record_write("board", before, s.snapshot(schematic=False), 6,
                       settled=lambda: fb.settings() == "saved")
        res = s.undo_call("board")
        self.assertEqual(res, {"undo_steps": 4})
        self.assertEqual(fb.history, ["via"])        # the earlier via is kept, settings as saved


class Invisible(Ungrouped):
    """An undo history of named steps; the export shows only vias and routes, and the
    autorouter settings follow the last AUTO LOAD still applied."""
    def __init__(self, history):
        super().__init__()
        self.history = list(history)

    def export_for(self, hist):
        return self.xml + "".join(f"<!-- {h} -->" for h in hist if h in ("via", "route")).encode()

    def settings(self):
        loads = [h for h in self.history if h.startswith("load_")]
        return "job" if loads and loads[-1] == "load_job" else "saved"

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        if op == "run":
            assert args["commands"].strip() == "UNDO;"
            self.ran.append("UNDO;")
            self.history.pop()
            return {"raw": ""}
        if op == "export":
            path = os.path.join(os.path.dirname(__file__), "fixtures", f"_tmp_invisible_{id(self)}.brd")
            with open(path, "wb") as f:
                f.write(self.export_for(self.history))
            return {"path": path}
        return super().call(op, args, timeout, answers, forms)


class _Win:
    def __init__(self, title):
        self.title, self.is_toast, self.hwnd = title, False, id(self)


class AutorouteLockTest(unittest.TestCase):
    def test_auto_runs_inside_the_callers_hold_and_dialog_is_watched(self):
        from fusion_mcp import autoroute as AR
        from fusion_mcp.fusion_lock import FusionLock

        import tempfile
        lock = FusionLock(os.path.join(tempfile.mkdtemp(), "ar.lock"), wait_s=2)
        state = {"called": None, "dialog_until": None}

        class FakeBridge:
            def __init__(self, info_path=None, watch_dialogs=True):
                self.info_path, self.lock = info_path, lock

            def _info(self):
                return {"pid": 1}

            def call(self, op, args=None, timeout=60, **kw):
                with lock.hold(op):                 # the real call takes the lock
                    return self.call_in_hold(op, args, timeout)

            def call_in_hold(self, op, args=None, timeout=60, **kw):
                state["called"] = time.monotonic()
                state["dialog_until"] = time.monotonic() + 1.0     # 2707: dialog after the return
                return {"raw": ""}

        def windows(pid):
            u = state["dialog_until"]
            return [_Win("Routing Variants Dialog")] if u and time.monotonic() < u else []

        with mock.patch.object(AR, "Bridge", FakeBridge), \
                mock.patch.object(AR.dg, "supported", lambda: True), \
                mock.patch.object(AR.dg, "windows", windows), \
                mock.patch.object(AR.dg, "read", lambda w: {"items": []}):
            t0 = time.monotonic()
            with lock.hold("autoroute"):
                res = AR.run(FakeBridge(), "AUTO;", timeout_s=20, poll_s=0.1)
            took = time.monotonic() - t0
        self.assertIsNotNone(state["called"])
        self.assertLess(state["called"] - t0, 1.0)      # not stuck behind the caller's hold
        self.assertGreaterEqual(took, 1.0)              # waited for the dialog to close
        self.assertLess(took, 5.0)
        self.assertFalse(res["timed_out"])


if __name__ == "__main__":
    unittest.main()
