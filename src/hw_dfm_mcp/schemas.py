"""Strict Pydantic v2 schemas for the Agent-Native Hardware DFM MCP Server."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


Severity = Literal["BLOCKER", "WARNING", "COST_SURCHARGE"]
ValidationStatus = Literal["PASSED", "FAILED"]
CostRiskLevel = Literal["LOW", "MEDIUM", "HIGH"]
PricingTier = Literal[
    "STANDARD_PROTOTYPE",
    "EXTENDED_SURCHARGE",
    "UNMANUFACTURABLE_STANDARD",
]


class LocationMM(BaseModel):
    """Physical PCB coordinates in millimeters and layer identifier."""

    x: float = Field(..., description="X coordinate in mm on the KiCad PCB grid.")
    y: float = Field(..., description="Y coordinate in mm on the KiCad PCB grid.")
    layer: str = Field(..., description="KiCad layer name, e.g., 'F.Cu', 'B.Cu', 'In1.Cu', 'Edge.Cuts'.")


class DFMViolation(BaseModel):
    """Single actionable DFM/DRC finding translated for AI agent self-correction."""

    id: str = Field(..., description="Stable violation ID within the report, e.g., 'DFM-001'.")
    severity: Severity = Field(..., description="BLOCKER fails fabrication; COST_SURCHARGE adds factory fees; WARNING is advisory.")
    category: str = Field(..., description="Normalized DFM category (e.g., 'track_width', 'via_drill', 'clearance', 'edge_clearance').")
    rule_code: str = Field(..., description="Underlying KiCad DRC type or custom DRU rule identifier.")
    component_or_net: str = Field(..., description="Affected net, footprint, pad, track, or via identifier.")
    location_mm: LocationMM = Field(..., description="Exact physical coordinate and layer of the primary offending item.")
    secondary_location_mm: LocationMM | None = Field(
        default=None,
        description="Coordinate and layer of the second interacting item for pairwise violations (e.g., clearance, hole_to_hole).",
    )
    item_uuids: list[str] = Field(
        default_factory=list,
        description="KiCad item UUIDs involved in this violation for deterministic surgical S-expression patching.",
    )
    measured_mm: float | None = Field(default=None, description="Measured feature value in mm when extractable.")
    required_mm: float | None = Field(default=None, description="Factory minimum/limit value in mm when applicable.")
    issue: str = Field(..., description="Concise machine- and human-readable problem summary.")
    fix_instruction: str = Field(..., description="Explicit physical repair instruction an agent can apply to the .kicad_pcb file.")
    cost_impact: str | None = Field(default=None, description="Rough manufacturing cost/surcharge impact when relevant.")


class DFMSummary(BaseModel):
    """Aggregate violation counts by severity."""

    BLOCKER: int = Field(default=0, ge=0, description="Number of hard manufacturability blockers.")
    WARNING: int = Field(default=0, ge=0, description="Number of non-blocking DFM warnings.")
    COST_SURCHARGE: int = Field(default=0, ge=0, description="Number of rules triggering factory surcharges.")
    total: int = Field(default=0, ge=0, description="Total number of findings in violations.")


class CostTrigger(BaseModel):
    """Rule-based factory cost or surcharge trigger."""

    code: str = Field(..., description="Short machine-readable trigger code.")
    severity: Severity = Field(..., description="BLOCKER if outside standard process, COST_SURCHARGE if extra fee applies, WARNING if borderline.")
    title: str = Field(..., description="Short description of the cost trigger.")
    measured: str = Field(..., description="Observed design measurement.")
    threshold: str = Field(..., description="Factory standard pricing threshold.")
    estimated_surcharge_usd: float = Field(default=0.0, ge=0.0, description="Rough additive surcharge estimate in USD (for 5pcs prototype baseline).")
    mitigation: str = Field(..., description="Concrete design change to eliminate or reduce the surcharge.")


class DFMReport(BaseModel):
    """Top-level Agent-First output contract for validate_pcb_dfm."""

    status: ValidationStatus = Field(..., description="PASSED when BLOCKER == 0, otherwise FAILED.")
    factory_profile: str = Field(..., description="Factory capability profile applied during validation.")
    kicad_version: str = Field(..., description="Exact kicad-cli version used for headless DRC.")
    pcb_file: str = Field(..., description="Path or filename of the inspected .kicad_pcb design.")
    summary: DFMSummary = Field(..., description="Full untruncated counts of BLOCKER, WARNING, and COST_SURCHARGE violations.")
    category_breakdown: dict[str, int] = Field(
        default_factory=dict,
        description="Full per-category counts across all findings before truncation.",
    )
    truncated_count: int = Field(
        default=0,
        ge=0,
        description="Number of lower-priority violations omitted due to max_violations limit.",
    )
    violations: list[DFMViolation] = Field(default_factory=list, description="Prioritized actionable DFM violations with physical fix instructions.")
    cost_warnings: list[CostTrigger] = Field(default_factory=list, description="Rough cost/surcharge triggers detected on the board.")


class ManufacturingLimits(BaseModel):
    """Public standard process limits for a factory profile (in mm)."""

    min_track_width_mm: float
    min_clearance_mm: float
    min_via_drill_mm: float
    min_via_diameter_mm: float
    min_annular_ring_mm: float
    min_copper_to_edge_mm: float
    min_hole_to_hole_mm: float
    min_hole_to_copper_mm: float
    min_solder_mask_bridge_mm: float
    min_silkscreen_width_mm: float
    min_silkscreen_height_mm: float
    standard_max_board_width_mm: float
    standard_max_board_height_mm: float


class FactoryCapabilities(BaseModel):
    """Structured output contract for get_factory_capabilities."""

    profile_id: str
    manufacturer: str
    display_name: str
    layers: int
    standard_limits: ManufacturingLimits
    surcharge_thresholds: dict[str, str]
    dru_file: str
    available_profiles: list[str]


class BoardDimensionsMM(BaseModel):
    """PCB outline bounding box derived from Edge.Cuts."""

    width_mm: float
    height_mm: float
    area_cm2: float
    outline_found: bool = True


class DesignMetrics(BaseModel):
    """Physical feature statistics extracted directly from the .kicad_pcb file."""

    min_track_width_mm: float | None = None
    min_via_drill_mm: float | None = None
    min_via_diameter_mm: float | None = None
    min_annular_ring_mm: float | None = None
    track_segment_count: int = 0
    arc_track_count: int = 0
    via_count: int = 0
    blind_or_micro_via_count: int = 0
    zone_count: int = 0
    footprint_count: int = 0
    pad_count: int = 0
    tht_pad_count: int = 0
    min_pad_drill_mm: float | None = None
    board_thickness_mm: float | None = None


class CostRiskEstimate(BaseModel):
    """Structured output contract for estimate_dfm_cost_risk."""

    pcb_file: str
    layers_requested: int
    detected_copper_layers: int
    factory_profile: str
    board_dimensions_mm: BoardDimensionsMM
    design_metrics: DesignMetrics
    risk_level: CostRiskLevel
    estimated_tier: PricingTier
    estimated_base_price_usd_5pcs: float
    estimated_surcharge_usd: float
    estimated_total_usd_5pcs: float
    surcharge_triggers: list[CostTrigger] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class FabPackageResult(BaseModel):
    """Structured output contract for export_fab_package (Gerber + Excellon Drill + ZIP)."""

    status: Literal["EXPORTED", "BLOCKED_BY_DFM"]
    pcb_file: str
    factory_profile: str
    kicad_version: str
    dfm_status: ValidationStatus
    dfm_blockers: int = Field(default=0, ge=0)
    output_dir: str | None = None
    zip_path: str | None = None
    copper_layers_exported: list[str] = Field(default_factory=list)
    gerber_files: list[str] = Field(default_factory=list)
    drill_files: list[str] = Field(default_factory=list)
    missing_expected_layers: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class BOMLineItem(BaseModel):
    """Consolidated Bill of Materials line grouped by (value, footprint, part_number)."""

    comment: str = Field(..., description="Component value / description (e.g., '100nF', 'RP2040').")
    designators: list[str] = Field(..., description="Sorted component reference designators (e.g., ['C1', 'C2']).")
    quantity: int = Field(..., ge=1)
    footprint: str = Field(..., description="KiCad footprint library identifier.")
    part_number: str | None = Field(default=None, description="LCSC or MPN part number if embedded in footprint properties.")
    mount_type: Literal["smd", "through_hole", "mixed", "virtual"] = "smd"
    jlcpcb_tier: Literal["BASIC", "EXTENDED", "UNKNOWN"] = Field(
        default="UNKNOWN",
        description="JLCPCB SMT library classification: BASIC ($0 feeder fee), EXTENDED ($3 feeder fee), or UNKNOWN.",
    )
    feeder_fee_usd: float = Field(
        default=0.0,
        ge=0.0,
        description="Estimated per-unique-part SMT feeder setup surcharge in USD ($3.00 for JLCPCB Extended parts).",
    )
    suggested_basic_part: str | None = Field(
        default=None,
        description="Drop-in JLCPCB Basic LCSC part suggestion to eliminate Extended feeder fees when available.",
    )


class PCBAFinding(BaseModel):
    """Actionable SMT/THT assembly manufacturability or cost finding."""

    id: str = Field(..., description="Stable finding ID, e.g., 'PCBA-001'.")
    severity: Severity
    code: str = Field(..., description="Machine-readable PCBA check code (e.g., 'DOUBLE_SIDED_SMT', 'MISSING_FIDUCIALS').")
    component: str = Field(..., description="Affected component reference or assembly scope.")
    issue: str
    fix_instruction: str
    cost_impact: str | None = None


class PCBAReport(BaseModel):
    """Structured output contract for analyze_pcba_assembly (PCBA DFM + BOM/CPL export)."""

    status: ValidationStatus = Field(..., description="PASSED when BLOCKER == 0, otherwise FAILED.")
    pcb_file: str
    kicad_version: str | None = None
    total_components: int = Field(default=0, ge=0)
    unique_bom_lines: int = Field(default=0, ge=0)
    smd_count: int = Field(default=0, ge=0)
    tht_count: int = Field(default=0, ge=0)
    dnp_count: int = Field(default=0, ge=0)
    top_side_smd_count: int = Field(default=0, ge=0)
    bottom_side_smd_count: int = Field(default=0, ge=0)
    assembly_sides: Literal["NONE", "TOP_ONLY", "BOTTOM_ONLY", "DOUBLE_SIDED"] = "NONE"
    basic_part_count: int = Field(
        default=0,
        ge=0,
        description="Unique BOM lines matched to JLCPCB Basic SMT catalog ($0 feeder fee).",
    )
    extended_part_count: int = Field(
        default=0,
        ge=0,
        description="Unique BOM lines classified as JLCPCB Extended SMT parts ($3 feeder setup fee each).",
    )
    estimated_extended_feeder_fee_usd: float = Field(
        default=0.0,
        ge=0.0,
        description="Estimated JLCPCB Extended feeder loading surcharge ($3.00 per unique Extended SMT part).",
    )
    summary: DFMSummary
    findings: list[PCBAFinding] = Field(default_factory=list)
    bom: list[BOMLineItem] = Field(default_factory=list)
    bom_csv_path: str | None = None
    cpl_csv_path: str | None = None
    notes: list[str] = Field(default_factory=list)


class MechanicalDimensionsMM(BaseModel):
    """3D bounding box, volume, and surface area of a mechanical CAD model."""

    width_mm: float
    depth_mm: float
    height_mm: float
    volume_cm3: float | None = None
    surface_area_cm2: float | None = None


class MechanicalMetrics(BaseModel):
    """Geometric DFM metrics extracted from STL mesh or STEP B-Rep."""

    format: Literal["stl_binary", "stl_ascii", "step"]
    triangle_count: int = 0
    is_watertight: bool | None = None
    open_boundary_edges: int = 0
    min_wall_thickness_mm: float | None = None
    min_cylinder_radius_mm: float | None = None
    sharp_internal_vertical_edges: int = 0
    overhang_area_ratio: float | None = None
    freecad_used: bool = False


class PCBFitCheck(BaseModel):
    """Mechanical clearance check between a KiCad PCB and an enclosure model."""

    pcb_file: str
    pcb_dimensions_mm: tuple[float, float, float]
    enclosure_outer_mm: tuple[float, float, float]
    estimated_interior_mm: tuple[float, float]
    min_side_clearance_mm: float
    fits: bool
    note: str


class MechanicalViolation(BaseModel):
    """Actionable CNC / 3D printing / enclosure interference finding."""

    id: str = Field(..., description="Stable violation ID, e.g., 'MECH-001'.")
    severity: Severity
    category: str = Field(..., description="Normalized mechanical DFM category (e.g., 'thin_wall', 'sharp_internal_corner', 'non_manifold_mesh', 'pcb_interference').")
    measured_mm: float | None = None
    required_mm: float | None = None
    issue: str
    fix_instruction: str
    cost_impact: str | None = None


class MechanicalDFMReport(BaseModel):
    """Structured Agent-First output contract for validate_mechanical_dfm."""

    status: ValidationStatus = Field(..., description="PASSED when BLOCKER == 0, otherwise FAILED.")
    model_file: str
    process_profile: str
    dimensions_mm: MechanicalDimensionsMM
    metrics: MechanicalMetrics
    pcb_fit_check: PCBFitCheck | None = None
    summary: DFMSummary
    violations: list[MechanicalViolation] = Field(default_factory=list)
    estimated_unit_price_usd: float | None = None
    notes: list[str] = Field(default_factory=list)


class FabOptionSummary(BaseModel):
    """Single factory profile evaluation inside a multi-fab comparison."""

    factory_profile: str
    manufacturer: str
    display_name: str
    dfm_status: ValidationStatus
    blocker_count: int = Field(default=0, ge=0)
    surcharge_count: int = Field(default=0, ge=0)
    warning_count: int = Field(default=0, ge=0)
    cost_risk_level: CostRiskLevel
    estimated_total_usd: float = Field(default=0.0, ge=0.0)
    pricing_basis: str
    top_blockers: list[str] = Field(default_factory=list)


class FabComparisonReport(BaseModel):
    """Structured output contract for compare_fab_options."""

    pcb_file: str
    detected_copper_layers: int
    board_dimensions_mm: BoardDimensionsMM
    recommended_profile: str
    recommendation_reason: str
    options: list[FabOptionSummary] = Field(default_factory=list)


class AutoFixResult(BaseModel):
    """Structured output contract for auto_fix_pcb_dfm (non-destructive self-healing)."""

    status: Literal[
        "FIXED_AND_PASSED",
        "PARTIALLY_FIXED",
        "ALREADY_PASSED",
        "DRY_RUN_PLAN",
        "NO_AUTO_FIXABLE_VIOLATIONS",
    ]
    source_pcb: str
    output_pcb: str | None = None
    factory_profile: str
    iterations_run: int = Field(default=0, ge=0)
    before_status: ValidationStatus
    after_status: ValidationStatus
    before_blockers: int = Field(default=0, ge=0)
    after_blockers: int = Field(default=0, ge=0)
    before_surcharges: int = Field(default=0, ge=0)
    after_surcharges: int = Field(default=0, ge=0)
    patches_applied: list[str] = Field(default_factory=list)
    remaining_blockers: list[DFMViolation] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class AnnotatedMarker(BaseModel):
    """Single spatial violation callout rendered onto an annotated PCB SVG."""

    violation_id: str = Field(..., description="Matching DFM violation ID, e.g., 'DFM-001'.")
    severity: Severity
    category: str
    component_or_net: str
    board_x_mm: float
    board_y_mm: float
    svg_x_mm: float
    svg_y_mm: float
    layer: str


class VisualRenderResult(BaseModel):
    """Structured output contract for render_pcb_violations (annotated PCB SVG overlay)."""

    status: ValidationStatus = Field(..., description="Board DFM status: PASSED when BLOCKER == 0, else FAILED.")
    pcb_file: str
    factory_profile: str
    kicad_version: str
    side: Literal["top", "bottom"] = "top"
    svg_path: str = Field(..., description="Absolute path to the generated annotated SVG file.")
    width_mm: float = Field(..., ge=0.0)
    height_mm: float = Field(..., ge=0.0)
    annotated_count: int = Field(default=0, ge=0)
    markers: list[AnnotatedMarker] = Field(default_factory=list)
    dfm_summary: DFMSummary
    notes: list[str] = Field(default_factory=list)


class ERCViolation(BaseModel):
    """Single actionable KiCad schematic ERC finding translated for AI agent self-correction."""

    id: str = Field(..., description="Stable violation ID within the ERC report, e.g., 'ERC-001'.")
    severity: Severity = Field(..., description="BLOCKER for electrical errors, WARNING for advisory checks.")
    category: str = Field(..., description="Normalized ERC category (e.g., 'power_pin_not_driven', 'pin_not_connected').")
    rule_code: str = Field(..., description="Underlying KiCad ERC violation type.")
    sheet: str = Field(default="/", description="Hierarchical schematic sheet path.")
    component_or_net: str = Field(..., description="Affected symbol, pin, label, or wire identifier.")
    location_mm: LocationMM = Field(..., description="Schematic coordinate in mm on the sheet.")
    issue: str = Field(..., description="Concise machine- and human-readable problem summary.")
    fix_instruction: str = Field(..., description="Explicit schematic repair instruction for the .kicad_sch file.")


class ERCReport(BaseModel):
    """Structured Agent-First output contract for validate_schematic_erc."""

    status: ValidationStatus = Field(..., description="PASSED when BLOCKER == 0, otherwise FAILED.")
    schematic_file: str
    kicad_version: str
    sheets_checked: int = Field(default=1, ge=0)
    summary: DFMSummary
    category_breakdown: dict[str, int] = Field(default_factory=dict)
    truncated_count: int = Field(default=0, ge=0)
    violations: list[ERCViolation] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class DifferentialPairMetrics(BaseModel):
    """Measured physical routing & estimated impedance metrics for one differential pair."""

    pair_name: str = Field(..., description="Canonical differential pair identifier, e.g., 'USB_D'.")
    protocol: str = Field(..., description="Inferred protocol class (e.g., 'USB_2_0', 'ETHERNET', 'HDMI_MIPI_LVDS', 'CAN_RS485', 'DIFF_PAIR_GENERIC').")
    positive_net: str
    negative_net: str
    layers: list[str] = Field(default_factory=list)
    pos_length_mm: float = Field(..., ge=0.0)
    neg_length_mm: float = Field(..., ge=0.0)
    skew_mm: float = Field(..., ge=0.0)
    skew_ps: float = Field(..., ge=0.0)
    max_allowed_skew_mm: float = Field(..., ge=0.0)
    pos_via_count: int = Field(default=0, ge=0)
    neg_via_count: int = Field(default=0, ge=0)
    trace_width_mm: float | None = None
    coupled_spacing_mm: float | None = None
    coupled_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    target_zdiff_ohm: float
    estimated_z0_ohm: float | None = None
    estimated_zdiff_ohm: float | None = None
    impedance_error_pct: float | None = None
    sharp_bend_count: int = Field(default=0, ge=0)


class SIViolation(BaseModel):
    """Actionable high-speed Signal Integrity violation with explicit physical fix instructions."""

    id: str = Field(..., description="Stable violation ID, e.g., 'SI-001'.")
    severity: Severity
    category: str = Field(..., description="Normalized SI category (e.g., 'intra_pair_skew', 'impedance_mismatch', 'via_asymmetry').")
    pair_or_net: str
    measured: str
    limit: str
    issue: str
    fix_instruction: str


class SignalIntegrityReport(BaseModel):
    """Structured Agent-First output contract for validate_signal_integrity."""

    status: ValidationStatus = Field(..., description="PASSED when BLOCKER == 0, otherwise FAILED.")
    pcb_file: str
    stackup_profile: str
    detected_copper_layers: int = Field(default=0, ge=0)
    reference_dielectric_mm: float
    dielectric_er: float
    differential_pairs_found: int = Field(default=0, ge=0)
    differential_pairs: list[DifferentialPairMetrics] = Field(default_factory=list)
    summary: DFMSummary
    violations: list[SIViolation] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


