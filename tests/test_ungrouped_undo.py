"""Fusion 2707.1.23 has no beginDesignChange: each command in a write is its own undo step.
Rollback and the undo tool must still revert a whole call, and never more."""

import os
import unittest

from fusion_mcp.session import Session, WriteFailed, undo_steps

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


class Ungrouped:
    """Each editing command is one undo step; exports show how many are applied.
    grouped=None mimics an add-in from before the flag existed."""
    def __init__(self, grouped=False):
        self.grouped = grouped
        self.steps = 0
        self.ran = []
        with open(os.path.join(FIX, "mini.brd"), "rb") as f:
            self.xml = f.read()

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        if op == "activate":
            return {}
        if op == "run":
            cmds = args["commands"]
            self.ran.append(cmds)
            if cmds.strip() == "UNDO;":
                self.steps = max(0, self.steps - 1)
            else:
                self.steps += undo_steps(cmds)
            res = {"raw": "", "dialogs": []}
            if self.grouped is not None:
                res["grouped"] = self.grouped
            return res
        if op == "export":
            path = os.path.join(FIX, f"_tmp_ungrouped_{id(self)}_{len(self.ran)}.brd")
            with open(path, "wb") as f:
                f.write(self.xml + f"<!-- {self.steps} -->".encode())
            return {"path": path}
        raise AssertionError(op)

    def undos(self):
        return sum(1 for c in self.ran if c.strip() == "UNDO;")


VIAS = "VIA 'N' 0.3 (1 1); VIA 'N' 0.3 (2 2); VIA 'N' 0.3 (3 3); VIA 'N' 0.3 (4 4);"
ok = lambda b, a: (True, "ok")
bad = lambda b, a: (False, "wrong")


class UndoStepsTest(unittest.TestCase):
    def test_grid_and_settings_are_not_steps(self):
        self.assertEqual(undo_steps("GRID MM 0.0001; " + VIAS + " GRID LAST;"), 4)
        self.assertEqual(undo_steps("SET WIRE_BEND 2; DISPLAY 1; GRID LAST;"), 1)


class UngroupedRollbackTest(unittest.TestCase):
    def test_failed_ungrouped_write_is_fully_undone(self):
        fb = Ungrouped()
        with self.assertRaises(WriteFailed) as cm:
            Session(fb).verified_write("board", VIAS, bad, schematic=False)
        self.assertEqual(fb.steps, 0)
        self.assertEqual(fb.undos(), 4)
        self.assertNotIn("warning", str(cm.exception))

    def test_rollback_never_reverts_earlier_work(self):
        fb = Ungrouped()
        s = Session(fb)
        s.verified_write("board", "VIA 'N' 0.3 (9 9);", ok, schematic=False)
        with self.assertRaises(WriteFailed):
            s.verified_write("board", VIAS, bad, schematic=False)
        self.assertEqual(fb.steps, 1)

    def test_old_addin_without_flag_keeps_one_undo(self):
        fb = Ungrouped(grouped=None)
        with self.assertRaises(WriteFailed):
            Session(fb).verified_write("board", VIAS, bad, schematic=False)
        self.assertEqual(fb.undos(), 1)


class UndoCallTest(unittest.TestCase):
    def test_undo_call_reverts_the_whole_last_call(self):
        fb = Ungrouped()
        s = Session(fb)
        s.verified_write("board", "VIA 'N' 0.3 (9 9);", ok, schematic=False)
        s.verified_write("board", VIAS, ok, schematic=False)
        self.assertEqual(s.undo_call("board")["undo_steps"], 4)
        self.assertEqual(fb.steps, 1)
        self.assertEqual(s.undo_call("board")["undo_steps"], 1)
        self.assertEqual(fb.steps, 0)

    def test_outside_change_means_one_step_only(self):
        fb = Ungrouped()
        s = Session(fb)
        s.verified_write("board", VIAS, ok, schematic=False)
        fb.steps += 1                      # the user drew something in Fusion meanwhile
        res = s.undo_call("board")
        self.assertEqual(res["undo_steps"], 1)
        self.assertIn("note", res)

    def test_grouped_write_is_one_undo(self):
        fb = Ungrouped(grouped=True)
        s = Session(fb)
        s.verified_write("board", VIAS, ok, schematic=False)
        self.assertEqual(s.undo_call("board"), {"undo_steps": 1})
        self.assertEqual(fb.undos(), 1)


if __name__ == "__main__":
    unittest.main()
