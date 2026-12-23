"""Translate raw KiCad DRC JSON + PCB geometry into Agent-First DFM reports."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from hw_dfm_mcp.engine.sexpr import PCBGeometrySummary, inspect_pcb
from hw_dfm_mcp.pricing.rules_estimator import (
    STANDARD_BOARD_THICKNESSES_MM,
    FactoryProfileSpec,
    evaluate_cost_triggers,
    get_profile_spec,
)
from hw_dfm_mcp.schemas import (
    DFMReport,
    DFMSummary,
    DFMViolation,
    LocationMM,
    Severity,
)


# Environment-only KiCad warnings unrelated to physical PCB manufacturability
IGNORED_DRC_TYPES = {
    "lib_footprint_issues",
    "lib_footprint_mismatch",
}

_NUM = r"[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?"
_RULE_NAME_RE = re.compile(r"rule '([^']+)'")
_REQUIRED_ACTUAL_RE = re.compile(
    rf"(?:min(?:\s+(?:width|hole|diameter|annular width|clearance|height|thickness))?|clearance)\s+({_NUM})\s*mm;\s*actual\s+({_NUM})\s*mm",
    re.IGNORECASE,
)
_NET_BRACKET_RE = re.compile(r"\[([^\]]+)\]")
_LAYER_ON_RE = re.compile(r"\bon\s+([A-Za-z0-9._]+(?:\s*-\s*[A-Za-z0-9._]+)?)")


def _extract_rule_name(description: str, fallback: str) -> str:
    m = _RULE_NAME_RE.search(description)
    return m.group(1) if m else fallback


def _extract_measurements(description: str) -> tuple[float | None, float | None]:
    """Return (required_mm, measured_mm) extracted from KiCad's DRC description."""
    m = _REQUIRED_ACTUAL_RE.search(description)
    if not m:
        return None, None
    return float(m.group(1)), float(m.group(2))


def _extract_layer(item_desc: str, default: str = "F.Cu") -> str:
    m = _LAYER_ON_RE.search(item_desc)
    if m:
        return m.group(1).strip().rstrip(",")
    if "Edge.Cuts" in item_desc:
        return "Edge.Cuts"
    if "B.Silk" in item_desc:
        return "B.SilkS"
    if "F.Silk" in item_desc:
        return "F.SilkS"
    return default


def _extract_net_or_component(items: list[dict[str, Any]]) -> str:
    labels: list[str] = []
    for item in items:
        desc = str(item.get("description", "")).strip()
        if not desc or "Edge.Cuts" in desc:
            continue
        net_m = _NET_BRACKET_RE.search(desc)
        if net_m:
            net_name = net_m.group(1).strip()
            kind = desc.split("[", 1)[0].strip() or "Feature"
            label = f"Net {net_name} ({kind})"
        else:
            label = desc.split(",")[0].strip()
        if label and label not in labels:
            labels.append(label)
    if not labels and items:
        return str(items[0].get("description", "Board feature")).strip()
    return " <-> ".join(labels[:2]) if labels else "Board feature"


def _select_primary_item(vtype: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Choose the physical copper item to anchor violation coordinates on."""
    if not items:
        return {"description": "", "pos": {"x": 0.0, "y": 0.0}}
    if vtype == "copper_edge_clearance":
        for item in items:
            desc = str(item.get("description", ""))
            if "Edge.Cuts" not in desc and not desc.startswith("NPTH pad"):
                return item
        for item in items:
            if "Edge.Cuts" not in str(item.get("description", "")):
                return item
    return items[0]


def _normalize_category(vtype: str, rule_name: str, component_or_net: str = "") -> str:
    if vtype == "drill_out_of_range":
        if "pad_drill" in rule_name or "pad" in component_or_net.lower():
            return "pad_drill"
        return "via_drill"
    mapping = {
        "track_width": "track_width",
        "clearance": "clearance",
        "copper_edge_clearance": "edge_clearance",
        "via_diameter": "via_diameter",
        "annular_width": "via_annular_ring",
        "hole_clearance": "hole_clearance",
        "hole_near_hole": "hole_to_hole",
        "hole_to_hole": "hole_to_hole",
        "holes_co_located": "holes_co_located",
        "silk_over_copper": "silkscreen",
        "silk_overlap": "silkscreen",
        "silk_edge_clearance": "silkscreen",
        "text_height": "silkscreen_text_height",
        "text_thickness": "silkscreen_text_thickness",
        "nonmirrored_text_on_back_layer": "silkscreen_mirroring",
        "solder_mask_bridge": "solder_mask",
        "unconnected_items": "unconnected_net",
        "shorting_items": "short_circuit",
        "track_dangling": "dangling_track",
        "via_dangling": "dangling_via",
        "starved_thermal": "thermal_relief",
        "isolated_copper": "isolated_copper",
        "copper_sliver": "copper_sliver",
        "zones_intersect": "zones_intersect",
        "courtyards_overlap": "courtyard_overlap",
        "npth_inside_courtyard": "npth_inside_courtyard",
        "invalid_outline": "invalid_outline",
    }
    if vtype in mapping:
        return mapping[vtype]
    if "via_drill" in rule_name:
        return "via_drill"
    if "hole_to_hole" in rule_name:
        return "hole_to_hole"
    if "edge" in rule_name:
        return "edge_clearance"
    return vtype or "drc_violation"


def _map_severity(raw_severity: str, category: str) -> Severity:
    sev = raw_severity.lower().strip()
    if sev == "error":
        return "BLOCKER"
    if category in {"unconnected_net", "short_circuit", "invalid_outline"}:
        return "BLOCKER"
    return "WARNING"


def _build_fix_instruction(
    category: str,
    component_or_net: str,
    location: LocationMM,
    measured_mm: float | None,
    required_mm: float | None,
    spec: FactoryProfileSpec,
    raw_desc: str,
) -> tuple[str, str, str | None]:
    """Return (concise_issue, concrete_fix_instruction, cost_impact)."""
    loc_str = f"layer {location.layer} at (x={location.x:.2f}mm, y={location.y:.2f}mm)"
    limits = spec.limits

    if category == "track_width":
        req = required_mm if required_mm is not None else limits.min_track_width_mm
        target = max(req, spec.safe_track_width_mm)
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Track width {actual_str} on {component_or_net} is below {spec.profile_id} minimum {req:.3f}mm."
        fix = (
            f"Increase track width on {component_or_net} ({loc_str}) from {actual_str} "
            f"to >= {target:.3f}mm (hard factory minimum {req:.3f}mm) to pass {spec.manufacturer} "
            f"{spec.layers}-layer DFM and avoid fine-line special process surcharges."
        )
        return issue, fix, f"Below {req:.3f}mm fails standard {spec.layers}-layer process; >= {target:.2f}mm avoids fine-line surcharge."

    if category == "via_drill":
        req = required_mm if required_mm is not None else limits.min_via_drill_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Via drill {actual_str} on {component_or_net} is below {spec.profile_id} minimum {req:.3f}mm."
        fix = (
            f"Increase via drill on {component_or_net} ({loc_str}) from {actual_str} "
            f"to >= {spec.safe_via_drill_mm:.2f}mm (hard minimum {req:.2f}mm) and set via diameter "
            f">= {max(limits.min_via_diameter_mm, spec.safe_via_diameter_mm):.2f}mm."
        )
        return issue, fix, f"Drill < {req:.2f}mm requires laser microvia/special process (+$50+); >= {spec.safe_via_drill_mm:.2f}mm avoids small-via fees."

    if category == "pad_drill":
        req = required_mm if required_mm is not None else 0.30
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Through-hole pad drill {actual_str} on {component_or_net} is below standard minimum {req:.2f}mm."
        fix = (
            f"Increase through-hole pad drill on {component_or_net} ({loc_str}) from {actual_str} "
            f"to >= {req:.2f}mm (and outer pad size >= {req + 0.30:.2f}mm)."
        )
        return issue, fix, f"PTH pad drills < {req:.2f}mm require non-standard micro-drilling (+$30+)."

    if category == "via_diameter":
        req = required_mm if required_mm is not None else limits.min_via_diameter_mm
        target = max(req, spec.safe_via_diameter_mm)
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Via outer diameter {actual_str} on {component_or_net} is below {spec.profile_id} minimum {req:.3f}mm."
        fix = (
            f"Increase via outer pad diameter on {component_or_net} ({loc_str}) from {actual_str} "
            f"to >= {target:.2f}mm (hard minimum {req:.2f}mm) while preserving annular ring >= {limits.min_annular_ring_mm:.2f}mm."
        )
        return issue, fix, f"Via diameter < {req:.2f}mm risks drill breakout and triggers engineering hold."

    if category == "via_annular_ring":
        req = required_mm if required_mm is not None else limits.min_annular_ring_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Via annular ring {actual_str} on {component_or_net} is below minimum {req:.3f}mm."
        fix = (
            f"Increase via outer diameter (or reduce drill while keeping drill >= {limits.min_via_drill_mm:.2f}mm) "
            f"on {component_or_net} ({loc_str}) so annular ring (size - drill)/2 >= {req:.3f}mm "
            f"(recommended diameter >= {spec.safe_via_diameter_mm:.2f}mm with drill {spec.safe_via_drill_mm:.2f}mm)."
        )
        return issue, fix, "Insufficient annular ring causes drill breakout defects during plating."

    if category == "clearance":
        req = required_mm if required_mm is not None else limits.min_clearance_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        delta = (req - measured_mm + 0.02) if measured_mm is not None else req
        issue = f"Copper clearance {actual_str} between {component_or_net} violates {spec.profile_id} minimum {req:.3f}mm."
        fix = (
            f"Increase spacing between {component_or_net} ({loc_str}) by at least {max(delta, 0.02):.3f}mm "
            f"(reroute one track or nudge segment coordinates) so edge-to-edge clearance is >= {req:.3f}mm."
        )
        return issue, fix, f"Spacing < {req:.3f}mm risks copper bridges/shorts in standard {spec.layers}-layer etching."

    if category == "edge_clearance":
        req = required_mm if required_mm is not None else limits.min_copper_to_edge_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        delta = (req - measured_mm + 0.05) if measured_mm is not None else req
        issue = f"Copper-to-board-edge clearance {actual_str} on {component_or_net} is below minimum {req:.3f}mm."
        fix = (
            f"Move {component_or_net} ({loc_str}) inward from the Edge.Cuts outline (or away from NPTH cutout) by at least "
            f"{max(delta, 0.05):.3f}mm so copper-to-edge clearance is >= {req:.3f}mm."
        )
        return issue, fix, "Copper closer than 0.30mm to Edge.Cuts risks exposed copper burrs during CNC depaneling."

    if category == "hole_to_hole":
        req = required_mm if required_mm is not None else limits.min_hole_to_hole_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        delta = (req - measured_mm + 0.05) if measured_mm is not None else req
        issue = f"Hole-to-hole spacing {actual_str} between {component_or_net} is below minimum {req:.3f}mm."
        fix = (
            f"Separate drilled holes on {component_or_net} ({loc_str}) by at least "
            f"{max(delta, 0.05):.3f}mm so hole wall-to-wall clearance is >= {req:.3f}mm."
        )
        return issue, fix, "Drilled holes closer than 0.50mm (different nets) risk drill breakage and wall fracture."

    if category == "holes_co_located":
        issue = f"Co-located overlapping drill holes detected on {component_or_net}."
        fix = (
            f"Delete the duplicate overlapping via or drill hole at ({location.x:.2f}mm, {location.y:.2f}mm) "
            "or separate the two holes by >= 0.50mm (0.25mm same net) to prevent drill bit fracture."
        )
        return issue, fix, "Stacked duplicate drills cause broken drill bits and barrel wall damage."

    if category == "hole_clearance":
        req = required_mm if required_mm is not None else limits.min_hole_to_copper_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Drill hole to copper clearance {actual_str} on {component_or_net} is below {req:.3f}mm."
        fix = (
            f"Reroute nearby copper or relocate the via/hole on {component_or_net} ({loc_str}) "
            f"to achieve >= {req:.3f}mm hole-to-copper clearance."
        )
        return issue, fix, None

    if category == "solder_mask":
        req = required_mm if required_mm is not None else limits.min_solder_mask_bridge_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below limit"
        issue = f"Solder mask bridge {actual_str} on {component_or_net} is narrower than {req:.3f}mm."
        fix = (
            f"Increase pad-to-pad spacing or tighten solder mask expansion on {component_or_net} ({loc_str}) "
            f"so solder mask web width is >= {req:.3f}mm to reduce solder bridging risk during reflow."
        )
        return issue, fix, "Thin solder mask webs may be stripped during fab, increasing SMT bridging risk."

    if category == "unconnected_net":
        issue = f"Incomplete copper routing: unconnected items on {component_or_net}."
        fix = (
            f"Route a continuous copper track (and via if changing layers) connecting {component_or_net} "
            f"near ({location.x:.2f}mm, {location.y:.2f}mm) with track width >= {spec.safe_track_width_mm:.2f}mm."
        )
        return issue, fix, "Unconnected net causes open-circuit electrical failure."

    if category == "short_circuit":
        issue = f"Copper short circuit detected between {component_or_net}."
        fix = (
            f"Separate overlapping copper features on {component_or_net} ({loc_str}) to maintain "
            f">= {limits.min_clearance_mm:.3f}mm clearance."
        )
        return issue, fix, "Short circuit causes immediate electrical failure."

    if category == "invalid_outline":
        issue = f"Malformed or missing PCB board outline: {raw_desc}"
        fix = (
            "Draw a single closed, non-self-intersecting contour (e.g. gr_rect or closed gr_line loop) "
            "on the Edge.Cuts layer defining the exact manufacturable PCB dimensions."
        )
        return issue, fix, "Fabricators cannot route or quote a board without a valid closed Edge.Cuts outline."

    if category == "zones_intersect":
        issue = f"Intersecting copper zones with equal priority on {component_or_net}."
        fix = (
            f"Assign distinct `(priority N)` integers to the overlapping copper zones near "
            f"({location.x:.2f}mm, {location.y:.2f}mm, {location.layer}) and refill zones."
        )
        return issue, fix, "Equal-priority overlapping zones cause ambiguous copper pours."

    if category in {"dangling_track", "dangling_via"}:
        issue = f"Unconnected copper stub ({category.replace('_', ' ')}) on {component_or_net}."
        fix = (
            f"Remove the unused stub or connect the dangling endpoint of {component_or_net} ({loc_str}) "
            "to its destination pad/via."
        )
        return issue, fix, None

    if category == "silkscreen_text_height":
        req = required_mm if required_mm is not None else limits.min_silkscreen_height_mm
        actual_str = f"{measured_mm:.3f}mm" if measured_mm is not None else "below minimum"
        issue = f"Silkscreen text height ({actual_str}) on {component_or_net} is below printable minimum {req:.2f}mm."
        fix = (
            f"Increase font size on {component_or_net} ({loc_str}) to >= {max(req, 1.0):.2f}mm height "
            "(or move non-essential labels to F.Fab/B.Fab)."
        )
        return issue, fix, None

    if category == "silkscreen_text_thickness":
        req = required_mm if required_mm is not None else limits.min_silkscreen_width_mm
        actual_str = f"{measured_mm:.4f}mm" if measured_mm is not None else "below minimum"
        issue = f"Silkscreen text stroke thickness ({actual_str}) on {component_or_net} is below printable minimum {req:.2f}mm."
        fix = (
            f"Increase stroke thickness on {component_or_net} ({loc_str}) to >= {max(req, 0.15):.2f}mm "
            "or switch to standard KiCad stroke font so silkscreen prints legibly."
        )
        return issue, fix, None

    if category == "silkscreen_mirroring":
        issue = f"Back-layer silkscreen text on {component_or_net} is not mirrored."
        fix = (
            f"Add `(justify mirror)` to the back-side text on {component_or_net} ({loc_str}) "
            "so it reads properly when viewing the bottom of the PCB."
        )
        return issue, fix, None

    if category == "silkscreen":
        issue = f"Silkscreen clearance issue on {component_or_net}: {raw_desc}"
        fix = (
            f"Move silkscreen text/graphics near {component_or_net} ({loc_str}) at least "
            f"{limits.min_silkscreen_width_mm:.2f}mm away from exposed pads and Edge.Cuts."
        )
        return issue, fix, None

    if category == "courtyard_overlap":
        issue = f"Component courtyard overlap detected between {component_or_net}."
        fix = (
            f"Move one of the overlapping footprints in {component_or_net} near "
            f"(x={location.x:.2f}mm, y={location.y:.2f}mm) until assembly courtyards no longer intersect."
        )
        return issue, fix, "Overlapping component bodies cause SMT placement collisions."

    if category == "npth_inside_courtyard":
        issue = f"Non-plated through hole (NPTH) lies inside component courtyard on {component_or_net}."
        fix = (
            f"Verify the NPTH at ({location.x:.2f}mm, {location.y:.2f}mm) is an intentional connector "
            "alignment boss; otherwise relocate the mounting hole outside the footprint courtyard."
        )
        return issue, fix, None

    if category in {"thermal_relief", "isolated_copper", "copper_sliver"}:
        issue = f"Copper pour manufacturability issue ({category.replace('_', ' ')}) on {component_or_net}."
        fix = (
            f"Adjust zone fill clearance/minimum width or add stitching vias on {component_or_net} ({loc_str}) "
            "and refill zones to eliminate acid traps or starved thermals."
        )
        return issue, fix, None

    issue = raw_desc or f"DRC violation ({category}) on {component_or_net}."
    fix = f"Inspect and adjust {component_or_net} ({loc_str}) to satisfy rule '{raw_desc}'."
    return issue, fix, None


def _build_surcharge_violations(
    geometry: PCBGeometrySummary,
    spec: FactoryProfileSpec,
    blocker_keys: set[tuple[str, float, float]],
) -> list[DFMViolation]:
    """Emit grouped, pinpoint COST_SURCHARGE violations for features in surcharge bands."""
    results: list[DFMViolation] = []
    limits = spec.limits

    # Group fine-line track segments by (net_name, layer, rounded_width) to prevent token flooding
    track_groups: dict[tuple[str, str, float], list[tuple[float, float]]] = defaultdict(list)
    for seg in geometry.all_tracks:
        if limits.min_track_width_mm <= seg.width_mm < spec.safe_track_width_mm:
            x, y = round(seg.start[0], 2), round(seg.start[1], 2)
            if ("track_width", x, y) in blocker_keys:
                continue
            track_groups[(seg.net_name or "", seg.layer, round(seg.width_mm, 4))].append((x, y))

    for (net_name, layer, width_mm), coords in sorted(track_groups.items()):
        x, y = coords[0]
        count = len(coords)
        count_suffix = f", {count} segments" if count > 1 else ""
        net_label = (
            f"Net {net_name} (Track{count_suffix})"
            if net_name
            else f"Track{f' ({count} segments)' if count > 1 else ''}"
        )
        results.append(
            DFMViolation(
                id="PENDING",
                severity="COST_SURCHARGE",
                category="track_width_surcharge",
                rule_code=f"{spec.profile_id}_surcharge_track_width",
                component_or_net=net_label,
                location_mm=LocationMM(x=x, y=y, layer=layer),
                measured_mm=width_mm,
                required_mm=spec.safe_track_width_mm,
                issue=(
                    f"Track width {width_mm:.3f}mm on {net_label} is manufacturable "
                    f"(>= {limits.min_track_width_mm:.3f}mm) but below recommended "
                    f"{spec.safe_track_width_mm:.2f}mm no-surcharge margin."
                ),
                fix_instruction=(
                    f"Increase track width on {net_label} (layer {layer} near x={x:.2f}mm, y={y:.2f}mm) "
                    f"from {width_mm:.3f}mm to >= {spec.safe_track_width_mm:.2f}mm to avoid "
                    f"{spec.layers}-layer fine-line surcharge (~$15)."
                ),
                cost_impact="Estimated +$15 fine-line/tight-tolerance engineering surcharge.",
            )
        )

    # Group tight mechanical via drills by (net_name, layer_pair, rounded_drill)
    via_groups: dict[tuple[str, str, float], list[tuple[float, float]]] = defaultdict(list)
    for via in geometry.vias:
        if limits.min_via_drill_mm <= via.drill_mm < spec.safe_via_drill_mm:
            x, y = round(via.at[0], 2), round(via.at[1], 2)
            if ("via_drill", x, y) in blocker_keys:
                continue
            layer_str = " - ".join(via.layers[:2]) if via.layers else "F.Cu - B.Cu"
            via_groups[(via.net_name or "", layer_str, round(via.drill_mm, 4))].append((x, y))

    for (net_name, layer_str, drill_mm), coords in sorted(via_groups.items()):
        x, y = coords[0]
        count = len(coords)
        count_suffix = f", {count} vias" if count > 1 else ""
        net_label = (
            f"Net {net_name} (Via{count_suffix})"
            if net_name
            else f"Via{f' ({count} vias)' if count > 1 else ''}"
        )
        results.append(
            DFMViolation(
                id="PENDING",
                severity="COST_SURCHARGE",
                category="via_drill_surcharge",
                rule_code=f"{spec.profile_id}_surcharge_via_drill",
                component_or_net=net_label,
                location_mm=LocationMM(x=x, y=y, layer=layer_str),
                measured_mm=drill_mm,
                required_mm=spec.safe_via_drill_mm,
                issue=(
                    f"Via drill {drill_mm:.3f}mm on {net_label} is within hard limit "
                    f"(>= {limits.min_via_drill_mm:.2f}mm) but below {spec.safe_via_drill_mm:.2f}mm "
                    "zero-surcharge mechanical drill tier."
                ),
                fix_instruction=(
                    f"Increase via drill on {net_label} near (x={x:.2f}mm, y={y:.2f}mm) from "
                    f"{drill_mm:.3f}mm to >= {spec.safe_via_drill_mm:.2f}mm (and outer pad >= "
                    f"{spec.safe_via_diameter_mm:.2f}mm) to eliminate small-via surcharge (~$20)."
                ),
                cost_impact="Estimated +$20 tight mechanical drill surcharge.",
            )
        )

    # Board envelope > 100mm x 100mm
    if geometry.outline_bbox is not None:
        w, h = geometry.width_mm, geometry.height_mm
        if w > limits.standard_max_board_width_mm or h > limits.standard_max_board_height_mm:
            results.append(
                DFMViolation(
                    id="PENDING",
                    severity="COST_SURCHARGE",
                    category="board_size_surcharge",
                    rule_code=f"{spec.profile_id}_max_promo_size",
                    component_or_net="Board Outline (Edge.Cuts)",
                    location_mm=LocationMM(
                        x=round(geometry.outline_bbox[0], 2),
                        y=round(geometry.outline_bbox[1], 2),
                        layer="Edge.Cuts",
                    ),
                    measured_mm=round(max(w, h), 2),
                    required_mm=limits.standard_max_board_width_mm,
                    issue=(
                        f"Board dimensions {w:.2f}mm x {h:.2f}mm exceed the "
                        f"{limits.standard_max_board_width_mm:.0f}mm x "
                        f"{limits.standard_max_board_height_mm:.0f}mm promo tier envelope."
                    ),
                    fix_instruction=(
                        f"Reduce Edge.Cuts outline from {w:.2f}mm x {h:.2f}mm to <= "
                        f"{limits.standard_max_board_width_mm:.0f}mm x "
                        f"{limits.standard_max_board_height_mm:.0f}mm to retain "
                        f"${spec.base_price_usd_5pcs:.0f}/5pcs prototype pricing."
                    ),
                    cost_impact="Exceeds 100x100mm prototype promo pricing; area-based surcharge applies.",
                )
            )

    # Non-standard FR4 thickness surcharge (allow ±0.10mm for real calculated multi-layer stackups)
    if geometry.board_thickness_mm is not None:
        if not any(
            abs(geometry.board_thickness_mm - std) <= 0.10
            for std in STANDARD_BOARD_THICKNESSES_MM
        ):
            results.append(
                DFMViolation(
                    id="PENDING",
                    severity="COST_SURCHARGE",
                    category="board_thickness_surcharge",
                    rule_code=f"{spec.profile_id}_standard_thickness",
                    component_or_net="Board Stackup",
                    location_mm=LocationMM(x=0.0, y=0.0, layer="Edge.Cuts"),
                    measured_mm=geometry.board_thickness_mm,
                    required_mm=1.6,
                    issue=(
                        f"Board thickness {geometry.board_thickness_mm:.2f}mm is outside standard "
                        "0.8/1.0/1.2/1.6mm prototype thicknesses."
                    ),
                    fix_instruction=(
                        f"Change board thickness from {geometry.board_thickness_mm:.2f}mm to 1.60mm "
                        "(or 0.8/1.0/1.2mm) in Board Setup to avoid non-standard laminate surcharge (~$18)."
                    ),
                    cost_impact="Estimated +$18 non-standard FR4 laminate thickness surcharge.",
                )
            )

    return results


def parse_drc_report(
    raw_report: dict[str, Any],
    *,
    pcb_path: str | Path,
    factory_profile: str = "jlcpcb_4layer",
    kicad_version: str | None = None,
    geometry: PCBGeometrySummary | None = None,
    max_violations: int = 100,
    include_warnings: bool = True,
) -> DFMReport:
    """Parse raw KiCad DRC JSON into a strict Pydantic DFMReport with fix instructions."""
    spec = get_profile_spec(factory_profile)
    pcb_file = Path(pcb_path)
    if geometry is None and pcb_file.is_file():
        geometry = inspect_pcb(pcb_file)

    raw_entries: list[dict[str, Any]] = []
    raw_entries.extend(raw_report.get("violations", []) or [])
    raw_entries.extend(raw_report.get("unconnected_items", []) or [])
    raw_entries.extend(raw_report.get("schematic_parity", []) or [])

    violations: list[DFMViolation] = []
    seen_dedup: set[tuple[str, str, str, float, float, str]] = set()
    blocker_keys: set[tuple[str, float, float]] = set()

    for entry in raw_entries:
        vtype = str(entry.get("type", "")).strip()
        if vtype in IGNORED_DRC_TYPES:
            continue

        raw_desc = str(entry.get("description", "")).strip()
        raw_sev = str(entry.get("severity", "error")).strip()
        items = entry.get("items") or []

        component_or_net = _extract_net_or_component(items)
        rule_name = _extract_rule_name(raw_desc, vtype or "drc_rule")
        category = _normalize_category(vtype, rule_name, component_or_net)
        severity = _map_severity(raw_sev, category)
        required_mm, measured_mm = _extract_measurements(raw_desc)

        primary_item = _select_primary_item(vtype, items)
        pos = primary_item.get("pos") or {}
        x = round(float(pos.get("x", 0.0)), 3)
        y = round(float(pos.get("y", 0.0)), 3)
        layer = _extract_layer(str(primary_item.get("description", "")))
        location = LocationMM(x=x, y=y, layer=layer)

        secondary_location: LocationMM | None = None
        for other in items:
            if other is primary_item:
                continue
            other_desc = str(other.get("description", ""))
            if "Edge.Cuts" in other_desc:
                continue
            opos = other.get("pos") or {}
            if "x" in opos and "y" in opos:
                secondary_location = LocationMM(
                    x=round(float(opos["x"]), 3),
                    y=round(float(opos["y"]), 3),
                    layer=_extract_layer(other_desc, default=layer),
                )
                break

        item_uuids = [
            str(it["uuid"])
            for it in items
            if isinstance(it, dict) and it.get("uuid")
        ]

        dedup_key = (severity, category, component_or_net, round(x, 2), round(y, 2), layer)
        if dedup_key in seen_dedup:
            continue
        seen_dedup.add(dedup_key)

        if severity == "BLOCKER":
            blocker_keys.add((category, round(x, 2), round(y, 2)))

        issue, fix_instruction, cost_impact = _build_fix_instruction(
            category=category,
            component_or_net=component_or_net,
            location=location,
            measured_mm=measured_mm,
            required_mm=required_mm,
            spec=spec,
            raw_desc=raw_desc,
        )

        violations.append(
            DFMViolation(
                id="PENDING",
                severity=severity,
                category=category,
                rule_code=rule_name,
                component_or_net=component_or_net,
                location_mm=location,
                secondary_location_mm=secondary_location,
                item_uuids=item_uuids,
                measured_mm=measured_mm,
                required_mm=required_mm,
                issue=issue,
                fix_instruction=fix_instruction,
                cost_impact=cost_impact,
            )
        )

    # Append geometry-derived grouped COST_SURCHARGE violations and cost_warnings
    cost_warnings = []
    if geometry is not None:
        violations.extend(_build_surcharge_violations(geometry, spec, blocker_keys))
        cost_warnings = evaluate_cost_triggers(geometry, spec)

    # Sort deterministically: BLOCKER -> COST_SURCHARGE -> WARNING, then category & coordinates
    sev_order = {"BLOCKER": 0, "COST_SURCHARGE": 1, "WARNING": 2}
    violations.sort(
        key=lambda v: (
            sev_order[v.severity],
            v.category,
            v.location_mm.layer,
            v.location_mm.x,
            v.location_mm.y,
        )
    )

    # Compute complete untruncated summary & category breakdown before optional warning filter / cap
    blockers = sum(1 for v in violations if v.severity == "BLOCKER")
    warnings = sum(1 for v in violations if v.severity == "WARNING")
    surcharges = sum(1 for v in violations if v.severity == "COST_SURCHARGE")
    category_breakdown = dict(sorted(Counter(v.category for v in violations).items(), key=lambda kv: (-kv[1], kv[0])))

    summary = DFMSummary(
        BLOCKER=blockers,
        WARNING=warnings,
        COST_SURCHARGE=surcharges,
        total=len(violations),
    )

    # Optional warning omission and context-window cap (always preserving BLOCKERs first)
    filtered = violations if include_warnings else [v for v in violations if v.severity != "WARNING"]
    truncated_count = 0
    if max_violations > 0 and len(filtered) > max_violations:
        truncated_count = len(filtered) - max_violations
        filtered = filtered[:max_violations]

    numbered = [
        v.model_copy(update={"id": f"DFM-{idx:03d}"})
        for idx, v in enumerate(filtered, start=1)
    ]

    return DFMReport(
        status="PASSED" if blockers == 0 else "FAILED",
        factory_profile=spec.profile_id,
        kicad_version=kicad_version or str(raw_report.get("kicad_version", "unknown")),
        pcb_file=str(pcb_path),
        summary=summary,
        category_breakdown=category_breakdown,
        truncated_count=truncated_count,
        violations=numbered,
        cost_warnings=cost_warnings,
    )
