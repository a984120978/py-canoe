"""
DBC comparison utility — compare two CAN database files and report signal-level differences.

Usage:
    from py_canoe.core.database_utils.dbc_compare import compare_dbc_files

    result = compare_dbc_files("path/to/file1.dbc", "path/to/file2.dbc")
    print(result.text_report)

Or via CLI:
    python -m py_canoe.core.database_utils.dbc_compare file1.dbc file2.dbc
"""

from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Tuple
from py_canoe.helpers.common import logger

try:
    import canmatrix.formats
    CANMATRIX_AVAILABLE = True
except ImportError:
    CANMATRIX_AVAILABLE = False


# ── data structures ──────────────────────────────────────────────────────────

@dataclass
class SignalInfo:
    """Key attributes of a CAN signal that we compare."""
    name: str
    start_bit: int
    size: int
    is_signed: bool
    is_little_endian: bool
    factor: float
    offset: float
    min: float
    max: float
    unit: str
    comment: str = ""
    value_table: Dict[int, str] = field(default_factory=dict)

    def diff_attrs(self, other: "SignalInfo") -> List[str]:
        """Return human-readable descriptions of differing attributes."""
        diffs = []
        checks = [
            ("start bit", self.start_bit, other.start_bit),
            ("size (bits)", self.size, other.size),
            ("byte order", "Intel" if self.is_little_endian else "Motorola",
             "Intel" if other.is_little_endian else "Motorola"),
            ("signed", self.is_signed, other.is_signed),
            ("factor", self.factor, other.factor),
            ("offset", self.offset, other.offset),
            ("min", self.min, other.min),
            ("max", self.max, other.max),
            ("unit", repr(self.unit), repr(other.unit)),
            ("comment", repr(self.comment), repr(other.comment)),
        ]
        for label, a, b in checks:
            if a != b:
                diffs.append(f"      {label}: {a} -> {b}")
        # value table
        vt_keys = set(self.value_table) | set(other.value_table)
        vt_diff = [k for k in vt_keys if self.value_table.get(k) != other.value_table.get(k)]
        if vt_diff:
            diffs.append(f"      value_table differs on keys: {vt_diff}")
        return diffs


@dataclass
class FrameInfo:
    """Key attributes of a CAN frame / message."""
    arbitration_id: int
    name: str
    size: int
    transmitter: str = ""
    signals: Dict[str, SignalInfo] = field(default_factory=dict)


@dataclass
class EcuInfo:
    """ECU / node information."""
    name: str
    comment: str = ""


@dataclass
class DatabaseContent:
    """Parsed content of one DBC file."""
    filename: str
    ecus: Dict[str, EcuInfo] = field(default_factory=dict)
    frames: Dict[int, FrameInfo] = field(default_factory=dict)       # keyed by arbitration_id
    frames_by_name: Dict[str, FrameInfo] = field(default_factory=dict)


@dataclass
class DiffEntry:
    """One item in the comparison result."""
    kind: str                   # "frame_only_in_a", "frame_only_in_b", "frame_diff",
                                # "signal_only_in_a", "signal_only_in_b", "signal_diff"
    frame_id: Optional[int] = None
    frame_name: str = ""
    signal_name: str = ""
    details: List[str] = field(default_factory=list)


@dataclass
class CompareResult:
    """Complete comparison result."""
    a: str
    b: str
    summary: Dict = field(default_factory=dict)
    entries: List[DiffEntry] = field(default_factory=list)

    @property
    def text_report(self) -> str:
        """Format the result as a human-readable text report."""
        lines = []
        sep = "=" * 72
        lines.append(sep)
        lines.append(f"  DBC Compare: {self.a}  vs  {self.b}")
        lines.append(sep)
        lines.append("")

        # summary
        s = self.summary
        lines.append(f"  Frames:  {s.get('a_only', 0)} only in A  |  {s.get('b_only', 0)} only in B  |  {s.get('common', 0)} common")
        sig_a = s.get('signals_a_only', 0)
        sig_b = s.get('signals_b_only', 0)
        sig_d = s.get('signals_diff', 0)
        lines.append(f"  Signals: {sig_a} only in A  |  {sig_b} only in B  |  {sig_d} differ")
        lines.append("")

        if not self.entries:
            lines.append("  ✅  No differences found — the two DBC files are identical.")
            lines.append("")
            return "\n".join(lines)

        # group entries by frame
        frame_entries: Dict[str, List[DiffEntry]] = {}
        for e in self.entries:
            key = f"{e.frame_name} (0x{e.frame_id:03X})" if e.frame_id is not None else e.frame_name
            frame_entries.setdefault(key, []).append(e)

        for frame_key in sorted(frame_entries.keys()):
            entries = frame_entries[frame_key]
            lines.append(f"  ── {frame_key} ──")
            for e in entries:
                kind_tag = {
                    "frame_only_in_a": "[Only in A]",
                    "frame_only_in_b": "[Only in B]",
                    "frame_diff":     "[Frame attributes changed]",
                    "signal_only_in_a": "  [Signal only in A]",
                    "signal_only_in_b": "  [Signal only in B]",
                    "signal_diff":     "  [Signal changed]",
                }.get(e.kind, f"[{e.kind}]")
                if e.signal_name:
                    lines.append(f"    {kind_tag} {e.signal_name}")
                else:
                    lines.append(f"  {kind_tag}")
                for d in e.details:
                    lines.append(d)
            lines.append("")

        return "\n".join(lines)


# ── DBC loading ──────────────────────────────────────────────────────────────

def _load_dbc(path: str) -> Optional[DatabaseContent]:
    """Load a DBC file and return a DatabaseContent object."""
    if not CANMATRIX_AVAILABLE:
        raise ImportError("canmatrix is required. Install with: pip install canmatrix")

    try:
        db = canmatrix.formats.loadp(path)
    except Exception as e:
        logger.error(f"Failed to load {path}: {e}")
        return None

    content = DatabaseContent(filename=path)

    for network_name, net in db.items():
        # ECUs
        for ecu in net.ecus:
            info = EcuInfo(name=ecu.name)
            if hasattr(ecu, "comment") and ecu.comment:
                info.comment = str(ecu.comment)
            content.ecus[ecu.name] = info

        # Frames
        for frame in net.frames:
            frame_id = frame.arbitration_id.id
            fi = FrameInfo(
                arbitration_id=frame_id,
                name=frame.name,
                size=frame.size,
            )
            if hasattr(frame, "transmitter") and frame.transmitter:
                fi.transmitter = frame.transmitter

            for sig in frame.signals:
                vt = {}
                if hasattr(sig, "values") and sig.values:
                    vt = {int(k): v for k, v in sig.values.items()}
                si = SignalInfo(
                    name=sig.name,
                    start_bit=sig.start_bit,
                    size=sig.size,
                    is_signed=sig.is_signed if hasattr(sig, "is_signed") else False,
                    is_little_endian=sig.is_little_endian if hasattr(sig, "is_little_endian") else True,
                    factor=sig.factor if hasattr(sig, "factor") else 1.0,
                    offset=sig.offset if hasattr(sig, "offset") else 0.0,
                    min=sig.min if hasattr(sig, "min") else 0.0,
                    max=sig.max if hasattr(sig, "max") else 0.0,
                    unit=sig.unit if hasattr(sig, "unit") else "",
                    comment=str(sig.comment) if hasattr(sig, "comment") and sig.comment else "",
                    value_table=vt,
                )
                fi.signals[sig.name] = si

            content.frames[frame_id] = fi
            content.frames_by_name[frame.name] = fi

    return content


# ── comparison logic ─────────────────────────────────────────────────────────

def compare_dbc_files(path_a: str, path_b: str) -> CompareResult:
    """
    Compare two DBC files and return a structured CompareResult.

    Args:
        path_a: Path to the first DBC file (baseline).
        path_b: Path to the second DBC file (target).

    Returns:
        CompareResult with summary, entries, and a text_report property.
    """
    result = CompareResult(a=path_a, b=path_b)

    db_a = _load_dbc(path_a)
    db_b = _load_dbc(path_b)

    if db_a is None:
        result.entries.append(DiffEntry(kind="error", frame_name=f"Failed to load A: {path_a}"))
        return result
    if db_b is None:
        result.entries.append(DiffEntry(kind="error", frame_name=f"Failed to load B: {path_b}"))
        return result

    ids_a = set(db_a.frames.keys())
    ids_b = set(db_b.frames.keys())

    only_a = ids_a - ids_b
    only_b = ids_b - ids_a
    common = ids_a & ids_b

    sig_a_only_count = 0
    sig_b_only_count = 0
    sig_diff_count = 0

    # frames only in A
    for fid in sorted(only_a):
        f = db_a.frames[fid]
        entry = DiffEntry(kind="frame_only_in_a", frame_id=fid, frame_name=f.name)
        entry.details.append(f"    ID=0x{fid:03X}  Size={f.size}")
        for sname, s in f.signals.items():
            entry.details.append(f"      {sname}: start={s.start_bit} size={s.size}")
        result.entries.append(entry)

    # frames only in B
    for fid in sorted(only_b):
        f = db_b.frames[fid]
        entry = DiffEntry(kind="frame_only_in_b", frame_id=fid, frame_name=f.name)
        entry.details.append(f"    ID=0x{fid:03X}  Size={f.size}")
        for sname, s in f.signals.items():
            entry.details.append(f"      {sname}: start={s.start_bit} size={s.size}")
        result.entries.append(entry)

    # common frames — compare
    for fid in sorted(common):
        fa = db_a.frames[fid]
        fb = db_b.frames[fid]

        # frame-level attributes
        frame_diffs = []
        if fa.name != fb.name:
            frame_diffs.append(f"    name: {fa.name} → {fb.name}")
        if fa.size != fb.size:
            frame_diffs.append(f"    size: {fa.size} → {fb.size}")

        sigs_a = set(fa.signals.keys())
        sigs_b = set(fb.signals.keys())
        sig_only_a = sigs_a - sigs_b
        sig_only_b = sigs_b - sigs_a
        sig_common = sigs_a & sigs_b

        if not frame_diffs and not sig_only_a and not sig_only_b and not sig_common:
            continue  # no signals in common — skip

        # If there are any changes, emit a frame_diff or signal diffs
        has_any_change = bool(frame_diffs) or bool(sig_only_a) or bool(sig_only_b)

        for sname in sorted(sig_only_a):
            s = fa.signals[sname]
            entry = DiffEntry(kind="signal_only_in_a", frame_id=fid, frame_name=fa.name, signal_name=sname)
            entry.details.append(f"      start={s.start_bit} size={s.size} factor={s.factor} offset={s.offset}")
            result.entries.append(entry)
            sig_a_only_count += 1
            has_any_change = True

        for sname in sorted(sig_only_b):
            s = fb.signals[sname]
            entry = DiffEntry(kind="signal_only_in_b", frame_id=fid, frame_name=fb.name, signal_name=sname)
            entry.details.append(f"      start={s.start_bit} size={s.size} factor={s.factor} offset={s.offset}")
            result.entries.append(entry)
            sig_b_only_count += 1
            has_any_change = True

        for sname in sorted(sig_common):
            sa = fa.signals[sname]
            sb = fb.signals[sname]
            diffs = sa.diff_attrs(sb)
            if diffs:
                entry = DiffEntry(kind="signal_diff", frame_id=fid, frame_name=fa.name, signal_name=sname)
                entry.details = diffs
                result.entries.append(entry)
                sig_diff_count += 1
                has_any_change = True

        if frame_diffs:
            entry = DiffEntry(kind="frame_diff", frame_id=fid, frame_name=fa.name)
            entry.details = frame_diffs
            result.entries.append(entry)

    # summary
    result.summary = {
        "a_only": len(only_a),
        "b_only": len(only_b),
        "common": len(common),
        "signals_a_only": sig_a_only_count,
        "signals_b_only": sig_b_only_count,
        "signals_diff": sig_diff_count,
    }

    return result


# ── CLI entry point ──────────────────────────────────────────────────────────

def main():
    import sys
    if len(sys.argv) < 3:
        print("Usage: python -m py_canoe.core.database_utils.dbc_compare <file1.dbc> <file2.dbc>")
        sys.exit(1)

    result = compare_dbc_files(sys.argv[1], sys.argv[2])
    print(result.text_report)


if __name__ == "__main__":
    main()