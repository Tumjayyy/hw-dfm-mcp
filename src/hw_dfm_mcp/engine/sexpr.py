"""Pure-Python KiCad S-expression parser, serializer, and .kicad_pcb inspector/patcher.

Designed to stay resilient across KiCad 8, 9, and 10+ file format updates without
depending on third-party KiCad AST wrappers that lag behind new tokens.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class QuotedStr(str):
    """String subclass marking a double-quoted S-expression string literal."""


SExprAtom = str | QuotedStr
SExprNode = SExprAtom | list["SExprNode"]

_TOKEN_RE = re.compile(r'\s*(?:(\()|(\))|"((?:\\.|[^"\\])*)"|([^\s()"]+))')
_UNESCAPE_RE = re.compile(r"\\(.)")
_ESCAPE_MAP = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}


def _unescape(raw: str) -> str:
    if "\\" not in raw:
        return raw
    return _UNESCAPE_RE.sub(lambda m: _ESCAPE_MAP.get(m.group(1), m.group(1)), raw)


def parse_sexpr(text: str) -> SExprNode:
    """Parse a single top-level KiCad S-expression into nested Python lists (iterative)."""
    stack: list[list[SExprNode]] = []
    root: SExprNode | None = None
    pos = 0
    n = len(text)

    for m in _TOKEN_RE.finditer(text):
        if m.start() != pos:
            bad = text[pos : m.start()].strip()
            if bad:
                raise ValueError(f"Malformed token near index {pos}: {bad[:30]!r}")
        pos = m.end()

        g_open, g_close, g_str, g_atom = m.groups()
        if g_open is not None:
            new_list: list[SExprNode] = []
            if stack:
                stack[-1].append(new_list)
            else:
                if root is not None:
                    raise ValueError(f"Unexpected second top-level expression at index {m.start()}")
                root = new_list
            stack.append(new_list)
        elif g_close is not None:
            if not stack:
                raise ValueError(f"Unexpected ')' at index {m.start()}")
            stack.pop()
        elif g_str is not None:
            val: SExprAtom = QuotedStr(_unescape(g_str))
            if stack:
                stack[-1].append(val)
            else:
                root = val
        elif g_atom is not None:
            if stack:
                stack[-1].append(g_atom)
            else:
                root = g_atom

    trailing = text[pos:].strip()
    if trailing:
        raise ValueError(f"Unterminated string or trailing garbage near index {pos}: {trailing[:30]!r}")
    if stack:
        raise ValueError("Unclosed '(' in S-expression")
    if root is None:
        raise ValueError("Empty S-expression input")
    return root


def _escape_quoted(val: str) -> str:
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_atom(atom: SExprAtom) -> str:
    if isinstance(atom, QuotedStr):
        return _escape_quoted(str(atom))
    text = str(atom)
    if text == "" or any(c.isspace() or c in '()"\\' for c in text):
        return _escape_quoted(text)
    return text


def _is_leaf_list(node: list[SExprNode]) -> bool:
    return all(not isinstance(child, list) for child in node)


def dumps_sexpr(node: SExprNode, indent: int = 0) -> str:
    """Serialize an S-expression AST back into clean KiCad-compatible text."""
    if not isinstance(node, list):
        return _format_atom(node)
    if not node:
        return "()"
    if _is_leaf_list(node) and len(node) <= 10:
        return "(" + " ".join(_format_atom(x) for x in node) + ")"

    # Check if this is a compact inline-friendly node (like segment, via, stroke)
    head = node[0]
    if isinstance(head, str) and head in {"segment", "via", "arc", "gr_line", "gr_rect", "gr_circle"}:
        if all(not isinstance(x, list) or _is_leaf_list(x) for x in node):
            parts = [dumps_sexpr(x, 0) for x in node]
            inline = "(" + " ".join(parts) + ")"
            if len(inline) <= 140:
                return inline

    pad = "\t" * indent
    child_pad = "\t" * (indent + 1)
    lines: list[str] = [f"({_format_atom(head)}" if not isinstance(head, list) else f"({dumps_sexpr(head, indent + 1)}"]

    # Keep leading scalar arguments on the opening line (e.g. `(footprint "Resistor" (layer "F.Cu")`)
    idx = 1
    while idx < len(node) and not isinstance(node[idx], list):
        lines[0] += " " + _format_atom(node[idx])
        idx += 1

    for child in node[idx:]:
        rendered = dumps_sexpr(child, indent + 1)
        if "\n" in rendered:
            # First line already has no indent; subsequent lines already indented
            lines.append(f"{child_pad}{rendered}")
        else:
            lines.append(f"{child_pad}{rendered}")
    lines.append(f"{pad})")
    return "\n".join(lines)


def find_children(node: list[SExprNode], tag: str) -> list[list[SExprNode]]:
    """Return all direct child lists whose first element equals `tag`."""
    return [
        child
        for child in node[1:]
        if isinstance(child, list) and child and child[0] == tag
    ]


def find_first(node: list[SExprNode], tag: str) -> list[SExprNode] | None:
    """Return the first direct child list with head `tag`, or None."""
    for child in node[1:]:
        if isinstance(child, list) and child and child[0] == tag:
            return child
    return None


def _to_float(val: Any) -> float | None:
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


@dataclass
class SegmentInfo:
    start: tuple[float, float]
    end: tuple[float, float]
    width_mm: float
    layer: str
    net_id: int
    net_name: str


@dataclass
class ViaInfo:
    at: tuple[float, float]
    size_mm: float
    drill_mm: float
    layers: list[str]
    net_id: int
    net_name: str
    is_blind_or_micro: bool = False
    uuid: str = ""

    @property
    def annular_ring_mm(self) -> float:
        return max(0.0, (self.size_mm - self.drill_mm) / 2.0)


@dataclass
class ComponentRecord:
    reference: str
    value: str
    footprint: str
    side: str  # "top" or "bottom"
    x_mm: float
    y_mm: float
    rotation_deg: float
    mount_type: str  # "smd", "through_hole", "mixed", "virtual"
    pad_count: int
    min_pad_pitch_mm: float | None
    dnp: bool
    exclude_from_bom: bool
    part_number: str | None


@dataclass
class PCBGeometrySummary:
    copper_layers: list[str] = field(default_factory=list)
    nets: dict[int, str] = field(default_factory=dict)
    segments: list[SegmentInfo] = field(default_factory=list)
    arc_tracks: list[SegmentInfo] = field(default_factory=list)
    vias: list[ViaInfo] = field(default_factory=list)
    blind_or_micro_via_count: int = 0
    zone_count: int = 0
    footprint_count: int = 0
    pad_count: int = 0
    tht_pad_count: int = 0
    min_pad_drill_mm: float | None = None
    board_thickness_mm: float | None = None
    outline_bbox: tuple[float, float, float, float] | None = None  # min_x, min_y, max_x, max_y

    @property
    def all_tracks(self) -> list[SegmentInfo]:
        return [*self.segments, *self.arc_tracks]

    @property
    def width_mm(self) -> float:
        if not self.outline_bbox:
            return 0.0
        return round(self.outline_bbox[2] - self.outline_bbox[0], 3)

    @property
    def height_mm(self) -> float:
        if not self.outline_bbox:
            return 0.0
        return round(self.outline_bbox[3] - self.outline_bbox[1], 3)


def inspect_pcb(pcb_path: str | Path) -> PCBGeometrySummary:
    """Extract copper layers, nets, board outline, tracks, vias, and pads from a .kicad_pcb."""
    text = Path(pcb_path).read_text(encoding="utf-8")
    root = parse_sexpr(text)
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError(f"Not a valid kicad_pcb S-expression: {pcb_path}")

    summary = PCBGeometrySummary()

    # Board thickness from (general (thickness <mm>))
    general_node = find_first(root, "general")
    if general_node:
        thick_node = find_first(general_node, "thickness")
        if thick_node and len(thick_node) >= 2:
            summary.board_thickness_mm = _to_float(thick_node[1])

    # Copper layers
    layers_node = find_first(root, "layers")
    if layers_node:
        for layer_def in layers_node[1:]:
            if isinstance(layer_def, list) and len(layer_def) >= 3:
                layer_name = str(layer_def[1])
                layer_type = str(layer_def[2])
                if layer_name.endswith(".Cu") or layer_type in {"signal", "power", "mixed", "jumper"}:
                    if layer_name.endswith(".Cu"):
                        summary.copper_layers.append(layer_name)

    # Nets
    for net_node in find_children(root, "net"):
        if len(net_node) >= 3:
            net_id = _to_int(net_node[1])
            if net_id is not None:
                summary.nets[net_id] = str(net_node[2])

    # Segments (tracks)
    for seg in find_children(root, "segment"):
        start_n = find_first(seg, "start")
        end_n = find_first(seg, "end")
        width_n = find_first(seg, "width")
        layer_n = find_first(seg, "layer")
        net_n = find_first(seg, "net")
        if start_n and end_n and width_n and len(start_n) >= 3 and len(end_n) >= 3 and len(width_n) >= 2:
            sx, sy = _to_float(start_n[1]), _to_float(start_n[2])
            ex, ey = _to_float(end_n[1]), _to_float(end_n[2])
            w = _to_float(width_n[1])
            if sx is not None and sy is not None and ex is not None and ey is not None and w is not None:
                net_id = _to_int(net_n[1]) if (net_n and len(net_n) >= 2) else 0
                net_id = net_id or 0
                summary.segments.append(
                    SegmentInfo(
                        start=(sx, sy),
                        end=(ex, ey),
                        width_mm=w,
                        layer=str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else "F.Cu",
                        net_id=net_id,
                        net_name=summary.nets.get(net_id, ""),
                    )
                )

    # Curved arc tracks
    for arc in find_children(root, "arc"):
        start_n = find_first(arc, "start")
        end_n = find_first(arc, "end")
        width_n = find_first(arc, "width")
        layer_n = find_first(arc, "layer")
        net_n = find_first(arc, "net")
        if start_n and end_n and width_n and len(start_n) >= 3 and len(end_n) >= 3 and len(width_n) >= 2:
            sx, sy = _to_float(start_n[1]), _to_float(start_n[2])
            ex, ey = _to_float(end_n[1]), _to_float(end_n[2])
            w = _to_float(width_n[1])
            if sx is not None and sy is not None and ex is not None and ey is not None and w is not None:
                net_id = _to_int(net_n[1]) if (net_n and len(net_n) >= 2) else 0
                net_id = net_id or 0
                summary.arc_tracks.append(
                    SegmentInfo(
                        start=(sx, sy),
                        end=(ex, ey),
                        width_mm=w,
                        layer=str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else "F.Cu",
                        net_id=net_id,
                        net_name=summary.nets.get(net_id, ""),
                    )
                )

    # Copper zones
    summary.zone_count = len(find_children(root, "zone"))

    # Vias
    for via in find_children(root, "via"):
        at_n = find_first(via, "at")
        size_n = find_first(via, "size")
        drill_n = find_first(via, "drill")
        layers_n = find_first(via, "layers")
        net_n = find_first(via, "net")
        uuid_n = find_first(via, "uuid") or find_first(via, "tstamp")
        is_hdi = any(
            isinstance(tok, str) and tok in {"blind", "micro"}
            for tok in via[1:3]
        )
        if at_n and size_n and drill_n and len(at_n) >= 3 and len(size_n) >= 2 and len(drill_n) >= 2:
            vx, vy = _to_float(at_n[1]), _to_float(at_n[2])
            sz = _to_float(size_n[1])
            dr = _to_float(drill_n[1])
            if vx is not None and vy is not None and sz is not None and dr is not None:
                net_id = _to_int(net_n[1]) if (net_n and len(net_n) >= 2) else 0
                net_id = net_id or 0
                via_layers = [str(x) for x in layers_n[1:]] if layers_n else ["F.Cu", "B.Cu"]
                if is_hdi:
                    summary.blind_or_micro_via_count += 1
                summary.vias.append(
                    ViaInfo(
                        at=(vx, vy),
                        size_mm=sz,
                        drill_mm=dr,
                        layers=via_layers,
                        net_id=net_id,
                        net_name=summary.nets.get(net_id, ""),
                        is_blind_or_micro=is_hdi,
                        uuid=str(uuid_n[1]) if (uuid_n and len(uuid_n) >= 2) else "",
                    )
                )

    # Footprints (KiCad 6-10 `footprint` + KiCad 5 legacy `module`) and pads
    pad_drills: list[float] = []
    edge_points: list[tuple[float, float]] = []

    def _transform_fp_pt(
        lx: float, ly: float, fx: float, fy: float, angle_deg: float
    ) -> tuple[float, float]:
        if abs(angle_deg) < 1e-6:
            return fx + lx, fy + ly
        rad = math.radians(-angle_deg)
        c, s = math.cos(rad), math.sin(rad)
        return fx + lx * c - ly * s, fy + lx * s + ly * c

    footprints = [*find_children(root, "footprint"), *find_children(root, "module")]
    for fp in footprints:
        summary.footprint_count += 1
        fp_at = find_first(fp, "at")
        fx = _to_float(fp_at[1]) if (fp_at and len(fp_at) >= 3) else 0.0
        fy = _to_float(fp_at[2]) if (fp_at and len(fp_at) >= 3) else 0.0
        fa = _to_float(fp_at[3]) if (fp_at and len(fp_at) >= 4) else 0.0
        fx, fy, fa = fx or 0.0, fy or 0.0, fa or 0.0

        for pad in find_children(fp, "pad"):
            summary.pad_count += 1
            drill_n = find_first(pad, "drill")
            if drill_n and len(drill_n) >= 2:
                # Handle `(drill 0.8)` and `(drill oval 0.8 1.2)`
                candidate = drill_n[2] if str(drill_n[1]) == "oval" and len(drill_n) >= 3 else drill_n[1]
                d_val = _to_float(candidate)
                if d_val is not None and d_val > 0:
                    summary.tht_pad_count += 1
                    pad_drills.append(d_val)

        # Also extract any footprint-embedded Edge.Cuts graphics (e.g. HAT/Shield templates)
        for fp_tag in ("fp_line", "fp_rect", "fp_arc", "fp_circle", "fp_poly"):
            for item in find_children(fp, fp_tag):
                layer_n = find_first(item, "layer")
                if not layer_n or len(layer_n) < 2 or str(layer_n[1]) != "Edge.Cuts":
                    continue
                for pt_tag in ("start", "end", "mid"):
                    pt_n = find_first(item, pt_tag)
                    if pt_n and len(pt_n) >= 3:
                        px, py = _to_float(pt_n[1]), _to_float(pt_n[2])
                        if px is not None and py is not None:
                            edge_points.append(_transform_fp_pt(px, py, fx, fy, fa))
                if fp_tag == "fp_poly":
                    pts_n = find_first(item, "pts")
                    if pts_n:
                        for xy in find_children(pts_n, "xy"):
                            if len(xy) >= 3:
                                px, py = _to_float(xy[1]), _to_float(xy[2])
                                if px is not None and py is not None:
                                    edge_points.append(_transform_fp_pt(px, py, fx, fy, fa))

    if pad_drills:
        summary.min_pad_drill_mm = min(pad_drills)

    # Top-level Edge.Cuts bounding box
    for tag in ("gr_line", "gr_rect", "gr_arc", "gr_circle", "gr_poly"):
        for item in find_children(root, tag):
            layer_n = find_first(item, "layer")
            if not layer_n or len(layer_n) < 2 or str(layer_n[1]) != "Edge.Cuts":
                continue
            for pt_tag in ("start", "end", "mid"):
                pt_n = find_first(item, pt_tag)
                if pt_n and len(pt_n) >= 3:
                    px, py = _to_float(pt_n[1]), _to_float(pt_n[2])
                    if px is not None and py is not None:
                        edge_points.append((px, py))
            if tag == "gr_circle":
                center_n = find_first(item, "center")
                end_n = find_first(item, "end")
                if center_n and end_n and len(center_n) >= 3 and len(end_n) >= 3:
                    cx, cy = _to_float(center_n[1]), _to_float(center_n[2])
                    ex, ey = _to_float(end_n[1]), _to_float(end_n[2])
                    if cx is not None and cy is not None and ex is not None and ey is not None:
                        r = math.hypot(ex - cx, ey - cy)
                        edge_points.extend([(cx - r, cy - r), (cx + r, cy + r)])
            if tag == "gr_poly":
                pts_n = find_first(item, "pts")
                if pts_n:
                    for xy in find_children(pts_n, "xy"):
                        if len(xy) >= 3:
                            px, py = _to_float(xy[1]), _to_float(xy[2])
                            if px is not None and py is not None:
                                edge_points.append((px, py))

    if edge_points:
        xs = [p[0] for p in edge_points]
        ys = [p[1] for p in edge_points]
        summary.outline_bbox = (min(xs), min(ys), max(xs), max(ys))

    return summary


def patch_pcb_geometry(
    pcb_path: str | Path,
    *,
    min_track_width_mm: float | None = None,
    min_via_drill_mm: float | None = None,
    min_via_size_mm: float | None = None,
    min_pad_drill_mm: float | None = None,
    min_edge_clearance_mm: float | None = None,
    min_track_clearance_mm: float | None = None,
    target_board_thickness_mm: float | None = None,
    output_path: str | Path | None = None,
) -> list[str]:
    """Deterministically patch common DFM violations in a .kicad_pcb S-expression.

    Returns a human-readable list of applied patches.
    """
    src = Path(pcb_path)
    dst = Path(output_path) if output_path else src
    root = parse_sexpr(src.read_text(encoding="utf-8"))
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError(f"Invalid .kicad_pcb root in {src}")

    info = inspect_pcb(src)
    applied: list[str] = []

    # 1. Track width fixes (straight segments and curved arc tracks)
    if min_track_width_mm is not None:
        for tag in ("segment", "arc"):
            for seg in find_children(root, tag):
                w_node = find_first(seg, "width")
                if w_node and len(w_node) >= 2:
                    cur = _to_float(w_node[1])
                    if cur is not None and cur < min_track_width_mm:
                        w_node[1] = f"{min_track_width_mm:.3f}".rstrip("0").rstrip(".")
                        applied.append(f"Widened {tag} from {cur}mm to {min_track_width_mm}mm")

    # 2. Via drill & diameter fixes
    if min_via_drill_mm is not None or min_via_size_mm is not None:
        for via in find_children(root, "via"):
            d_node = find_first(via, "drill")
            s_node = find_first(via, "size")
            if d_node and len(d_node) >= 2 and min_via_drill_mm is not None:
                cur_d = _to_float(d_node[1])
                if cur_d is not None and cur_d < min_via_drill_mm:
                    d_node[1] = f"{min_via_drill_mm:.3f}".rstrip("0").rstrip(".")
                    applied.append(f"Increased via drill from {cur_d}mm to {min_via_drill_mm}mm")
            if s_node and len(s_node) >= 2 and min_via_size_mm is not None:
                cur_s = _to_float(s_node[1])
                if cur_s is not None and cur_s < min_via_size_mm:
                    s_node[1] = f"{min_via_size_mm:.3f}".rstrip("0").rstrip(".")
                    applied.append(f"Increased via diameter from {cur_s}mm to {min_via_size_mm}mm")

    def _fmt(val: float) -> str:
        return f"{val:.3f}".rstrip("0").rstrip(".")

    def _move_connected_vertex(
        layer_name: str,
        net_str: str,
        old_x: float,
        old_y: float,
        new_x: float,
        new_y: float,
    ) -> None:
        """Keep copper routing continuous by updating all segment endpoints sharing a moved vertex."""
        for seg in find_children(root, "segment"):
            l_n = find_first(seg, "layer")
            n_n = find_first(seg, "net")
            if not (l_n and n_n) or str(l_n[1]) != layer_name or str(n_n[1]) != net_str:
                continue
            for pt_tag in ("start", "end"):
                pt_n = find_first(seg, pt_tag)
                if pt_n and len(pt_n) >= 3:
                    px, py = _to_float(pt_n[1]), _to_float(pt_n[2])
                    if px is not None and py is not None and abs(px - old_x) < 1e-4 and abs(py - old_y) < 1e-4:
                        pt_n[1] = _fmt(new_x)
                        pt_n[2] = _fmt(new_y)

    # 3. Copper-to-Edge clearance fixes (pull tracks and vias safely inside Edge.Cuts)
    if min_edge_clearance_mm is not None and info.outline_bbox is not None:
        min_x, min_y, max_x, max_y = info.outline_bbox
        for seg in find_children(root, "segment"):
            w_node = find_first(seg, "width")
            l_node = find_first(seg, "layer")
            n_node = find_first(seg, "net")
            layer_name = str(l_node[1]) if (l_node and len(l_node) >= 2) else "F.Cu"
            net_str = str(n_node[1]) if (n_node and len(n_node) >= 2) else "0"
            w = _to_float(w_node[1]) if (w_node and len(w_node) >= 2) else 0.1
            half_w = (w or 0.1) / 2.0
            margin = min_edge_clearance_mm + half_w + 0.05
            for pt_tag in ("start", "end"):
                pt_node = find_first(seg, pt_tag)
                if pt_node and len(pt_node) >= 3:
                    x, y = _to_float(pt_node[1]), _to_float(pt_node[2])
                    if x is None or y is None:
                        continue
                    nx = min(max(x, min_x + margin), max_x - margin)
                    ny = min(max(y, min_y + margin), max_y - margin)
                    if abs(nx - x) > 1e-6 or abs(ny - y) > 1e-6:
                        _move_connected_vertex(layer_name, net_str, x, y, nx, ny)
                        applied.append(
                            f"Shifted connected segment vertex from ({x}, {y}) to ({nx:.3f}, {ny:.3f}) for edge clearance"
                        )
        for via in find_children(root, "via"):
            s_node = find_first(via, "size")
            s = _to_float(s_node[1]) if (s_node and len(s_node) >= 2) else 0.45
            margin = min_edge_clearance_mm + (s or 0.45) / 2.0 + 0.05
            at_node = find_first(via, "at")
            if at_node and len(at_node) >= 3:
                x, y = _to_float(at_node[1]), _to_float(at_node[2])
                if x is None or y is None:
                    continue
                nx = min(max(x, min_x + margin), max_x - margin)
                ny = min(max(y, min_y + margin), max_y - margin)
                if abs(nx - x) > 1e-6 or abs(ny - y) > 1e-6:
                    at_node[1] = _fmt(nx)
                    at_node[2] = _fmt(ny)
                    applied.append(
                        f"Shifted via from ({x}, {y}) to ({nx:.3f}, {ny:.3f}) for edge clearance"
                    )

    # 4. Parallel horizontal/vertical segment clearance fixes on same copper layer, different nets
    if min_track_clearance_mm is not None:
        segs = find_children(root, "segment")
        for i in range(len(segs)):
            for j in range(i + 1, len(segs)):
                s1, s2 = segs[i], segs[j]
                l1 = find_first(s1, "layer")
                l2 = find_first(s2, "layer")
                n1 = find_first(s1, "net")
                n2 = find_first(s2, "net")
                if not (l1 and l2 and n1 and n2):
                    continue
                if str(l1[1]) != str(l2[1]) or str(n1[1]) == str(n2[1]):
                    continue
                p1a, p1b = find_first(s1, "start"), find_first(s1, "end")
                p2a, p2b = find_first(s2, "start"), find_first(s2, "end")
                w1_n, w2_n = find_first(s1, "width"), find_first(s2, "width")
                if not (p1a and p1b and p2a and p2b and w1_n and w2_n):
                    continue
                x1a, y1a = _to_float(p1a[1]), _to_float(p1a[2])
                x1b, y1b = _to_float(p1b[1]), _to_float(p1b[2])
                x2a, y2a = _to_float(p2a[1]), _to_float(p2a[2])
                x2b, y2b = _to_float(p2b[1]), _to_float(p2b[2])
                w1, w2 = _to_float(w1_n[1]), _to_float(w2_n[1])
                if None in (x1a, y1a, x1b, y1b, x2a, y2a, x2b, y2b, w1, w2):
                    continue
                req_center_dist = (w1 + w2) / 2.0 + min_track_clearance_mm + 0.15
                # Horizontal parallel overlap check
                if abs(y1a - y1b) < 1e-4 and abs(y2a - y2b) < 1e-4:
                    x_overlap = min(max(x1a, x1b), max(x2a, x2b)) - max(min(x1a, x1b), min(x2a, x2b))
                    dy = abs(y2a - y1a)
                    if x_overlap > -req_center_dist and dy < req_center_dist:
                        direction = 1.0 if y2a >= y1a else -1.0
                        new_y = y1a + direction * req_center_dist
                        _move_connected_vertex(str(l2[1]), str(n2[1]), x2a, y2a, x2a, new_y)
                        _move_connected_vertex(str(l2[1]), str(n2[1]), x2b, y2b, x2b, new_y)
                        applied.append(
                            f"Separated parallel track on net {n2[1]} from y={y2a} to y={new_y:.3f}mm for clearance"
                        )

    # 5. Through-hole pad drill & outer pad size fixes
    if min_pad_drill_mm is not None:
        for fp in [*find_children(root, "footprint"), *find_children(root, "module")]:
            for pad in find_children(fp, "pad"):
                d_node = find_first(pad, "drill")
                if not d_node or len(d_node) < 2:
                    continue
                is_oval = str(d_node[1]) == "oval" and len(d_node) >= 3
                idx = 2 if is_oval else 1
                cur_d = _to_float(d_node[idx])
                if cur_d is not None and 0 < cur_d < min_pad_drill_mm:
                    d_node[idx] = _fmt(min_pad_drill_mm)
                    applied.append(f"Increased PTH pad drill from {cur_d}mm to {min_pad_drill_mm}mm")
                    s_node = find_first(pad, "size")
                    if s_node and len(s_node) >= 3:
                        sx, sy = _to_float(s_node[1]), _to_float(s_node[2])
                        min_pad_sz = round(min_pad_drill_mm + 0.30, 3)
                        if sx is not None and sx < min_pad_sz:
                            s_node[1] = _fmt(min_pad_sz)
                        if sy is not None and sy < min_pad_sz:
                            s_node[2] = _fmt(min_pad_sz)

    # 6. Standard board thickness normalization
    if target_board_thickness_mm is not None:
        gen_node = find_first(root, "general")
        if gen_node:
            t_node = find_first(gen_node, "thickness")
            if t_node and len(t_node) >= 2:
                cur_t = _to_float(t_node[1])
                if cur_t is not None and abs(cur_t - target_board_thickness_mm) > 0.10:
                    t_node[1] = _fmt(target_board_thickness_mm)
                    applied.append(
                        f"Normalized board thickness from {cur_t}mm to {target_board_thickness_mm}mm"
                    )

    dst.write_text(dumps_sexpr(root) + "\n", encoding="utf-8")
    return applied


_PART_NUM_KEYS = {
    "lcsc",
    "lcsc part",
    "lcsc part #",
    "lcsc_part",
    "jlc",
    "mpn",
    "mfr. part #",
    "mfr part #",
    "partnumber",
    "part_number",
}


def extract_components(pcb_path: str | Path) -> list[ComponentRecord]:
    """Extract component placement, BOM metadata, mount type, and pad pitch from a .kicad_pcb."""
    root = parse_sexpr(Path(pcb_path).read_text(encoding="utf-8"))
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError(f"Not a valid kicad_pcb S-expression: {pcb_path}")

    components: list[ComponentRecord] = []
    footprints = [*find_children(root, "footprint"), *find_children(root, "module")]

    for fp in footprints:
        fp_id = str(fp[1]) if len(fp) >= 2 and not isinstance(fp[1], list) else ""
        layer_n = find_first(fp, "layer")
        layer = str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else "F.Cu"
        side = "bottom" if layer.startswith("B.") else "top"

        at_n = find_first(fp, "at")
        x_mm = (_to_float(at_n[1]) if (at_n and len(at_n) >= 3) else 0.0) or 0.0
        y_mm = (_to_float(at_n[2]) if (at_n and len(at_n) >= 3) else 0.0) or 0.0
        rot = (_to_float(at_n[3]) if (at_n and len(at_n) >= 4) else 0.0) or 0.0

        # Attributes (KiCad 6-10 `(attr smd exclude_from_bom dnp)`)
        attr_n = find_first(fp, "attr")
        attr_tokens = {str(tok).lower() for tok in (attr_n[1:] if attr_n else []) if not isinstance(tok, list)}
        dnp = "dnp" in attr_tokens
        exclude_bom = "exclude_from_bom" in attr_tokens or "board_only" in attr_tokens

        # Properties (KiCad 6-10 `(property "Reference" "R1")` + KiCad 5 `(fp_text reference "R1")`)
        ref = ""
        val = ""
        part_num: str | None = None
        for prop in find_children(fp, "property"):
            if len(prop) >= 3 and not isinstance(prop[1], list) and not isinstance(prop[2], list):
                key = str(prop[1]).strip()
                pval = str(prop[2]).strip()
                key_low = key.lower()
                if key_low == "reference":
                    ref = pval
                elif key_low == "value":
                    val = pval
                elif key_low in _PART_NUM_KEYS and pval and not part_num:
                    part_num = pval
        for fp_txt in find_children(fp, "fp_text"):
            if len(fp_txt) >= 3 and not isinstance(fp_txt[1], list) and not isinstance(fp_txt[2], list):
                kind = str(fp_txt[1]).strip().lower()
                tval = str(fp_txt[2]).strip()
                if kind == "reference" and not ref:
                    ref = tval
                elif kind == "value" and not val:
                    val = tval

        # Pads -> determine mount_type and pairwise minimum pad pitch
        smd_pads = 0
        tht_pads = 0
        pad_coords: list[tuple[float, float]] = []
        for pad in find_children(fp, "pad"):
            if len(pad) >= 3 and not isinstance(pad[2], list):
                ptype = str(pad[2]).lower()
                if ptype == "smd":
                    smd_pads += 1
                elif ptype in {"thru_hole", "connect"}:
                    tht_pads += 1
            p_at = find_first(pad, "at")
            if p_at and len(p_at) >= 3:
                px, py = _to_float(p_at[1]), _to_float(p_at[2])
                if px is not None and py is not None:
                    pad_coords.append((px, py))

        if "virtual" in attr_tokens or (smd_pads == 0 and tht_pads == 0):
            mount_type = "virtual"
        elif smd_pads > 0 and tht_pads > 0:
            mount_type = "mixed"
        elif smd_pads > 0:
            mount_type = "smd"
        else:
            mount_type = "through_hole"

        min_pitch: float | None = None
        if 2 <= len(pad_coords) <= 256:
            best = float("inf")
            for i in range(len(pad_coords)):
                x1, y1 = pad_coords[i]
                for j in range(i + 1, len(pad_coords)):
                    d = math.hypot(pad_coords[j][0] - x1, pad_coords[j][1] - y1)
                    if 0.05 < d < best:
                        best = d
            if best < float("inf"):
                min_pitch = round(best, 4)

        components.append(
            ComponentRecord(
                reference=ref or f"UNKNOWN_{len(components) + 1}",
                value=val,
                footprint=fp_id,
                side=side,
                x_mm=round(x_mm, 4),
                y_mm=round(y_mm, 4),
                rotation_deg=round(rot % 360.0, 2),
                mount_type=mount_type,
                pad_count=len(pad_coords),
                min_pad_pitch_mm=min_pitch,
                dnp=dnp,
                exclude_from_bom=exclude_bom,
                part_number=part_num,
            )
        )

    return components


def separate_vias_in_pcb(
    pcb_path: str | Path,
    via_pairs: list[tuple[str, str, float]],
    *,
    margin_mm: float = 0.05,
    output_path: str | Path | None = None,
) -> list[str]:
    """Surgically separate violating via pairs by UUID while keeping connected traces intact.

    Each entry in `via_pairs` is `(uuid_a, uuid_b, min_wall_clearance_mm)`.
    Moves each via half the needed separation along the center-to-center vector and
    updates all copper segments/arcs sharing each via's old `(x, y)` on that net.
    """
    src = Path(pcb_path)
    dst = Path(output_path) if output_path else src
    root = parse_sexpr(src.read_text(encoding="utf-8"))
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError(f"Invalid .kicad_pcb root in {src}")

    def _fmt(val: float) -> str:
        return f"{val:.4f}".rstrip("0").rstrip(".")

    via_by_uuid: dict[str, list[SExprNode]] = {}
    for via in find_children(root, "via"):
        u_node = find_first(via, "uuid") or find_first(via, "tstamp")
        if u_node and len(u_node) >= 2:
            via_by_uuid[str(u_node[1])] = via

    def _move_via_and_connected_traces(
        via_node: list[SExprNode],
        new_x: float,
        new_y: float,
    ) -> tuple[float, float, int]:
        at_n = find_first(via_node, "at")
        net_n = find_first(via_node, "net")
        assert at_n is not None and len(at_n) >= 3
        old_x = _to_float(at_n[1])
        old_y = _to_float(at_n[2])
        assert old_x is not None and old_y is not None
        net_str = str(net_n[1]) if (net_n and len(net_n) >= 2) else "0"

        at_n[1] = _fmt(new_x)
        at_n[2] = _fmt(new_y)

        moved_endpoints = 0
        for tag in ("segment", "arc"):
            for seg in find_children(root, tag):
                s_net = find_first(seg, "net")
                if not s_net or len(s_net) < 2 or str(s_net[1]) != net_str:
                    continue
                for pt_tag in ("start", "end"):
                    pt_n = find_first(seg, pt_tag)
                    if pt_n and len(pt_n) >= 3:
                        px, py = _to_float(pt_n[1]), _to_float(pt_n[2])
                        if (
                            px is not None
                            and py is not None
                            and abs(px - old_x) < 1e-3
                            and abs(py - old_y) < 1e-3
                        ):
                            pt_n[1] = _fmt(new_x)
                            pt_n[2] = _fmt(new_y)
                            moved_endpoints += 1
        return old_x, old_y, moved_endpoints

    applied: list[str] = []
    for uuid_a, uuid_b, min_wall_mm in via_pairs:
        via_a = via_by_uuid.get(uuid_a)
        via_b = via_by_uuid.get(uuid_b)
        if via_a is None or via_b is None:
            continue
        at_a, at_b = find_first(via_a, "at"), find_first(via_b, "at")
        dr_a, dr_b = find_first(via_a, "drill"), find_first(via_b, "drill")
        if not (at_a and at_b and dr_a and dr_b):
            continue
        ax, ay = _to_float(at_a[1]), _to_float(at_a[2])
        bx, by = _to_float(at_b[1]), _to_float(at_b[2])
        da, db = _to_float(dr_a[1]), _to_float(dr_b[1])
        if None in (ax, ay, bx, by, da, db):
            continue

        dx, dy = ax - bx, ay - by
        dist = math.hypot(dx, dy)
        req_center_dist = (da + db) / 2.0 + min_wall_mm + margin_mm
        if dist >= req_center_dist:
            continue

        ux, uy = (dx / dist, dy / dist) if dist > 1e-6 else (1.0, 0.0)
        shift_each = (req_center_dist - dist) / 2.0
        nax, nay = ax + ux * shift_each, ay + uy * shift_each
        nbx, nby = bx - ux * shift_each, by - uy * shift_each

        _, _, m_a = _move_via_and_connected_traces(via_a, nax, nay)
        _, _, m_b = _move_via_and_connected_traces(via_b, nbx, nby)
        applied.append(
            f"Separated via pair ({uuid_a[:8]}.. <-> {uuid_b[:8]}..) from {dist:.4f}mm "
            f"to {req_center_dist:.4f}mm center distance (updated {m_a + m_b} connected trace endpoints)"
        )

    dst.write_text(dumps_sexpr(root) + "\n", encoding="utf-8")
    return applied


_PART_NUM_KEYS = {
    "lcsc",
    "lcsc part",
    "lcsc part #",
    "lcsc_part",
    "jlc",
    "mpn",
    "mfr. part #",
    "mfr part #",
    "partnumber",
    "part_number",
}


def extract_components(pcb_path: str | Path) -> list[ComponentRecord]:
    """Extract component placement, BOM metadata, mount type, and pad pitch from a .kicad_pcb."""
    root = parse_sexpr(Path(pcb_path).read_text(encoding="utf-8"))
    if not isinstance(root, list) or not root or root[0] != "kicad_pcb":
        raise ValueError(f"Not a valid kicad_pcb S-expression: {pcb_path}")

    components: list[ComponentRecord] = []
    footprints = [*find_children(root, "footprint"), *find_children(root, "module")]

    for fp in footprints:
        fp_id = str(fp[1]) if len(fp) >= 2 and not isinstance(fp[1], list) else ""
        layer_n = find_first(fp, "layer")
        layer = str(layer_n[1]) if (layer_n and len(layer_n) >= 2) else "F.Cu"
        side = "bottom" if layer.startswith("B.") else "top"

        at_n = find_first(fp, "at")
        x_mm = (_to_float(at_n[1]) if (at_n and len(at_n) >= 3) else 0.0) or 0.0
        y_mm = (_to_float(at_n[2]) if (at_n and len(at_n) >= 3) else 0.0) or 0.0
        rot = (_to_float(at_n[3]) if (at_n and len(at_n) >= 4) else 0.0) or 0.0

        # Attributes (KiCad 6-10 `(attr smd exclude_from_bom dnp)`)
        attr_n = find_first(fp, "attr")
        attr_tokens = {str(tok).lower() for tok in (attr_n[1:] if attr_n else []) if not isinstance(tok, list)}
        dnp = "dnp" in attr_tokens
        exclude_bom = "exclude_from_bom" in attr_tokens or "board_only" in attr_tokens

        # Properties (KiCad 6-10 `(property "Reference" "R1")` + KiCad 5 `(fp_text reference "R1")`)
        ref = ""
        val = ""
        part_num: str | None = None
        for prop in find_children(fp, "property"):
            if len(prop) >= 3 and not isinstance(prop[1], list) and not isinstance(prop[2], list):
                key = str(prop[1]).strip()
                pval = str(prop[2]).strip()
                key_low = key.lower()
                if key_low == "reference":
                    ref = pval
                elif key_low == "value":
                    val = pval
                elif key_low in _PART_NUM_KEYS and pval and not part_num:
                    part_num = pval
        for fp_txt in find_children(fp, "fp_text"):
            if len(fp_txt) >= 3 and not isinstance(fp_txt[1], list) and not isinstance(fp_txt[2], list):
                kind = str(fp_txt[1]).strip().lower()
                tval = str(fp_txt[2]).strip()
                if kind == "reference" and not ref:
                    ref = tval
                elif kind == "value" and not val:
                    val = tval

        # Pads -> determine mount_type and pairwise minimum pad pitch
        smd_pads = 0
        tht_pads = 0
        pad_coords: list[tuple[float, float]] = []
        for pad in find_children(fp, "pad"):
            if len(pad) >= 3 and not isinstance(pad[2], list):
                ptype = str(pad[2]).lower()
                if ptype == "smd":
                    smd_pads += 1
                elif ptype in {"thru_hole", "connect"}:
                    tht_pads += 1
            p_at = find_first(pad, "at")
            if p_at and len(p_at) >= 3:
                px, py = _to_float(p_at[1]), _to_float(p_at[2])
                if px is not None and py is not None:
                    pad_coords.append((px, py))

        if "virtual" in attr_tokens or (smd_pads == 0 and tht_pads == 0):
            mount_type = "virtual"
        elif smd_pads > 0 and tht_pads > 0:
            mount_type = "mixed"
        elif smd_pads > 0:
            mount_type = "smd"
        else:
            mount_type = "through_hole"

        min_pitch: float | None = None
        if 2 <= len(pad_coords) <= 256:
            best = float("inf")
            for i in range(len(pad_coords)):
                x1, y1 = pad_coords[i]
                for j in range(i + 1, len(pad_coords)):
                    d = math.hypot(pad_coords[j][0] - x1, pad_coords[j][1] - y1)
                    if 0.05 < d < best:
                        best = d
            if best < float("inf"):
                min_pitch = round(best, 4)

        components.append(
            ComponentRecord(
                reference=ref or f"UNKNOWN_{len(components) + 1}",
                value=val,
                footprint=fp_id,
                side=side,
                x_mm=round(x_mm, 4),
                y_mm=round(y_mm, 4),
                rotation_deg=round(rot % 360.0, 2),
                mount_type=mount_type,
                pad_count=len(pad_coords),
                min_pad_pitch_mm=min_pitch,
                dnp=dnp,
                exclude_from_bom=exclude_bom,
                part_number=part_num,
            )
        )

    return components
