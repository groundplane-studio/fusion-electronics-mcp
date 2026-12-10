"""Design session: exports as the source of truth, and verified writes.

Every write follows: build commands -> run in Fusion -> export -> parse ->
verify the intended change (and nothing else unexpected) -> on mismatch run
UNDO and raise with what was observed. The bridge's command return value is
always empty in Fusion, so read-back is the only success signal.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from typing import Callable

from fusion_offline import design as D
from fusion_offline import drc as DRC
from fusion_offline import eagle

from .bridge import Bridge, BridgeOpError, BridgeUnavailable, describe
from .fusion_lock import FusionBusy


class WriteFailed(Exception):
    pass


@dataclass
class Snapshot:
    board_xml: bytes | None = None
    sch_xml: bytes | None = None

    def board(self) -> D.BoardDesign:
        return D.parse_board_design(D.read_xml(self.board_xml))

    def fab(self) -> eagle.Board:
        return eagle.parse_board(self.board_xml)

    def schematic(self) -> D.SchematicDesign:
        return D.parse_schematic_design(D.read_xml(self.sch_xml))

    def same_as(self, other: Snapshot) -> bool:
        return self.board_xml == other.board_xml and self.sch_xml == other.sch_xml


@dataclass
class _Written:
    """A write that took several undo steps (no undo grouping in this Fusion build)."""
    editor: str
    before: Snapshot
    after: Snapshot
    board: bool
    schematic: bool
    max_undos: int
    # state the exports do not show (autoroute's settings, whose AUTO LOAD is an undo step that
    # changes nothing in them): undo_call stops only once the design matches AND this says so
    settled: Callable[[], bool] | None = None


_NOT_UNDO_STEPS = {"GRID", "SET", "DISPLAY"}


def undo_steps(commands: str) -> int:
    """Upper bound on the undo steps an ungrouped write takes: one per command that edits.
    Verified on Fusion 2707.1.23: GRID changes are not undo steps, each VIA in a call is."""
    n = sum(1 for c in commands.split(";")
            if c.strip() and c.split(None, 1)[0].upper() not in _NOT_UNDO_STEPS)
    return max(1, n)


class Session:
    def __init__(self, bridge: Bridge | None = None):
        self.bridge = bridge or Bridge()
        self._drc_cache: tuple[int, list] | None = None     # (hash of the board export, its DRC errors)
        self.last_drc: dict | None = None
        # recent writes, newest last: None for a grouped write (one UNDO reverts it), else what
        # undo_call needs to revert an ungrouped one as a whole
        self._writes: list[_Written | None] = []

    # -- primitives ----------------------------------------------------------
    def context(self) -> dict:
        return self.bridge.call("context")

    def activate(self, kind: str) -> dict:
        return self.bridge.call("activate", {"kind": kind})

    def export(self, kind: str) -> bytes:
        res = self.bridge.call("export", {"kind": kind}, timeout=120)
        path = res["path"]
        try:
            with open(path, "rb") as f:
                return f.read()
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)

    def snapshot(self, board: bool = True, schematic: bool = True) -> Snapshot:
        snap = Snapshot()
        if board:
            try:
                snap.board_xml = self.export("board")
            except BridgeOpError as ex:
                if ex.code != "not_linked":
                    raise
        if schematic:
            try:
                snap.sch_xml = self.export("schematic")
            except BridgeOpError as ex:
                if ex.code != "not_linked":
                    raise
        return snap

    def active_design(self) -> str | None:
        return ((self.context() or {}).get("active_document") or {}).get("name")

    def require_design(self, design: str | None) -> str | None:
        """Fusion's active design name; WriteFailed if `design` is given and is not it.
        Another session (or the person) can switch Fusion to another design between calls,
        and part names like R1 exist on most boards, so a write must name its target."""
        name = self.active_design()
        if design and (name or "").strip().casefold() != design.strip().casefold():
            raise WriteFailed(f"Fusion's active design is {name!r}, not {design!r}: nothing was written. "
                              "Switch Fusion back to that design (or check which design you meant) and run "
                              "the call again.")
        return name

    def errors(self, kind: str) -> dict:
        return self.bridge.call("errors", {"kind": kind})

    def drc_errors(self, restore_editor: bool = True) -> list[dict]:
        """Run Fusion's DRC on the board and return its errors (DRC is never grouped into an undo
        step; its window is not a question, so dialogs are not treated as failures). DRC needs the
        board editor: with restore_editor, the schematic editor is brought back if it was active.
        The run and the read of its errors hold the shared lock together."""
        lock = getattr(self.bridge, "lock", None)
        with (lock.hold("drc") if lock else contextlib.nullcontext()):
            prev = (self.context() or {}).get("active_editor") if restore_editor else None
            self.run("DRC;", "board", check_dialogs=False)
            errs = self.errors("board").get("errors", [])
            if prev == "schematic":
                with contextlib.suppress(BridgeOpError):
                    self.activate(prev)
            return errs

    @staticmethod
    def with_grid(commands: str) -> str:
        """Run commands on a 0.0001 mm grid and restore the user's grid after.
        Verified on 2705.1.15: MOVE snaps relative to the part's current
        (possibly off-grid) position, so a coarse grid moves parts to the wrong
        spot; and a bare GRID MM would permanently change the user's grid.
        GRID LAST restores the exact previous setting (unit, distance, alt)."""
        body = re.sub(r"(?<![A-Za-z])GRID\s+MM(?:\s+[\d.]+)?\s*;", "", commands, flags=re.I)
        body = re.sub(r"\s+", " ", body).strip()
        if re.fullmatch(r"(?:\s*(UNDO|REDO)\s*;)+\s*", body, re.I):
            return body
        return f"GRID MM 0.0001; {body} GRID LAST;"

    def run(self, commands: str, editor: str, answers: list[tuple[str, str]] | None = None,
            forms: list[dict] | None = None, timeout: float = 60.0, check_dialogs: bool = True) -> dict:
        commands = self.with_grid(commands)
        self.activate(editor)
        res = self.bridge.call("run", {"commands": commands, "editor": editor}, answers=answers, forms=forms,
                               timeout=timeout)
        # a question nobody expected got the watchdog's safe answer (No / Cancel): the command most
        # likely did not do what was meant, so say so instead of carrying on (a "different version
        # of device set ... update?" answered No silently blocked a library update, 2026-10-04)
        unexpected = [d for d in (res or {}).get("dialogs") or [] if not d.get("expected")]
        if unexpected and check_dialogs:
            raise WriteFailed("Fusion asked something this call did not expect and it got the safe answer: "
                              + "; ".join(describe(d) for d in unexpected)
                              + f". Check the design; commands sent: {commands}")
        return res

    def run_script(self, script: str, editor: str) -> dict:
        return self.bridge.call("run_script", {"script": script, "editor": editor}, timeout=180)

    def undo(self, editor: str) -> None:
        """One UNDO step. To revert a whole tool call, use undo_call."""
        self.run("UNDO;", editor)

    def _rollback(self, editor: str, before: Snapshot, board: bool, schematic: bool,
                  max_undos: int, settled: Callable[[], bool] | None = None) -> tuple[Snapshot, int]:
        """UNDO until the design matches `before` (and settled(), when given), at most max_undos
        times. Stops as soon as it does, so it never reverts work done before `before` was taken."""
        restored, n = None, 0
        while n < max(1, max_undos):
            self.undo(editor)
            n += 1
            restored = self.snapshot(board, schematic)
            if restored.same_as(before) and (settled is None or settled()):
                break
        return restored, n

    def undo_call(self, editor: str) -> dict:
        """Revert the last write as a whole. Where Fusion groups a write into one undo step this
        is one UNDO. Where it cannot (Fusion 2707.1.23 has no beginDesignChange), each command
        was its own step: UNDO until the design is as it was before that write, provided nothing
        else changed it since; otherwise a single UNDO, as there is no telling how many steps."""
        rec = self._writes.pop() if self._writes else None
        if rec is None or rec.editor != editor:
            if rec is not None:
                self._writes.clear()
            self.undo(editor)
            return {"undo_steps": 1}
        now = self.snapshot(rec.board, rec.schematic)
        if not now.same_as(rec.after):
            self._writes.clear()
            self.undo(editor)
            return {"undo_steps": 1, "note": "the design changed after the last write, so only one "
                                             "undo step was taken; check the result"}
        restored, n = self._rollback(editor, rec.before, rec.board, rec.schematic, rec.max_undos, rec.settled)
        self._drc_cache = None
        out = {"undo_steps": n}
        if not restored.same_as(rec.before):
            out["note"] = "the design does not exactly match its state before the last write; check it"
        return out

    def record_write(self, editor: str, before: Snapshot, after: Snapshot, max_undos: int,
                     settled: Callable[[], bool] | None = None,
                     board: bool = True, schematic: bool = False) -> None:
        """Note a write made outside verified_write that may have taken up to `max_undos` undo
        steps, some invisible in the exports; settled() tells when those are reverted too (see
        _Written.settled). undo_call then reverts it as a whole."""
        if max_undos <= 0:
            return
        self._writes.append(None if max_undos == 1 and settled is None else
                            _Written(editor, before, after, board, schematic, max_undos, settled))
        del self._writes[:-10]
        self._drc_cache = None

    # -- verified write ------------------------------------------------------
    def verified_write(self, editor: str, commands: str,
                       verify: Callable[[Snapshot, Snapshot], tuple[bool, str]],
                       board: bool = True, schematic: bool = True,
                       answers: list[tuple[str, str]] | None = None,
                       forms: list[dict] | None = None, timeout: float = 60.0,
                       design: str | None = None) -> tuple[Snapshot, str]:
        """Run `commands` in `editor` (the add-in groups them into ONE undo
        step), then check verify(before, after). Returns (after, detail).

        design: refuse unless this is Fusion's active design, checked after the
        "before" export and immediately before anything is sent.
        On failure the change is undone, but only if the design actually
        changed: an UNDO after a no-op would revert the previous tool call.
        Dialogs Fusion raised (and how they were answered) are included in
        the error so the agent learns why.
        The whole sequence (export, write, read-back, undo) holds the lock all
        server processes share, so another session cannot act on Fusion in between."""
        lock = getattr(self.bridge, "lock", None)
        try:
            with (lock.hold("write") if lock else contextlib.nullcontext()):
                return self._verified_write(editor, commands, verify, board, schematic, answers, forms,
                                            timeout, design)
        except FusionBusy as ex:
            raise WriteFailed(f"{ex} Nothing was written.") from None

    def _verified_write(self, editor, commands, verify, board, schematic, answers, forms, timeout, design):
        before = self.snapshot(board, schematic)
        if design:
            self.require_design(design)
        # DRC before and after (bridge.drc_after_writes): the reply says what the write broke. Only
        # for board-editor writes: DRC runs in the board editor, so a schematic write would end in it
        drc_before, drc_note = None, ""
        if (editor == "board" and board and before.board_xml is not None
                and getattr(self.bridge, "drc_after_writes", False)):
            h = hash(before.board_xml)
            try:
                if self._drc_cache and self._drc_cache[0] == h:
                    drc_before = self._drc_cache[1]
                else:
                    drc_before = self.drc_errors(restore_editor=False)
                    self._drc_cache = (h, drc_before)
            except BridgeUnavailable as ex:                 # Fusion busy or gone: do not send the write
                raise BridgeUnavailable(f"{ex} (while running DRC before the write; nothing was written)") from None
            except Exception as ex:                         # a DRC problem of its own never blocks a write
                drc_note = f"; DRC not run ({ex})"
            if design:
                self.require_design(design)                   # DRC took a moment: check again
        pre, commands, post = split_settings(commands)
        if pre:                                   # editor settings (e.g. SET WIRE_BEND) cannot be grouped:
            self.run(pre, editor, timeout=30)     # sent on their own, so the write stays ONE undo step
        try:
            # verified_write reports and undoes on unexpected dialogs itself
            res = self.run(commands, editor, answers=answers, forms=forms, timeout=timeout, check_dialogs=False) or {}
        finally:
            if post:
                self.run(post, editor, timeout=30)
        shown = list(res.get("dialogs", []))
        messages = list(res.get("messages", []))
        after = self.snapshot(board, schematic)
        ok, detail = verify(before, after)
        batch = res.get("batch") or {}
        if batch and not batch.get("success", True):
            # executeCommands stopped at a failed command: the rest of the write never ran
            f = batch.get("failed") or {}
            why = "; ".join(f.get("messages") or []) or "no reason given"
            ok, detail = False, f"Fusion rejected {f.get('command', 'a command')!r} ({why}); {detail}"
        unexpected = [d for d in shown if not d.get("expected")]
        note = ("; Fusion showed " + "; ".join(describe(d) for d in shown)) if shown else ""
        if messages:
            note += "; Fusion said: " + " | ".join(messages)
        after_drc = None
        if ok and not unexpected and drc_before is not None:
            try:
                errs = self.drc_errors(restore_editor=False)
                # an existing error without a signature moves with the part it is on: pair those up
                # (same type, layer) instead of counting them as new
                d = DRC.diff(drc_before, errs, pair_moved=True)
                after_drc = errs
                self.last_drc = d
                drc_note = "; " + DRC.line(d)
                if d["new_copper"] and getattr(self.bridge, "undo_on_new_drc", False):
                    ok, detail = False, f"{detail}; the write added {d['new_copper']} copper DRC error(s) ({DRC.line(d)})"
            except Exception as ex:
                drc_note = f"; DRC not run after the write ({ex})"
        # an add-in older than this flag always grouped; without grouping each command is a step
        max_undos = 1 if res.get("grouped", True) else undo_steps(commands)
        if ok and not unexpected:
            if after_drc is not None and after.board_xml is not None:
                self._drc_cache = (hash(after.board_xml), after_drc)
            elif after.board_xml != before.board_xml:
                self._drc_cache = None
            if not after.same_as(before):
                self._writes.append(None if max_undos == 1 else
                                    _Written(editor, before, after, board, schematic, max_undos))
                del self._writes[:-10]
            return after, detail + drc_note + note
        changed = after.board_xml != before.board_xml or after.sch_xml != before.sch_xml
        if changed:
            restored, _ = self._rollback(editor, before, board, schematic, max_undos)
            clean = restored.same_as(before)
            if restored.board_xml != before.board_xml:
                self._drc_cache = None          # the board is not as it was: its DRC must run again
            how = "The change was undone" + ("" if clean else
                  " (warning: the design does not exactly match its state before this call; check it)")
        else:
            how = "Nothing was changed"         # the board is unchanged, so its cached DRC still holds
        reason = detail if not ok else "an unexpected dialog appeared"
        raise WriteFailed(f"{reason}{note}. {how}. Commands sent: {commands}")


def split_settings(commands: str) -> tuple[str, str, str]:
    """(leading SETs, the rest, trailing SETs). The add-in cannot group a write containing
    SET into one undo step (SET is in its NO_GROUP list), and a SET in the middle of a write
    then left a multi-step write that one UNDO only partly reverted. Leading
    and trailing SETs are pulled out; a SET in the middle is moved to the front, as these are
    editor settings (wire bend) meant for the whole write."""
    parts = [c.strip() for c in commands.split(";") if c.strip()]
    is_set = lambda c: c.split(None, 1)[0].upper() == "SET"
    body = [c for c in parts if not is_set(c)]
    sets = [c for c in parts if is_set(c)]
    if not sets:
        return "", commands, ""
    pre, post, seen = [], [], set()
    for c in sets:                    # first value of a setting applies to the write, a later one restores it
        key = " ".join(c.split()[:2]).upper()
        (post if key in seen else pre).append(c)
        seen.add(key)
    j = lambda xs: " ".join(c + ";" for c in xs)
    return j(pre), j(body), j(post)

