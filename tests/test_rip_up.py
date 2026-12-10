"""rip_up(nets): Fusion 2707.1.23 ignores RIPUP 'NET' but honours RIPUP ! 'NET' (all except)."""
import json
import os
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from fusion_mcp import server as S
from mcp.server.mcpserver.exceptions import ToolError

from fusion_mcp.session import Session

BOARD = """<eagle><drawing><board><plain/><libraries/><designrules name="t"/><elements/><signals>
<signal name="A"><via x="30" y="30" extent="1-16" drill="0.35"/><via x="40" y="35" extent="1-16" drill="0.35"/>
<wire x1="30" y1="30" x2="35" y2="30" width="0.25" layer="16"/><wire x1="35" y1="30" x2="40" y2="35" width="0.25" layer="16"/></signal>
<signal name="B"><via x="30" y="45" extent="1-16" drill="0.35"/><via x="40" y="45" extent="1-16" drill="0.35"/>
<wire x1="30" y1="45" x2="40" y2="45" width="0.25" layer="1"/></signal>
<signal name="GND"><polygon width="0.25" layer="1"><vertex x="0" y="0"/><vertex x="10" y="0"/><vertex x="10" y="10"/></polygon></signal>
<signal name="EMPTY"></signal>
</signals></board></drawing></eagle>"""


class Fake2707:
    """RIPUP as Fusion 2707.1.23 runs it: named nets are ignored, the exclusion form and a bare
    RIPUP work. `named_works` emulates older builds where RIPUP 'NET' works."""
    def __init__(self, named_works=False, also=None):
        self.xml = BOARD.encode()
        self.undo, self.ran = [], []
        self.named_works, self.also = named_works, also
        self.dir = tempfile.mkdtemp()

    def call(self, op, args=None, timeout=60, answers=None, forms=None):
        if op in ("activate", "errors"):
            return {"errors": []}
        if op == "context":
            return {"active_document": {"name": "t", "kind": "board"}}
        if op == "export":
            path = os.path.join(self.dir, f"b{len(self.ran)}.brd")
            with open(path, "wb") as f:
                f.write(self.xml)
            return {"path": path}
        if op == "run":
            cmds = args["commands"]
            self.ran.append(cmds)
            if "UNDO;" in cmds:
                self.xml = self.undo.pop()
                return {"raw": ""}
            if "DRC;" in cmds:
                return {"raw": ""}
            self.undo.append(self.xml)
            m = re.search(r"RIPUP\s*(!?)\s*([^;]*);", cmds)
            names = re.findall(r"'([^']+)'", m.group(2))
            root = ET.fromstring(self.xml)
            for sig in root.iter("signal"):
                n = sig.get("name")
                if m.group(1):
                    rip = n not in names
                elif names:
                    rip = self.named_works and n in names
                else:
                    rip = True
                if rip or n == self.also:
                    for w in list(sig.findall("wire")) + list(sig.findall("via")):
                        sig.remove(w)
            self.xml = ET.tostring(root)
            return {"raw": "", "batch": {"success": True}}
        raise AssertionError(op)


class RipUpTest(unittest.TestCase):
    def run_tool(self, fake, **kw):
        with mock.patch.object(S, "session", Session(fake)):
            out = S.rip_up(**kw)
        return json.loads(out[-1]) if isinstance(out, list) else out

    def test_named_net_uses_exclusion_and_leaves_others(self):
        fake = Fake2707()
        res = self.run_tool(fake, nets=["A"])
        self.assertTrue(res["ok"])
        sent = [c for c in fake.ran if "RIPUP" in c]
        self.assertEqual(len(sent), 1)
        self.assertIn("RIPUP ! 'B' 'GND';", sent[0])     # EMPTY has no copper: not listed
        root = ET.fromstring(fake.xml)
        sig = {s.get("name"): s for s in root.iter("signal")}
        self.assertEqual(len(sig["A"]), 0)
        self.assertEqual(len(sig["B"].findall("wire")), 1)
        self.assertEqual(len(sig["B"].findall("via")), 2)

    def test_works_where_named_form_works_too(self):
        fake = Fake2707(named_works=True)
        self.assertTrue(self.run_tool(fake, nets=["A", "B"])["ok"])

    def test_all_copper_nets_named_is_plain_ripup(self):
        fake = Fake2707()
        with mock.patch.object(S, "session", Session(fake)):
            cmd = S._ripup_command(S._snap(schematic=False).board(), ["A", "B", "GND"])
        self.assertEqual(cmd, "RIPUP;")

    def test_no_nets_is_plain_ripup(self):
        fake = Fake2707()
        with mock.patch.object(S, "session", Session(fake)):
            self.assertEqual(S._ripup_command(S._snap(schematic=False).board(), None), "RIPUP;")

    def test_unknown_net_is_refused(self):
        fake = Fake2707()
        with self.assertRaises(ToolError):
            self.run_tool(fake, nets=["NOPE"])
        self.assertFalse([c for c in fake.ran if "RIPUP" in c])

    def test_other_net_changed_is_undone(self):
        fake = Fake2707(also="B")
        with self.assertRaises(ToolError) as cm:
            self.run_tool(fake, nets=["A"])
        self.assertIn("also changed", str(cm.exception))
        self.assertEqual(fake.xml, BOARD.encode())


if __name__ == "__main__":
    unittest.main()
