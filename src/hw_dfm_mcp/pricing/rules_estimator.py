"""Factory capability registry and rule-based PCB cost/surcharge risk estimator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from hw_dfm_mcp.engine.sexpr import PCBGeometrySummary, inspect_pcb
from hw_dfm_mcp.schemas import (
    BoardDimensionsMM,
    CostRiskEstimate,
    CostTrigger,
    DesignMetrics,
    FactoryCapabilities,
    ManufacturingLimits,
)


_REPO_RULES_DIR = Path(__file__).resolve().parents[3] / "rules"
_PKG_RULES_DIR = Path(__file__).resolve().parents[1] / "rules"
RULES_DIR = _REPO_RULES_DIR if _REPO_RULES_DIR.is_dir() else _PKG_RULES_DIR

STANDARD_BOARD_THICKNESSES_MM = (0.8, 1.0, 1.2, 1.6)


@dataclass(frozen=True)
class FactoryProfileSpec:
    profile_id: str
    manufacturer: str
    display_name: str
    layers: int
    dru_filename: str
    limits: ManufacturingLimits
    surcharge_thresholds: dict[str, str]
    base_price_usd_5pcs: float
    safe_track_width_mm: float
    safe_via_drill_mm: float
    safe_via_diameter_mm: float
    per_sq_in_usd: float | None = None  # Non-None for area-priced fabs like OSH Park (3pcs)


FACTORY_PROFILES: dict[str, FactoryProfileSpec] = {
    "jlcpcb_2layer": FactoryProfileSpec(
        profile_id="jlcpcb_2layer",
        manufacturer="JLCPCB",
        display_name="JLCPCB Standard 2-Layer FR4 (1oz Cu)",
        layers=2,
        dru_filename="jlcpcb_2layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.127,
            min_clearance_mm=0.127,
            min_via_drill_mm=0.30,
            min_via_diameter_mm=0.50,
            min_annular_ring_mm=0.10,
            min_copper_to_edge_mm=0.30,
            min_hole_to_hole_mm=0.50,
            min_hole_to_copper_mm=0.25,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=100.0,
            standard_max_board_height_mm=100.0,
        ),
        surcharge_thresholds={
            "board_size": "Boards exceeding 100mm x 100mm lose the $2 5-piece promo tier and incur area-based pricing.",
            "fine_trace": "Tracks < 0.127mm (5 mil) are unsupported on standard 2-layer; 0.127mm-0.150mm is tight for 2oz copper.",
            "small_via": "Via drill < 0.30mm or diameter < 0.50mm triggers JLCPCB 2-layer small-via engineering surcharge (~$20+); 0.30/0.60mm is recommended.",
            "copper_to_edge": "Copper < 0.30mm from Edge.Cuts risks burr exposure or requires V-cut/routing review.",
        },
        base_price_usd_5pcs=2.0,
        safe_track_width_mm=0.15,
        safe_via_drill_mm=0.30,
        safe_via_diameter_mm=0.60,
    ),
    "jlcpcb_4layer": FactoryProfileSpec(
        profile_id="jlcpcb_4layer",
        manufacturer="JLCPCB",
        display_name="JLCPCB Standard 4-Layer FR4 (1oz outer / 0.5oz inner)",
        layers=4,
        dru_filename="jlcpcb_4layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.09,
            min_clearance_mm=0.09,
            min_via_drill_mm=0.20,
            min_via_diameter_mm=0.45,
            min_annular_ring_mm=0.10,
            min_copper_to_edge_mm=0.30,
            min_hole_to_hole_mm=0.50,
            min_hole_to_copper_mm=0.25,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=100.0,
            standard_max_board_height_mm=100.0,
        ),
        surcharge_thresholds={
            "board_size": "Boards exceeding 100mm x 100mm lose the $7 4-layer 5-piece promo tier and incur area-based pricing.",
            "fine_trace": "Tracks < 0.09mm (3.5 mil) violate standard 4-layer limits; tracks < 0.10mm (4 mil) risk fine-line surcharge or 2oz incompatibility.",
            "small_via": "Via drill < 0.20mm (or diameter < 0.45mm) requires microvia / special laser-drill process (+$50+); drill < 0.30mm may add tight-drill surcharge on non-promo orders.",
            "copper_to_edge": "Copper < 0.30mm from Edge.Cuts fails standard CNC routing margin.",
        },
        base_price_usd_5pcs=7.0,
        safe_track_width_mm=0.10,
        safe_via_drill_mm=0.30,
        safe_via_diameter_mm=0.50,
    ),
    "jlcpcb_6layer": FactoryProfileSpec(
        profile_id="jlcpcb_6layer",
        manufacturer="JLCPCB",
        display_name="JLCPCB Standard 6-Layer+ High-Density FR4 (ENIG + POFV)",
        layers=6,
        dru_filename="jlcpcb_6layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.09,
            min_clearance_mm=0.09,
            min_via_drill_mm=0.15,
            min_via_diameter_mm=0.35,
            min_annular_ring_mm=0.075,
            min_copper_to_edge_mm=0.30,
            min_hole_to_hole_mm=0.40,
            min_hole_to_copper_mm=0.20,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=100.0,
            standard_max_board_height_mm=100.0,
        ),
        surcharge_thresholds={
            "board_size": "Boards exceeding 100mm x 100mm incur area-based 6-layer pricing (50x50mm promo is $2; 100x100mm baseline ~$30).",
            "fine_trace": "Tracks < 0.09mm (3.5 mil) require special high-density fine-line process; >= 0.10mm recommended for standard yield.",
            "small_via": "6-layer+ standard includes free ENIG and Via-in-Pad (POFV) down to 0.15mm/0.35mm; < 0.15mm or blind/buried vias require HDI laser process (+$150+).",
            "copper_to_edge": "Copper < 0.30mm from Edge.Cuts fails standard CNC routing margin.",
        },
        base_price_usd_5pcs=30.0,
        safe_track_width_mm=0.10,
        safe_via_drill_mm=0.20,
        safe_via_diameter_mm=0.40,
    ),
    "pcbway_2layer": FactoryProfileSpec(
        profile_id="pcbway_2layer",
        manufacturer="PCBWay",
        display_name="PCBWay Standard 2-Layer FR4 (1oz Cu)",
        layers=2,
        dru_filename="pcbway_2layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.127,
            min_clearance_mm=0.127,
            min_via_drill_mm=0.30,
            min_via_diameter_mm=0.55,
            min_annular_ring_mm=0.125,
            min_copper_to_edge_mm=0.30,
            min_hole_to_hole_mm=0.50,
            min_hole_to_copper_mm=0.25,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=100.0,
            standard_max_board_height_mm=100.0,
        ),
        surcharge_thresholds={
            "board_size": "Boards exceeding 100mm x 100mm move out of the $5/5pcs prototype tier.",
            "fine_trace": "Tracks < 0.152mm (6 mil) incur PCBWay fine-line surcharge; < 0.127mm (5 mil) requires special capability.",
            "small_via": "Via drill < 0.30mm or diameter < 0.55mm triggers PCBWay small-via surcharge.",
            "copper_to_edge": "Copper < 0.30mm from Edge.Cuts risks routing exposure.",
        },
        base_price_usd_5pcs=5.0,
        safe_track_width_mm=0.152,
        safe_via_drill_mm=0.30,
        safe_via_diameter_mm=0.60,
    ),
    "pcbway_4layer": FactoryProfileSpec(
        profile_id="pcbway_4layer",
        manufacturer="PCBWay",
        display_name="PCBWay Standard 4-Layer FR4 (1oz outer / 0.5oz inner)",
        layers=4,
        dru_filename="pcbway_4layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.10,
            min_clearance_mm=0.10,
            min_via_drill_mm=0.20,
            min_via_diameter_mm=0.45,
            min_annular_ring_mm=0.10,
            min_copper_to_edge_mm=0.30,
            min_hole_to_hole_mm=0.50,
            min_hole_to_copper_mm=0.25,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=100.0,
            standard_max_board_height_mm=100.0,
        ),
        surcharge_thresholds={
            "board_size": "Boards exceeding 100mm x 100mm move out of the $30/5pcs 4-layer baseline.",
            "fine_trace": "Tracks < 0.152mm (6 mil) trigger fine-line pricing; < 0.10mm (4 mil) requires special process.",
            "small_via": "Via drill < 0.30mm adds small-drill fee; < 0.20mm requires laser microvia.",
            "copper_to_edge": "Copper < 0.30mm from Edge.Cuts fails CNC routing clearance.",
        },
        base_price_usd_5pcs=30.0,
        safe_track_width_mm=0.152,
        safe_via_drill_mm=0.30,
        safe_via_diameter_mm=0.55,
    ),
    "oshpark_2layer": FactoryProfileSpec(
        profile_id="oshpark_2layer",
        manufacturer="OSH Park",
        display_name="OSH Park 2-Layer FR4 Prototype (US Fab, ENIG Included)",
        layers=2,
        dru_filename="oshpark_2layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.1524,
            min_clearance_mm=0.1524,
            min_via_drill_mm=0.254,
            min_via_diameter_mm=0.508,
            min_annular_ring_mm=0.127,
            min_copper_to_edge_mm=0.381,
            min_hole_to_hole_mm=0.381,
            min_hole_to_copper_mm=0.254,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=300.0,
            standard_max_board_height_mm=300.0,
        ),
        surcharge_thresholds={
            "board_size": "Flat $5.00 per square inch for 3 boards (ENIG + US shipping included; no 100x100mm cliff).",
            "fine_trace": "Strict 6 mil (0.1524mm) minimum trace/space; narrower features fail fabrication.",
            "small_via": "Strict 10 mil (0.254mm) minimum drill and 5 mil (0.127mm) annular ring.",
            "copper_to_edge": "Strict 15 mil (0.381mm) copper-to-edge keepout required for routing tabs.",
        },
        base_price_usd_5pcs=5.0,
        safe_track_width_mm=0.1524,
        safe_via_drill_mm=0.254,
        safe_via_diameter_mm=0.508,
        per_sq_in_usd=5.0,
    ),
    "oshpark_4layer": FactoryProfileSpec(
        profile_id="oshpark_4layer",
        manufacturer="OSH Park",
        display_name="OSH Park 4-Layer FR408HR Prototype (US Fab, ENIG Included)",
        layers=4,
        dru_filename="oshpark_4layer.kicad_dru",
        limits=ManufacturingLimits(
            min_track_width_mm=0.127,
            min_clearance_mm=0.127,
            min_via_drill_mm=0.254,
            min_via_diameter_mm=0.4572,
            min_annular_ring_mm=0.1016,
            min_copper_to_edge_mm=0.381,
            min_hole_to_hole_mm=0.381,
            min_hole_to_copper_mm=0.254,
            min_solder_mask_bridge_mm=0.10,
            min_silkscreen_width_mm=0.15,
            min_silkscreen_height_mm=1.00,
            standard_max_board_width_mm=300.0,
            standard_max_board_height_mm=300.0,
        ),
        surcharge_thresholds={
            "board_size": "Flat $10.00 per square inch for 3 boards (FR408HR + ENIG + US shipping included).",
            "fine_trace": "Strict 5 mil (0.127mm) minimum trace/space.",
            "small_via": "Strict 10 mil (0.254mm) minimum drill and 4 mil (0.1016mm) annular ring.",
            "copper_to_edge": "Strict 15 mil (0.381mm) copper-to-edge keepout.",
        },
        base_price_usd_5pcs=10.0,
        safe_track_width_mm=0.127,
        safe_via_drill_mm=0.254,
        safe_via_diameter_mm=0.4572,
        per_sq_in_usd=10.0,
    ),
}


def get_profile_spec(factory_profile: str) -> FactoryProfileSpec:
    """Resolve a factory profile name or raise ValueError with valid options."""
    key = factory_profile.strip().lower()
    if key not in FACTORY_PROFILES:
        valid = ", ".join(sorted(FACTORY_PROFILES))
        raise ValueError(
            f"Unknown factory_profile '{factory_profile}'. Supported profiles: {valid}"
        )
    return FACTORY_PROFILES[key]


def resolve_dru_path(factory_profile: str) -> Path:
    """Return the absolute path to the .kicad_dru file for the given profile."""
    spec = get_profile_spec(factory_profile)
    dru_path = RULES_DIR / spec.dru_filename
    if not dru_path.is_file():
        raise FileNotFoundError(
            f"Factory DRU rules file not found for '{factory_profile}': {dru_path}"
        )
    return dru_path


def get_factory_capabilities_model(factory_profile: str = "jlcpcb_4layer") -> FactoryCapabilities:
    """Build the Pydantic FactoryCapabilities response for a factory profile."""
    spec = get_profile_spec(factory_profile)
    dru_path = RULES_DIR / spec.dru_filename
    return FactoryCapabilities(
        profile_id=spec.profile_id,
        manufacturer=spec.manufacturer,
        display_name=spec.display_name,
        layers=spec.layers,
        standard_limits=spec.limits,
        surcharge_thresholds=dict(spec.surcharge_thresholds),
        dru_file=str(dru_path),
        available_profiles=sorted(FACTORY_PROFILES),
    )


def evaluate_cost_triggers(
    summary: PCBGeometrySummary,
    spec: FactoryProfileSpec,
    layers_requested: int | None = None,
) -> list[CostTrigger]:
    """Detect rule-based manufacturing cost and surcharge triggers from PCB geometry."""
    triggers: list[CostTrigger] = []
    limits = spec.limits

    # 1. Layer count mismatch or >4 layer tier
    detected_layers = len(summary.copper_layers)
    req_layers = layers_requested if layers_requested is not None else spec.layers
    if detected_layers > 0 and detected_layers != req_layers:
        triggers.append(
            CostTrigger(
                code="LAYER_COUNT_MISMATCH",
                severity="WARNING",
                title="Declared PCB copper layers differ from requested manufacturing stackup",
                measured=f"{detected_layers} copper layers in .kicad_pcb",
                threshold=f"{req_layers} layers requested ({spec.profile_id})",
                estimated_surcharge_usd=0.0,
                mitigation=(
                    f"Align board stackup in Board Setup or select the matching "
                    f"factory profile (e.g., jlcpcb_{detected_layers}layer)."
                ),
            )
        )
    if req_layers > 6:
        triggers.append(
            CostTrigger(
                code="HIGH_LAYER_COUNT",
                severity="COST_SURCHARGE",
                title="8+ layer stackup requires higher-tier multilayer fabrication pricing",
                measured=f"{req_layers} layers",
                threshold="<= 6 layers for standard prototype tier",
                estimated_surcharge_usd=65.0,
                mitigation="Consolidate routing to 6 or 4 layers if BGA breakout and impedance targets allow.",
            )
        )
    elif req_layers > 4 and spec.layers <= 4:
        triggers.append(
            CostTrigger(
                code="HIGH_LAYER_COUNT",
                severity="COST_SURCHARGE",
                title="6-layer stackup uses higher base fabrication tier than 4-layer",
                measured=f"{req_layers} layers",
                threshold="<= 4 layers for $7 prototype tier",
                estimated_surcharge_usd=23.0,
                mitigation="Use the jlcpcb_6layer profile (includes ENIG + POFV) or consolidate to 4 layers.",
            )
        )

    # 2. Board size > 100mm x 100mm
    if summary.outline_bbox is not None:
        w, h = summary.width_mm, summary.height_mm
        if w > limits.standard_max_board_width_mm or h > limits.standard_max_board_height_mm:
            area_cm2 = (w * h) / 100.0
            extra_area = max(0.0, area_cm2 - 100.0)
            surcharge = round(10.0 + extra_area * 0.12, 2)
            triggers.append(
                CostTrigger(
                    code="BOARD_SIZE_OVER_100MM",
                    severity="COST_SURCHARGE",
                    title="Board exceeds 100mm x 100mm standard prototype envelope",
                    measured=f"{w:.2f}mm x {h:.2f}mm ({area_cm2:.1f} cm^2)",
                    threshold=(
                        f"<= {limits.standard_max_board_width_mm:.0f}mm x "
                        f"{limits.standard_max_board_height_mm:.0f}mm"
                    ),
                    estimated_surcharge_usd=surcharge,
                    mitigation=(
                        "Shrink Edge.Cuts outline within 100mm x 100mm to qualify for "
                        f"JLCPCB ${spec.base_price_usd_5pcs:.0f}/5pcs prototype pricing."
                    ),
                )
            )
    else:
        triggers.append(
            CostTrigger(
                code="MISSING_BOARD_OUTLINE",
                severity="BLOCKER",
                title="No closed Edge.Cuts board outline found",
                measured="0 Edge.Cuts primitives",
                threshold="Closed Edge.Cuts outline required",
                estimated_surcharge_usd=0.0,
                mitigation="Add a closed Edge.Cuts rectangle or polygon defining board dimensions.",
            )
        )

    # 3. Fine trace width (straight segments + curved arcs)
    track_widths = [s.width_mm for s in summary.all_tracks]
    if track_widths:
        min_w = min(track_widths)
        if min_w < limits.min_track_width_mm:
            triggers.append(
                CostTrigger(
                    code="TRACK_WIDTH_BELOW_STANDARD",
                    severity="BLOCKER",
                    title="Track width below factory standard minimum",
                    measured=f"{min_w:.3f}mm",
                    threshold=f">= {limits.min_track_width_mm:.3f}mm ({spec.profile_id})",
                    estimated_surcharge_usd=40.0,
                    mitigation=(
                        f"Increase minimum track width from {min_w:.3f}mm to >= "
                        f"{spec.safe_track_width_mm:.2f}mm (hard limit {limits.min_track_width_mm:.3f}mm) "
                        "to pass standard fabrication with zero special-process surcharge."
                    ),
                )
            )
        elif min_w < spec.safe_track_width_mm:
            triggers.append(
                CostTrigger(
                    code="FINE_TRACK_SURCHARGE_RISK",
                    severity="COST_SURCHARGE",
                    title="Track width in tight fine-line margin band",
                    measured=f"{min_w:.3f}mm",
                    threshold=f">= {spec.safe_track_width_mm:.2f}mm recommended no-surcharge margin",
                    estimated_surcharge_usd=15.0,
                    mitigation=(
                        f"Widen traces from {min_w:.3f}mm to >= {spec.safe_track_width_mm:.2f}mm "
                        "to maintain 2oz-compatible margin and avoid fine-line engineering fees."
                    ),
                )
            )

    # 4. Small via drill / diameter / annular ring
    if summary.vias:
        min_drill = min(v.drill_mm for v in summary.vias)
        min_diam = min(v.size_mm for v in summary.vias)
        min_ar = min(v.annular_ring_mm for v in summary.vias)

        if min_drill < limits.min_via_drill_mm:
            triggers.append(
                CostTrigger(
                    code="VIA_DRILL_BELOW_STANDARD",
                    severity="BLOCKER",
                    title="Via drill smaller than standard mechanical drill limit",
                    measured=f"{min_drill:.3f}mm drill",
                    threshold=f">= {limits.min_via_drill_mm:.2f}mm ({spec.profile_id})",
                    estimated_surcharge_usd=50.0,
                    mitigation=(
                        f"Increase via drill from {min_drill:.3f}mm to >= {limits.min_via_drill_mm:.2f}mm "
                        f"(recommended {spec.safe_via_drill_mm:.2f}mm) and via diameter to >= "
                        f"{limits.min_via_diameter_mm:.2f}mm."
                    ),
                )
            )
        elif min_drill < spec.safe_via_drill_mm:
            triggers.append(
                CostTrigger(
                    code="SMALL_VIA_DRILL_SURCHARGE",
                    severity="COST_SURCHARGE",
                    title="Small mechanical via drill (< 0.30mm) may trigger tight-drill surcharge",
                    measured=f"{min_drill:.3f}mm drill",
                    threshold=f">= {spec.safe_via_drill_mm:.2f}mm zero-surcharge via drill",
                    estimated_surcharge_usd=20.0,
                    mitigation=(
                        f"Increase via drill from {min_drill:.3f}mm to >= {spec.safe_via_drill_mm:.2f}mm "
                        f"(pad >= {spec.safe_via_diameter_mm:.2f}mm) to avoid small-via surcharges."
                    ),
                )
            )

        if min_diam < limits.min_via_diameter_mm:
            triggers.append(
                CostTrigger(
                    code="VIA_DIAMETER_BELOW_STANDARD",
                    severity="BLOCKER",
                    title="Via outer pad diameter below factory minimum",
                    measured=f"{min_diam:.3f}mm diameter",
                    threshold=f">= {limits.min_via_diameter_mm:.2f}mm ({spec.profile_id})",
                    estimated_surcharge_usd=25.0,
                    mitigation=(
                        f"Increase via outer diameter from {min_diam:.3f}mm to >= "
                        f"{limits.min_via_diameter_mm:.2f}mm."
                    ),
                )
            )

        if min_ar < limits.min_annular_ring_mm - 1e-6:
            triggers.append(
                CostTrigger(
                    code="VIA_ANNULAR_RING_TIGHT",
                    severity="BLOCKER",
                    title="Via annular ring below factory breakout minimum",
                    measured=f"{min_ar:.3f}mm annular ring",
                    threshold=f">= {limits.min_annular_ring_mm:.3f}mm",
                    estimated_surcharge_usd=20.0,
                    mitigation=(
                        f"Increase via outer pad diameter so (size - drill)/2 >= "
                        f"{limits.min_annular_ring_mm:.3f}mm."
                    ),
                )
            )

    # 5. Through-hole pad drill < profile min (0.25mm on 6L+, 0.30mm on 2L/4L)
    min_pad_drill_limit = 0.25 if spec.layers >= 6 else 0.30
    if summary.min_pad_drill_mm is not None and summary.min_pad_drill_mm < min_pad_drill_limit:
        triggers.append(
            CostTrigger(
                code="PAD_DRILL_BELOW_STANDARD",
                severity="BLOCKER",
                title=f"Through-hole pad drill smaller than standard {min_pad_drill_limit:.2f}mm mechanical limit",
                measured=f"{summary.min_pad_drill_mm:.3f}mm pad drill",
                threshold=f">= {min_pad_drill_limit:.2f}mm standard PTH drill",
                estimated_surcharge_usd=30.0,
                mitigation=(
                    f"Increase through-hole pad drill diameter to >= {min_pad_drill_limit:.2f}mm "
                    f"(and pad outer diameter >= {min_pad_drill_limit + 0.30:.2f}mm)."
                ),
            )
        )

    # 5b. Blind / buried / microvias (HDI process surcharge)
    if summary.blind_or_micro_via_count > 0:
        triggers.append(
            CostTrigger(
                code="BLIND_OR_MICRO_VIA_HDI",
                severity="BLOCKER",
                title="Blind/buried or laser microvias require high-cost HDI fabrication process",
                measured=f"{summary.blind_or_micro_via_count} blind/micro vias",
                threshold="Through-hole vias only for standard prototype process",
                estimated_surcharge_usd=150.0,
                mitigation="Replace blind/micro vias with through-hole vias (0.15/0.35mm POFV on 6L+ or 0.20/0.45mm on 4L) to stay on standard fabrication.",
            )
        )

    # 6. Non-standard board thickness (standard nominal thicknesses: 0.8, 1.0, 1.2, 1.6 mm ±0.10mm)
    if summary.board_thickness_mm is not None:
        if not any(abs(summary.board_thickness_mm - std) <= 0.10 for std in STANDARD_BOARD_THICKNESSES_MM):
            triggers.append(
                CostTrigger(
                    code="NON_STANDARD_THICKNESS",
                    severity="COST_SURCHARGE",
                    title="Non-standard FR4 board thickness incurs material surcharge",
                    measured=f"{summary.board_thickness_mm:.2f}mm board thickness",
                    threshold="Standard thicknesses: 0.8, 1.0, 1.2, or 1.6 mm",
                    estimated_surcharge_usd=18.0,
                    mitigation="Change Board Setup -> Physical Stackup thickness to 1.6mm (or 0.8/1.0/1.2mm) for standard prototype pricing.",
                )
            )

    return triggers


def estimate_cost_risk(
    pcb_path: str | Path,
    layers: int = 4,
    factory_profile: str | None = None,
) -> CostRiskEstimate:
    """Compute a structured cost and manufacturability risk estimate for a .kicad_pcb."""
    path = Path(pcb_path)
    if not path.is_file():
        raise FileNotFoundError(f"PCB file not found: {path}")

    if factory_profile:
        profile_id = factory_profile.strip().lower()
    elif layers <= 2:
        profile_id = "jlcpcb_2layer"
    elif layers <= 4:
        profile_id = "jlcpcb_4layer"
    else:
        profile_id = "jlcpcb_6layer"
    spec = get_profile_spec(profile_id)
    summary = inspect_pcb(path)
    triggers = evaluate_cost_triggers(summary, spec, layers_requested=layers)

    track_widths = [s.width_mm for s in summary.all_tracks]
    via_drills = [v.drill_mm for v in summary.vias]
    via_diams = [v.size_mm for v in summary.vias]
    via_ars = [v.annular_ring_mm for v in summary.vias]

    w = summary.width_mm
    h = summary.height_mm
    area_cm2 = round((w * h) / 100.0, 2) if summary.outline_bbox else 0.0

    # Compute base price (per-sq-inch for area-priced fabs like OSH Park, flat promo baseline otherwise)
    if spec.per_sq_in_usd is not None and area_cm2 > 0:
        area_sq_in = area_cm2 / 6.4516
        base_price = round(max(1.0, area_sq_in * spec.per_sq_in_usd), 2)
    else:
        base_price = spec.base_price_usd_5pcs

    has_blocker = any(t.severity == "BLOCKER" for t in triggers)
    has_surcharge = any(t.severity == "COST_SURCHARGE" for t in triggers)
    total_surcharge = round(sum(t.estimated_surcharge_usd for t in triggers), 2)

    if has_blocker:
        risk_level = "HIGH"
        estimated_tier = "UNMANUFACTURABLE_STANDARD"
    elif has_surcharge:
        risk_level = "MEDIUM"
        estimated_tier = "EXTENDED_SURCHARGE"
    else:
        risk_level = "LOW"
        estimated_tier = "STANDARD_PROTOTYPE"

    pricing_basis = (
        f"3pcs ENIG area-based estimate (${spec.per_sq_in_usd:.0f}/sq.in)"
        if spec.per_sq_in_usd is not None
        else "5pcs FR4 1.6mm HASL baseline"
    )
    notes = [
        f"Prices are heuristic rule-based prototype estimates ({pricing_basis}) for DFM cost-risk triage, not binding factory quotes.",
        f"Evaluated against {spec.display_name} public design thresholds.",
    ]
    if layers not in (2, 4, 6):
        notes.append(
            f"Requested {layers} layers; evaluated baseline limits using {profile_id} plus layer-count surcharge rules."
        )

    return CostRiskEstimate(
        pcb_file=str(path),
        layers_requested=layers,
        detected_copper_layers=len(summary.copper_layers),
        factory_profile=profile_id,
        board_dimensions_mm=BoardDimensionsMM(
            width_mm=w,
            height_mm=h,
            area_cm2=area_cm2,
            outline_found=summary.outline_bbox is not None,
        ),
        design_metrics=DesignMetrics(
            min_track_width_mm=round(min(track_widths), 4) if track_widths else None,
            min_via_drill_mm=round(min(via_drills), 4) if via_drills else None,
            min_via_diameter_mm=round(min(via_diams), 4) if via_diams else None,
            min_annular_ring_mm=round(min(via_ars), 4) if via_ars else None,
            track_segment_count=len(summary.segments),
            arc_track_count=len(summary.arc_tracks),
            via_count=len(summary.vias),
            blind_or_micro_via_count=summary.blind_or_micro_via_count,
            zone_count=summary.zone_count,
            footprint_count=summary.footprint_count,
            pad_count=summary.pad_count,
            tht_pad_count=summary.tht_pad_count,
            min_pad_drill_mm=round(summary.min_pad_drill_mm, 4) if summary.min_pad_drill_mm else None,
            board_thickness_mm=summary.board_thickness_mm,
        ),
        risk_level=risk_level,
        estimated_tier=estimated_tier,
        estimated_base_price_usd_5pcs=base_price,
        estimated_surcharge_usd=total_surcharge,
        estimated_total_usd_5pcs=round(base_price + total_surcharge, 2),
        surcharge_triggers=triggers,
        notes=notes,
    )
