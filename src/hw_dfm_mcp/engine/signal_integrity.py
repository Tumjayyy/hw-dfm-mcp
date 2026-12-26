"""High-Speed Signal Integrity, Differential Pair Skew & Impedance Analyzer.

Inspects routed copper geometry directly from a KiCad `.kicad_pcb` file to detect
differential pairs (USB, Ethernet, HDMI/MIPI/PCIe/LVDS, CAN/RS485, generic _P/_N),
measure exact copper trace lengths & intra-pair timing skew, estimate microstrip
single-ended (Z0) and edge-coupled differential impedance (Zdiff) against real
factory stackups (JLCPCB 7628/3313, PCBWay, OSH Park), and flag via asymmetry,
uncoupled routing, and sharp 90-degree bends with concrete repair instructions.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from hw_dfm_mcp.engine.sexpr import PCBGeometrySummary, SegmentInfo, inspect_pcb
from hw_dfm_mcp.schemas import (
    DFMSummary,
    DifferentialPairMetrics,
    SIViolation,
    SignalIntegrityReport,
)


_SPEED_OF_LIGHT_MM_PER_PS = 0.299792458  # mm/ps in vacuum


@dataclass(frozen=True)
class StackupSpec:
    profile_id: str
    display_name: str
    layers: int
    h_mm: float        # outer-signal to adjacent reference plane dielectric height (mm)
    er: float          # relative permittivity (Dk)
    t_mm: float        # outer copper thickness (mm), 1oz ~= 0.035mm


STACKUP_PROFILES: dict[str, StackupSpec] = {
    "jlcpcb_4layer_7628": StackupSpec(
        profile_id="jlcpcb_4layer_7628",
        display_name="JLCPCB 4-Layer JLC04161H-7628 (1.6mm, 1oz)",
        layers=4,
        h_mm=0.2104,
        er=4.4,
        t_mm=0.035,
    ),
    "jlcpcb_4layer_3313": StackupSpec(
        profile_id="jlcpcb_4layer_3313",
        display_name="JLCPCB 4-Layer JLC04161H-3313 (1.6mm Controlled Impedance)",
        layers=4,
        h_mm=0.0994,
        er=4.05,
        t_mm=0.035,
    ),
    "jlcpcb_6layer_3313": StackupSpec(
        profile_id="jlcpcb_6layer_3313",
        display_name="JLCPCB 6-Layer JLC06161H-3313 (1.6mm Controlled Impedance)",
        layers=6,
        h_mm=0.0994,
        er=4.05,
        t_mm=0.035,
    ),
    "jlcpcb_2layer": StackupSpec(
        profile_id="jlcpcb_2layer",
        display_name="JLCPCB 2-Layer Standard FR-4 (1.6mm, 1oz)",
        layers=2,
        h_mm=1.53,
        er=4.5,
        t_mm=0.035,
    ),
    "pcbway_4layer": StackupSpec(
        profile_id="pcbway_4layer",
        display_name="PCBWay 4-Layer Standard 2116 Prepreg (1.6mm, 1oz)",
        layers=4,
        h_mm=0.11,
        er=4.2,
        t_mm=0.035,
    ),
    "oshpark_4layer": StackupSpec(
        profile_id="oshpark_4layer",
        display_name="OSH Park 4-Layer FR408HR (1.6mm, 1oz)",
        layers=4,
        h_mm=0.17,
        er=3.66,
        t_mm=0.035,
    ),
}

# Aliases so factory_profile names like 'jlcpcb_4layer' work seamlessly
_STACKUP_ALIASES: dict[str, str] = {
    "jlcpcb_4layer": "jlcpcb_4layer_7628",
    "jlcpcb_6layer": "jlcpcb_6layer_3313",
    "pcbway_2layer": "jlcpcb_2layer",
    "oshpark_2layer": "jlcpcb_2layer",
}


@dataclass(frozen=True)
class ProtocolSpec:
    name: str
    target_zdiff_ohm: float
    tolerance_pct: float
    max_skew_mm: float
    max_vias: int


_PROTOCOLS: dict[str, ProtocolSpec] = {
    "USB_2_0": ProtocolSpec("USB_2_0", 90.0, 15.0, 1.25, 4),
    "USB_3_PCIE": ProtocolSpec("USB_3_PCIE", 90.0, 10.0, 0.25, 2),
    "HDMI_MIPI_LVDS": ProtocolSpec("HDMI_MIPI_LVDS", 100.0, 10.0, 0.25, 2),
    "ETHERNET": ProtocolSpec("ETHERNET", 100.0, 10.0, 1.25, 4),
    "CAN_RS485": ProtocolSpec("CAN_RS485", 120.0, 15.0, 5.0, 6),
    "DIFF_PAIR_GENERIC": ProtocolSpec("DIFF_PAIR_GENERIC", 100.0, 15.0, 0.50, 4),
}


# Regex patterns identifying (base_name, polarity) from KiCad net names
_PAIR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^(.+?)(?:[_-]?D?P|\+)$", re.IGNORECASE), "+"),
    (re.compile(r"^(.+?)(?:[_-]?D?N|[_-]?DM|-)$", re.IGNORECASE), "-"),
    (re.compile(r"^(.+?)[_-]?POS$", re.IGNORECASE), "+"),
    (re.compile(r"^(.+?)[_-]?NEG$", re.IGNORECASE), "-"),
    (re.compile(r"^(.+?)[_-]?HIGH$", re.IGNORECASE), "+"),
    (re.compile(r"^(.+?)[_-]?LOW$", re.IGNORECASE), "-"),
    (re.compile(r"^(.*CAN)[_-]?H$", re.IGNORECASE), "+"),
    (re.compile(r"^(.*CAN)[_-]?L$", re.IGNORECASE), "-"),
    (re.compile(r"^(.*(?:RS485|485|MODBUS))[_-]?A$", re.IGNORECASE), "+"),
    (re.compile(r"^(.*(?:RS485|485|MODBUS))[_-]?B$", re.IGNORECASE), "-"),
]

# Explicit non-differential power/rail/GPIO names to avoid false positives (e.g., PW+/PW-, BAT+/BAT-, VCC/GND)
_FALSE_PAIR_NET_RE = re.compile(
    r"(?:^|/)(?:GND|VCC|VDD|VBUS|VBAT|BAT|BATT|PW|PWR|POWER|VIN|VOUT|3V3|5V|12V|24V|EN|RST|RESET|NRST|CS|NSS|SDA|SCL|SCK|MOSI|MISO|TX|RX|SPK|SPEAKER|MIC|MOT|MOTOR|LED\d*|BTN\d*|SW\d*|KEY\d*|ROW\d*|COL\d*)(?:$|[+-]|[_-](?:P|N|POS|NEG|\+|-)?$)",
    re.IGNORECASE,
)

_ETH_TD_RD_RE = re.compile(r"(?:^|[/_\-])(?:TD|RD|TXD|RXD|MDI\d*)[+-]?[PN]?$", re.IGNORECASE)
_USB_D_RE = re.compile(r"(?:^|[/_\-])(?:U?D[+-]|USB[_-]?D[PM+-]?|D[PM])(?:$|[/_\-])", re.IGNORECASE)


def resolve_stackup(stackup_profile: str, copper_layer_count: int) -> StackupSpec:
    if stackup_profile == "auto":
        if copper_layer_count <= 2:
            return STACKUP_PROFILES["jlcpcb_2layer"]
        if copper_layer_count >= 6:
            return STACKUP_PROFILES["jlcpcb_6layer_3313"]
        return STACKUP_PROFILES["jlcpcb_4layer_7628"]
    key = _STACKUP_ALIASES.get(stackup_profile, stackup_profile)
    if key not in STACKUP_PROFILES:
        valid = ", ".join(sorted(STACKUP_PROFILES))
        raise ValueError(f"Unknown stackup_profile '{stackup_profile}'. Choose 'auto' or one of: {valid}")
    return STACKUP_PROFILES[key]


def calc_microstrip_impedance(
    width_mm: float,
    spacing_mm: float | None,
    stackup: StackupSpec,
) -> tuple[float, float | None, float]:
    """Compute microstrip Z0 (ohm), edge-coupled Zdiff (ohm), and effective permittivity er_eff.

    Uses Hammerstad-Jensen microstrip effective permittivity with Wadell conductor thickness
    correction, plus standard IPC-2141 edge-coupled microstrip coupling factor.
    """
    w = max(width_mm, 0.02)
    h = max(stackup.h_mm, 0.02)
    t = max(stackup.t_mm, 0.005)
    er = stackup.er

    # Wadell / Hammerstad thickness-adjusted effective trace width
    w_eff = w + (t / math.pi) * (1.0 + math.log(max(2.0 * h / t, 1.01)))
    u = w_eff / h

    # Hammerstad-Jensen effective dielectric constant
    a = 1.0 + (1.0 / 49.0) * math.log((u**4 + (u / 52.0) ** 2) / (u**4 + 0.432)) + (1.0 / 18.7) * math.log(
        1.0 + (u / 18.1) ** 3
    )
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    er_eff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 10.0 / u) ** (-a * b)

    # Hammerstad-Jensen characteristic impedance Z0
    f1 = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u) ** 0.7528))
    z0 = (60.0 / math.sqrt(er_eff)) * math.log(f1 / u + math.sqrt(1.0 + (2.0 / u) ** 2))

    zdiff: float | None = None
    if spacing_mm is not None and spacing_mm > 0:
        # IPC-2141 edge-coupled microstrip differential impedance model
        coupling = 0.48 * math.exp(-0.96 * (spacing_mm / h))
        zdiff = 2.0 * z0 * (1.0 - coupling)

    return round(z0, 1), (round(zdiff, 1) if zdiff is not None else None), round(er_eff, 3)


def solve_target_width_mm(
    target_zdiff_ohm: float,
    spacing_mm: float,
    stackup: StackupSpec,
) -> float:
    """Binary-search trace width W (mm) that achieves target_zdiff_ohm at given spacing & stackup."""
    lo, hi = 0.09, 2.50
    for _ in range(30):
        mid = 0.5 * (lo + hi)
        _, zdiff, _ = calc_microstrip_impedance(mid, spacing_mm, stackup)
        if zdiff is None:
            break
        if zdiff > target_zdiff_ohm:
            lo = mid  # wider trace lowers impedance
        else:
            hi = mid
    return round(0.5 * (lo + hi), 3)


def _classify_protocol(pair_name: str, pos_net: str, neg_net: str) -> ProtocolSpec:
    combined = f"{pair_name} {pos_net} {neg_net}".upper()
    if any(k in combined for k in ("USB3", "SSRX", "SSTX", "PCIE", "SATA")):
        return _PROTOCOLS["USB_3_PCIE"]
    if any(k in combined for k in ("HDMI", "TMDS", "MIPI", "CSI", "DSI", "LVDS", "DP_LANE", "EDP")):
        return _PROTOCOLS["HDMI_MIPI_LVDS"]
    if any(k in combined for k in ("ETH", "MDI", "RMII", "RGMII", "TXP", "RXP", "100BASE", "1000BASE")) or (
        _ETH_TD_RD_RE.search(pos_net) and _ETH_TD_RD_RE.search(neg_net)
    ):
        return _PROTOCOLS["ETHERNET"]
    if "USB" in combined or _USB_D_RE.search(pos_net) or _USB_D_RE.search(neg_net):
        return _PROTOCOLS["USB_2_0"]
    if any(k in combined for k in ("CAN", "RS485", "485", "MODBUS")):
        return _PROTOCOLS["CAN_RS485"]
    return _PROTOCOLS["DIFF_PAIR_GENERIC"]


def _extract_pair_key(net_name: str) -> tuple[str, str] | None:
    """Return (canonical_pair_key, '+' | '-') if a net name matches a differential pair convention."""
    clean = net_name.strip()
    if not clean or clean.lower().startswith("unconnected-"):
        return None
    if _FALSE_PAIR_NET_RE.search(clean):
        return None

    # Handle KiCad auto-generated `Net-(U1-D+)` style names by extracting pin suffix
    leaf = clean.rsplit("/", 1)[-1]
    if leaf.startswith("Net-(") and leaf.endswith(")"):
        leaf = leaf[5:-1]

    # Exact explicit patterns first (strict to avoid matching ordinary nets ending in P/N like BTN/PIN/OPEN)
    # 1. Trailing + / - (e.g., USB_D+, USB_D-, D+, D-, ETH_TX+, ETH_TX-)
    if clean.endswith("+") and len(clean) >= 2:
        return clean[:-1].rstrip("_- "), "+"
    if clean.endswith("-") and len(clean) >= 2:
        return clean[:-1].rstrip("_- "), "-"

    # 2. _DP / _DM or _D_P / _D_N (USB / data pairs)
    m_dp = re.match(r"^(.+?)[_-]?DP$", clean, re.IGNORECASE)
    if m_dp:
        return f"{m_dp.group(1).rstrip('_-')}_D", "+"
    m_dm = re.match(r"^(.+?)[_-]?DM$", clean, re.IGNORECASE)
    if m_dm:
        return f"{m_dm.group(1).rstrip('_-')}_D", "-"

    # 3. Delimited _P / _N or -P / -N or _POS / _NEG
    m_p = re.match(r"^(.+?)[_-](?:P|POS)$", clean, re.IGNORECASE)
    if m_p:
        return m_p.group(1), "+"
    m_n = re.match(r"^(.+?)[_-](?:N|NEG)$", clean, re.IGNORECASE)
    if m_n:
        return m_n.group(1), "-"

    # 4. Known differential suffixes without underscore (TXP/TXN, RXP/RXN, CLKP/CLKN, D0P/D0N, CANH/CANL)
    m_hs = re.match(r"^(.+?(?:TX|RX|CLK|CK|D\d|LANE\d|MDI\d|USB|HDMI|MIPI|SD))P$", clean, re.IGNORECASE)
    if m_hs:
        return m_hs.group(1), "+"
    m_hsn = re.match(r"^(.+?(?:TX|RX|CLK|CK|D\d|LANE\d|MDI\d|USB|HDMI|MIPI|SD))N$", clean, re.IGNORECASE)
    if m_hsn:
        return m_hsn.group(1), "-"

    m_can_h = re.match(r"^(.*CAN)[_-]?H$", clean, re.IGNORECASE)
    if m_can_h:
        return m_can_h.group(1), "+"
    m_can_l = re.match(r"^(.*CAN)[_-]?L$", clean, re.IGNORECASE)
    if m_can_l:
        return m_can_l.group(1), "-"

    m_485_a = re.match(r"^(.*(?:RS485|485|MODBUS))[_-]?A$", clean, re.IGNORECASE)
    if m_485_a:
        return m_485_a.group(1), "+"
    m_485_b = re.match(r"^(.*(?:RS485|485|MODBUS))[_-]?B$", clean, re.IGNORECASE)
    if m_485_b:
        return m_485_b.group(1), "-"

    return None


def _seg_len(seg: SegmentInfo) -> float:
    return math.hypot(seg.end[0] - seg.start[0], seg.end[1] - seg.start[1])


def _point_to_segment_dist(px: float, py: float, a: tuple[float, float], b: tuple[float, float]) -> float:
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - a[0], py - a[1])
    t = max(0.0, min(1.0, ((px - a[0]) * vx + (py - a[1]) * vy) / l2))
    proj_x = a[0] + t * vx
    proj_y = a[1] + t * vy
    return math.hypot(px - proj_x, py - proj_y)


def _parallel_edge_spacing(seg_a: SegmentInfo, seg_b: SegmentInfo) -> float | None:
    """Return edge-to-edge copper spacing (mm) if two same-layer segments run roughly parallel and nearby."""
    if seg_a.layer != seg_b.layer:
        return None
    va = (seg_a.end[0] - seg_a.start[0], seg_a.end[1] - seg_a.start[1])
    vb = (seg_b.end[0] - seg_b.start[0], seg_b.end[1] - seg_b.start[1])
    la = math.hypot(*va)
    lb = math.hypot(*vb)
    if la < 0.15 or lb < 0.15:
        return None
    # Check parallelism (|cos theta| >= 0.94 => within ~20 degrees)
    cos_t = abs((va[0] * vb[0] + va[1] * vb[1]) / (la * lb))
    if cos_t < 0.94:
        return None
    # Evaluate distance from midpoint of seg_a to seg_b (and vice versa)
    mx = 0.5 * (seg_a.start[0] + seg_a.end[0])
    my = 0.5 * (seg_a.start[1] + seg_a.end[1])
    center_dist = _point_to_segment_dist(mx, my, seg_b.start, seg_b.end)
    edge_spacing = center_dist - 0.5 * (seg_a.width_mm + seg_b.width_mm)
    if edge_spacing <= 0.01 or edge_spacing > 3.0:
        return None
    return edge_spacing


def _count_sharp_bends(segs: list[SegmentInfo]) -> int:
    """Count sharp <= 92-degree bends between consecutive same-layer segments on a net."""
    by_endpoint: dict[tuple[str, int, int], list[tuple[float, float]]] = defaultdict(list)
    for s in segs:
        dx, dy = s.end[0] - s.start[0], s.end[1] - s.start[1]
        length = math.hypot(dx, dy)
        if length < 0.25:
            continue
        ux, uy = dx / length, dy / length
        k1 = (s.layer, round(s.start[0] * 100), round(s.start[1] * 100))
        k2 = (s.layer, round(s.end[0] * 100), round(s.end[1] * 100))
        by_endpoint[k1].append((ux, uy))      # outgoing unit vector from start
        by_endpoint[k2].append((-ux, -uy))    # outgoing unit vector from end

    sharp = 0
    for vecs in by_endpoint.values():
        if len(vecs) != 2:
            continue
        # Angle between the two outgoing vectors: straight = 180 deg (dot=-1), 45-deg miter = 135 deg (dot=-0.707), 90-deg corner = 90 deg (dot=0)
        dot = max(-1.0, min(1.0, vecs[0][0] * vecs[1][0] + vecs[0][1] * vecs[1][1]))
        angle_deg = math.degrees(math.acos(dot))
        if angle_deg <= 95.0:
            sharp += 1
    return sharp


def _measure_pair(
    pair_name: str,
    pos_net: str,
    neg_net: str,
    pos_segs: list[SegmentInfo],
    neg_segs: list[SegmentInfo],
    pos_vias: int,
    neg_vias: int,
    stackup: StackupSpec,
) -> DifferentialPairMetrics:
    proto = _classify_protocol(pair_name, pos_net, neg_net)
    pos_len = sum(_seg_len(s) for s in pos_segs)
    neg_len = sum(_seg_len(s) for s in neg_segs)
    skew_mm = abs(pos_len - neg_len)

    widths = [s.width_mm for s in (*pos_segs, *neg_segs) if _seg_len(s) >= 0.05]
    dom_width = round(median(widths), 4) if widths else None

    # Compute coupled parallel edge-to-edge spacing weighted by segment length
    spacings: list[float] = []
    coupled_len = 0.0
    for sa in pos_segs:
        best_sp: float | None = None
        for sb in neg_segs:
            sp = _parallel_edge_spacing(sa, sb)
            if sp is not None and (best_sp is None or sp < best_sp):
                best_sp = sp
        if best_sp is not None:
            spacings.append(best_sp)
            if best_sp <= max(1.5, (dom_width or 0.15) * 4.0):
                coupled_len += _seg_len(sa)

    dom_spacing = round(median(spacings), 4) if spacings else None
    coupled_ratio = round(min(1.0, coupled_len / max(pos_len, 1e-6)), 3) if pos_len > 0 else 0.0

    z0: float | None = None
    zdiff: float | None = None
    err_pct: float | None = None
    er_eff = stackup.er
    if dom_width is not None:
        z0, zdiff, er_eff = calc_microstrip_impedance(dom_width, dom_spacing, stackup)
        if zdiff is not None:
            err_pct = round(((zdiff - proto.target_zdiff_ohm) / proto.target_zdiff_ohm) * 100.0, 1)

    # Propagation delay skew in picoseconds: t = L / (c / sqrt(er_eff))
    v_prop = _SPEED_OF_LIGHT_MM_PER_PS / math.sqrt(max(er_eff, 1.0))
    skew_ps = round(skew_mm / v_prop, 2)

    layers = sorted({s.layer for s in (*pos_segs, *neg_segs)})
    sharp_bends = _count_sharp_bends(pos_segs) + _count_sharp_bends(neg_segs)

    return DifferentialPairMetrics(
        pair_name=pair_name,
        protocol=proto.name,
        positive_net=pos_net,
        negative_net=neg_net,
        layers=layers,
        pos_length_mm=round(pos_len, 3),
        neg_length_mm=round(neg_len, 3),
        skew_mm=round(skew_mm, 3),
        skew_ps=skew_ps,
        max_allowed_skew_mm=proto.max_skew_mm,
        pos_via_count=pos_vias,
        neg_via_count=neg_vias,
        trace_width_mm=dom_width,
        coupled_spacing_mm=dom_spacing,
        coupled_ratio=coupled_ratio,
        target_zdiff_ohm=proto.target_zdiff_ohm,
        estimated_z0_ohm=z0,
        estimated_zdiff_ohm=zdiff,
        impedance_error_pct=err_pct,
        sharp_bend_count=sharp_bends,
    )


def validate_signal_integrity(
    pcb_path: str | Path,
    *,
    stackup_profile: str = "auto",
    geometry: PCBGeometrySummary | None = None,
) -> SignalIntegrityReport:
    """Inspect differential pair length matching, impedance, via symmetry, and bend quality."""
    src_pcb = Path(pcb_path).resolve()
    if not src_pcb.is_file():
        raise FileNotFoundError(f"PCB file not found: {src_pcb}")
    if src_pcb.suffix.lower() != ".kicad_pcb":
        raise ValueError(f"Expected a .kicad_pcb file, got: {src_pcb.name}")

    geo = geometry or inspect_pcb(src_pcb)
    layer_count = len(geo.copper_layers) or 2
    stackup = resolve_stackup(stackup_profile, layer_count)

    segs_by_net: dict[str, list[SegmentInfo]] = defaultdict(list)
    for seg in geo.all_tracks:
        if seg.net_name:
            segs_by_net[seg.net_name].append(seg)

    vias_by_net: dict[str, int] = defaultdict(int)
    for v in geo.vias:
        if v.net_name:
            vias_by_net[v.net_name] += 1

    # Discover differential pairs among routed nets
    candidates: dict[str, dict[str, str]] = defaultdict(dict)
    for net_name in sorted(segs_by_net):
        parsed = _extract_pair_key(net_name)
        if parsed is None:
            continue
        key, pol = parsed
        candidates[key][pol] = net_name

    pairs: list[DifferentialPairMetrics] = []
    violations: list[SIViolation] = []

    for pair_key, sides in sorted(candidates.items()):
        if "+" not in sides or "-" not in sides:
            continue
        pos_net = sides["+"]
        neg_net = sides["-"]
        pos_segs = segs_by_net[pos_net]
        neg_segs = segs_by_net[neg_net]
        if not pos_segs or not neg_segs:
            continue

        m = _measure_pair(
            pair_key,
            pos_net,
            neg_net,
            pos_segs,
            neg_segs,
            vias_by_net.get(pos_net, 0),
            vias_by_net.get(neg_net, 0),
            stackup,
        )
        pairs.append(m)
        proto = _PROTOCOLS[m.protocol]

        # 1. Intra-pair length skew check
        if m.skew_mm > proto.max_skew_mm:
            shorter = m.negative_net if m.neg_length_mm < m.pos_length_mm else m.positive_net
            add_mm = round(m.skew_mm - proto.max_skew_mm * 0.5, 2)
            sev = "BLOCKER" if m.skew_mm > proto.max_skew_mm * 2.0 else "WARNING"
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity=sev,
                    category="intra_pair_skew",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"{m.skew_mm:.3f}mm ({m.skew_ps:.1f}ps)",
                    limit=f"<= {proto.max_skew_mm:.2f}mm ({m.protocol})",
                    issue=(
                        f"Differential pair '{m.pair_name}' ({m.protocol}) length mismatch is "
                        f"{m.skew_mm:.3f}mm ({m.pos_length_mm:.2f}mm vs {m.neg_length_mm:.2f}mm, {m.skew_ps:.1f}ps)."
                    ),
                    fix_instruction=(
                        f"Add ~{add_mm:.2f}mm length-matching serpentine meander on shorter net '{shorter}' "
                        f"near the mismatch origin to bring intra-pair skew <= {proto.max_skew_mm:.2f}mm."
                    ),
                )
            )

        # 2. 2-layer lack of close reference plane for high-speed impedance-controlled pairs
        if layer_count <= 2 and m.protocol in {"USB_2_0", "USB_3_PCIE", "HDMI_MIPI_LVDS", "ETHERNET"}:
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="two_layer_impedance_risk",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"2-layer PCB (H={stackup.h_mm:.2f}mm)",
                    limit="4-layer stackup (H<=0.21mm) or coplanar waveguide",
                    issue=(
                        f"High-speed {m.protocol} pair '{m.pair_name}' routed on a 2-layer {stackup.h_mm:.2f}mm board "
                        "cannot maintain tight 90-100 ohm microstrip impedance without very wide traces."
                    ),
                    fix_instruction=(
                        "Upgrade to a 4-layer stackup (e.g., `jlcpcb_4layer_7628` or `jlcpcb_4layer_3313`) with a solid "
                        "In1.Cu GND reference plane, or route as a tightly coupled coplanar waveguide with stitched GND guard pours."
                    ),
                )
            )
        elif m.estimated_zdiff_ohm is not None and m.impedance_error_pct is not None:
            # 3. Differential impedance tolerance check (4-layer / 6-layer)
            if abs(m.impedance_error_pct) > proto.tolerance_pct:
                sp_ref = m.coupled_spacing_mm or 0.15
                rec_w = solve_target_width_mm(proto.target_zdiff_ohm, sp_ref, stackup)
                sev = (
                    "BLOCKER"
                    if abs(m.impedance_error_pct) > 25.0 and m.protocol in {"USB_3_PCIE", "HDMI_MIPI_LVDS"}
                    else "WARNING"
                )
                violations.append(
                    SIViolation(
                        id="PENDING",
                        severity=sev,
                        category="impedance_mismatch",
                        pair_or_net=f"{m.positive_net} / {m.negative_net}",
                        measured=f"~{m.estimated_zdiff_ohm:.1f} ohm (W={m.trace_width_mm:.3f}mm, S={sp_ref:.3f}mm)",
                        limit=f"{proto.target_zdiff_ohm:.0f} ohm +/- {proto.tolerance_pct:.0f}% ({stackup.profile_id})",
                        issue=(
                            f"Estimated differential impedance for '{m.pair_name}' is {m.estimated_zdiff_ohm:.1f} ohm "
                            f"({m.impedance_error_pct:+.1f}% off {proto.target_zdiff_ohm:.0f} ohm target on {stackup.display_name})."
                        ),
                        fix_instruction=(
                            f"Adjust '{m.positive_net}' and '{m.negative_net}' trace width from {m.trace_width_mm:.3f}mm "
                            f"to ~{rec_w:.3f}mm (keeping spacing {sp_ref:.3f}mm) on `{stackup.profile_id}` "
                            f"to hit ~{proto.target_zdiff_ohm:.0f} ohm differential impedance."
                        ),
                    )
                )

        # 4. Uncoupled pair routing check
        if m.coupled_spacing_mm is None or m.coupled_ratio < 0.45:
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="uncoupled_diff_pair",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"coupled_ratio={m.coupled_ratio:.0%}, spacing={m.coupled_spacing_mm}",
                    limit=">= 45% parallel edge-coupled length on same layer",
                    issue=(
                        f"Differential pair '{m.pair_name}' runs uncoupled for {(1.0 - m.coupled_ratio):.0%} of its length "
                        f"(layers: {', '.join(m.layers)})."
                    ),
                    fix_instruction=(
                        f"Route '{m.positive_net}' and '{m.negative_net}' side-by-side on the same reference layer "
                        "with constant edge-to-edge gap (typically 0.13-0.20mm) from source pads to destination."
                    ),
                )
            )

        # 5. Via symmetry & excessive layer transitions
        if m.pos_via_count != m.neg_via_count:
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="via_asymmetry",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"{m.pos_via_count} vs {m.neg_via_count} via(s)",
                    limit="Symmetric via count on P and N",
                    issue=(
                        f"Asymmetric via transitions on '{m.pair_name}' ({m.positive_net}: {m.pos_via_count}, "
                        f"{m.negative_net}: {m.neg_via_count}) introduce common-mode noise and phase skew."
                    ),
                    fix_instruction=(
                        f"Match layer-transition vias symmetrically on both '{m.positive_net}' and '{m.negative_net}' "
                        "and place adjacent GND return stitching vias within 1.5mm of each transition."
                    ),
                )
            )
        elif max(m.pos_via_count, m.neg_via_count) > proto.max_vias:
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="excessive_vias",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"{max(m.pos_via_count, m.neg_via_count)} vias/net",
                    limit=f"<= {proto.max_vias} vias/net ({m.protocol})",
                    issue=f"Pair '{m.pair_name}' uses {max(m.pos_via_count, m.neg_via_count)} vias per trace, exceeding {m.protocol} guideline.",
                    fix_instruction=(
                        f"Reroute '{m.positive_net}' / '{m.negative_net}' to minimize layer transitions to <= {proto.max_vias} vias per net."
                    ),
                )
            )

        # 6. Sharp 90-degree bends on high-speed pair
        if m.sharp_bend_count > 0:
            violations.append(
                SIViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="sharp_90deg_bend",
                    pair_or_net=f"{m.positive_net} / {m.negative_net}",
                    measured=f"{m.sharp_bend_count} sharp <=95 deg corner(s)",
                    limit="0 sharp corners (use 45 deg miters or curved arcs)",
                    issue=f"Detected {m.sharp_bend_count} sharp right-angle/acute trace bend(s) on differential pair '{m.pair_name}'.",
                    fix_instruction=(
                        f"Replace 90-degree corners on '{m.positive_net}' / '{m.negative_net}' with 45-degree miters "
                        "or curved arcs to avoid capacitive impedance discontinuities and acid traps."
                    ),
                )
            )

    sev_order = {"BLOCKER": 0, "COST_SURCHARGE": 1, "WARNING": 2}
    violations.sort(key=lambda v: (sev_order[v.severity], v.category, v.pair_or_net))
    numbered = [v.model_copy(update={"id": f"SI-{idx:03d}"}) for idx, v in enumerate(violations, start=1)]

    blockers = sum(1 for v in numbered if v.severity == "BLOCKER")
    warnings = sum(1 for v in numbered if v.severity == "WARNING")
    surcharges = sum(1 for v in numbered if v.severity == "COST_SURCHARGE")

    notes = [
        f"Stackup model: {stackup.display_name} (H={stackup.h_mm}mm, Er={stackup.er}, Cu={stackup.t_mm}mm).",
        f"Detected {len(pairs)} routed differential pair(s) across {len(segs_by_net)} routed nets.",
    ]
    if not pairs:
        notes.append("No differential pairs matching standard naming conventions (_P/_N, _DP/_DM, +/-, CANH/CANL) were found.")

    return SignalIntegrityReport(
        status="PASSED" if blockers == 0 else "FAILED",
        pcb_file=str(src_pcb),
        stackup_profile=stackup.profile_id,
        detected_copper_layers=layer_count,
        reference_dielectric_mm=stackup.h_mm,
        dielectric_er=stackup.er,
        differential_pairs_found=len(pairs),
        differential_pairs=pairs,
        summary=DFMSummary(
            BLOCKER=blockers,
            WARNING=warnings,
            COST_SURCHARGE=surcharges,
            total=len(numbered),
        ),
        violations=numbered,
        notes=notes,
    )
