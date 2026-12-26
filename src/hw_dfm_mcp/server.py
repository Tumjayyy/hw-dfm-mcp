"""MCP Server entry point for the Agent-Native Hardware DFM Compiler.

Supports local `stdio` transport (default) and cloud-ready `streamable-http` transport.
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Literal

try:
    from mcp.server.mcpserver import MCPServer as _BaseMCPServer
except ImportError:  # pragma: no cover - mcp 1.x compatibility fallback
    from mcp.server.fastmcp import FastMCP as _BaseMCPServer  # type: ignore[assignment,no-redef]

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from hw_dfm_mcp import __version__
from hw_dfm_mcp.web_ui import (
    handle_autofix_api,
    handle_inspect_api,
    render_studio_html,
)
from hw_dfm_mcp.engine.auto_fixer import (
    auto_fix_pcb_dfm as _auto_fix_pcb_dfm,
    compare_fab_options as _compare_fab_options,
)
from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.fab_exporter import export_fab_package as _export_fab_package
from hw_dfm_mcp.engine.kicad_runner import get_kicad_version, run_kicad_drc
from hw_dfm_mcp.engine.pcba_analyzer import analyze_pcba_assembly as _analyze_pcba_assembly
from hw_dfm_mcp.engine.sch_runner import validate_schematic_erc as _validate_schematic_erc
from hw_dfm_mcp.engine.signal_integrity import (
    validate_signal_integrity as _validate_signal_integrity,
)
from hw_dfm_mcp.engine.visual_renderer import render_pcb_violations as _render_pcb_violations
from hw_dfm_mcp.mechanical.cad_analyzer import (
    validate_mechanical_dfm as _validate_mechanical_dfm,
)
from hw_dfm_mcp.pricing.rules_estimator import (
    FACTORY_PROFILES,
    estimate_cost_risk,
    get_factory_capabilities_model,
)
from hw_dfm_mcp.schemas import (
    AutoFixResult,
    CostRiskEstimate,
    DFMReport,
    ERCReport,
    FabComparisonReport,
    FabPackageResult,
    FactoryCapabilities,
    MechanicalDFMReport,
    PCBAReport,
    SignalIntegrityReport,
    VisualRenderResult,
)


mcp = _BaseMCPServer(
    name="hw-dfm-mcp",
    instructions=(
        "Headless Hardware DFM Compiler for KiCad (.kicad_pcb) designs. "
        "Validate PCBs against real factory manufacturing capabilities (JLCPCB 2-layer, 4-layer, and 6-layer+) "
        "and receive structured JSON violations with physical coordinates and explicit fix instructions."
    ),
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    """Liveness/readiness endpoint for cloud Streamable HTTP container deployments."""
    payload: dict[str, Any] = {
        "status": "ok",
        "service": "hw-dfm-mcp",
        "version": __version__,
        "available_profiles": sorted(FACTORY_PROFILES),
    }
    try:
        payload["kicad_version"] = get_kicad_version()
    except Exception as exc:  # pragma: no cover - degraded health reporting
        payload["status"] = "degraded"
        payload["kicad_error"] = str(exc)
        return JSONResponse(payload, status_code=503)
    return JSONResponse(payload, status_code=200)


@mcp.custom_route("/", methods=["GET"])
async def web_studio(_request: Request) -> HTMLResponse:
    """Interactive Hardware DFM Studio web UI (drag-and-drop PCB/Schematic + live SVG + Auto-Fix)."""
    return render_studio_html()


@mcp.custom_route("/api/inspect", methods=["POST"])
async def api_inspect(request: Request) -> JSONResponse:
    """JSON REST endpoint for headless PCB DFM / Schematic ERC / SVG overlay inspection."""
    return await handle_inspect_api(request)


@mcp.custom_route("/api/autofix", methods=["POST"])
async def api_autofix(request: Request) -> JSONResponse:
    """JSON REST endpoint for copy-on-write iterative PCB auto-fix + updated SVG preview."""
    return await handle_autofix_api(request)


@mcp.tool(structured_output=True)
def validate_pcb_dfm(
    pcb_path: str,
    factory_profile: str = "jlcpcb_4layer",
    refill_zones: bool = True,
    max_violations: int = 100,
    include_warnings: bool = True,
) -> DFMReport:
    """Run headless KiCad DRC with injected factory rules and return actionable DFM violations.

    Non-destructively copies the input .kicad_pcb into an isolated temporary workspace,
    injects the selected factory .kicad_dru capability ruleset, executes `kicad-cli pcb drc`,
    and returns a strict Pydantic-validated JSON report with BLOCKER, WARNING, and COST_SURCHARGE
    findings and explicit physical fix instructions.

    Args:
        pcb_path: Absolute or relative path to the KiCad `.kicad_pcb` board file.
        factory_profile: Target factory capability profile (`jlcpcb_2layer`, `jlcpcb_4layer`, or `jlcpcb_6layer`).
        refill_zones: Refill copper pour zones before running DRC (default True).
        max_violations: Maximum violations returned in `violations` (0 = unlimited; default 100).
            BLOCKERs are always prioritized first; `summary` and `category_breakdown` always report full totals.
        include_warnings: Include non-blocking WARNING findings in `violations` (default True).
    """
    run_result = run_kicad_drc(
        pcb_path=pcb_path,
        factory_profile=factory_profile,
        refill_zones=refill_zones,
    )
    return parse_drc_report(
        run_result.raw_report,
        pcb_path=run_result.pcb_path,
        factory_profile=factory_profile,
        kicad_version=run_result.kicad_version,
        max_violations=max_violations,
        include_warnings=include_warnings,
    )


@mcp.tool(structured_output=True)
def get_factory_capabilities(
    factory_profile: str = "jlcpcb_4layer",
) -> FactoryCapabilities:
    """Return standard manufacturing capability limits and surcharge thresholds for a factory profile.

    Args:
        factory_profile: Target factory capability profile (`jlcpcb_2layer`, `jlcpcb_4layer`, or `jlcpcb_6layer`).
    """
    return get_factory_capabilities_model(factory_profile=factory_profile)


@mcp.tool(structured_output=True)
def estimate_dfm_cost_risk(
    pcb_path: str,
    layers: int = 4,
    factory_profile: str | None = None,
) -> CostRiskEstimate:
    """Inspect a .kicad_pcb file and estimate manufacturing cost tier and surcharge triggers.

    Evaluates board dimensions (>100x100mm), board thickness, minimum track/arc widths,
    via drill/diameter sizes, through-hole pad drills, blind/micro vias, annular ring widths,
    and copper layer count against public JLCPCB, PCBWay, or OSH Park thresholds.

    Args:
        pcb_path: Absolute or relative path to the KiCad `.kicad_pcb` board file.
        layers: Intended fabrication copper layer count (default 4).
        factory_profile: Optional explicit factory profile (e.g., `jlcpcb_4layer`, `pcbway_4layer`, `oshpark_4layer`).
    """
    return estimate_cost_risk(
        pcb_path=pcb_path,
        layers=layers,
        factory_profile=factory_profile,
    )


@mcp.tool(structured_output=True)
def analyze_pcba_assembly(
    pcb_path: str,
    output_dir: str | None = None,
) -> PCBAReport:
    """Run PCBA (SMT/THT assembly) DFM checks and optionally export BOM + Pick-and-Place CPL CSVs.

    Checks for duplicate designators, double-sided SMT reflow surcharges, fine-pitch/BGA
    packages, 0201/01005 passives, missing fiducials, edge-clearance risks, and missing LCSC/MPN
    part numbers. When `output_dir` is provided, generates JLCPCB-compatible `*_bom.csv` and
    `*_cpl.csv` (via `kicad-cli pcb export pos`).

    Args:
        pcb_path: Absolute or relative path to the KiCad `.kicad_pcb` board file.
        output_dir: Optional directory to write `*_bom.csv` and `*_cpl.csv` assembly files.
    """
    return _analyze_pcba_assembly(pcb_path=pcb_path, output_dir=output_dir)


@mcp.tool(structured_output=True)
def validate_mechanical_dfm(
    model_path: str,
    process_profile: str = "cnc_aluminum_6061",
    pcb_path: str | None = None,
) -> MechanicalDFMReport:
    """Validate an STL or STEP mechanical enclosure/part for CNC or 3D-printing DFM & PCB fit.

    Checks watertight manifold integrity, local wall thickness (raycasting), unmachinable
    sharp 3-axis CNC internal vertical corners, minimum fillet/hole radii (STEP B-Rep),
    3D-print overhang ratios, machine envelope limits, and optional physical clearance
    against a `.kicad_pcb` board outline.

    Args:
        model_path: Path to an `.stl` (binary/ASCII) or `.step`/`.stp` 3D CAD file.
        process_profile: Target process (`cnc_aluminum_6061`, `cnc_abs_delrin`, `sla_resin`, `fdm_3dprint`).
        pcb_path: Optional `.kicad_pcb` path to verify PCB-to-enclosure physical fit & clearance.
    """
    return _validate_mechanical_dfm(
        model_path=model_path,
        process_profile=process_profile,
        pcb_path=pcb_path,
    )


@mcp.tool(structured_output=True)
def compare_fab_options(
    pcb_path: str,
    profiles: list[str] | None = None,
    refill_zones: bool = True,
) -> FabComparisonReport:
    """Compare real KiCad DRC results and estimated costs across multiple board houses in parallel.

    Automatically evaluates matching-layer profiles (e.g., JLCPCB, PCBWay, OSH Park) unless
    an explicit list of `profiles` is supplied, and ranks them by DFM pass status, blocker count,
    and estimated prototype cost.

    Args:
        pcb_path: Path to the KiCad `.kicad_pcb` board file.
        profiles: Optional list of factory profiles to compare (auto-selected by copper layer count if omitted).
        refill_zones: Refill copper pour zones before DRC when supported by kicad-cli (default True).
    """
    return _compare_fab_options(
        pcb_path=pcb_path,
        profiles=profiles,
        refill_zones=refill_zones,
    )


@mcp.tool(structured_output=True)
def auto_fix_pcb_dfm(
    pcb_path: str,
    factory_profile: str = "jlcpcb_4layer",
    output_path: str | None = None,
    fix_surcharges: bool = False,
    dry_run: bool = False,
    max_iterations: int = 3,
) -> AutoFixResult:
    """Iteratively repair auto-fixable DFM violations in a copy-on-write .kicad_pcb file.

    Non-destructively writes the repaired board to `<stem>_fixed.kicad_pcb` (unless `output_path`
    is explicitly specified) and re-runs headless `kicad-cli` DRC to verify convergence. Fixes
    track/arc widths, via drills/diameters/annular rings, PTH pad drills, track clearances,
    copper-to-edge clearances, pairwise via hole-to-hole separation, and (with `fix_surcharges=True`)
    fine-line/drill/thickness cost surcharges.

    Args:
        pcb_path: Path to the input `.kicad_pcb` board file.
        factory_profile: Target factory capability profile (default `jlcpcb_4layer`).
        output_path: Optional destination path for repaired PCB (defaults to `<stem>_fixed.kicad_pcb`).
        fix_surcharges: Also repair COST_SURCHARGE margin issues (default False).
        dry_run: Simulate patches and verify via kicad-cli in a temp directory without writing to disk.
        max_iterations: Maximum repair-and-revalidate passes (1-5, default 3).
    """
    return _auto_fix_pcb_dfm(
        pcb_path=pcb_path,
        factory_profile=factory_profile,
        output_path=output_path,
        fix_surcharges=fix_surcharges,
        dry_run=dry_run,
        max_iterations=max_iterations,
    )


@mcp.tool(structured_output=True)
def export_fab_package(
    pcb_path: str,
    output_dir: str,
    factory_profile: str = "jlcpcb_4layer",
    require_dfm_pass: bool = True,
    refill_zones: bool = True,
) -> FabPackageResult:
    """Export factory-ready Gerber + Excellon Drill ZIP package, gated by headless DFM validation.

    When `require_dfm_pass` is True (default), blocks export and returns `status="BLOCKED_BY_DFM"`
    if any BLOCKER violations exist against `factory_profile`. When passing, runs `kicad-cli`
    to plot all copper/mask/silk/paste/Edge.Cuts Gerbers and Excellon PTH/NPTH drill files,
    verifies layer completeness, and packages them into a fab-ready `.zip` archive.

    Args:
        pcb_path: Absolute or relative path to the KiCad `.kicad_pcb` board file.
        output_dir: Target directory where `gerbers/` and `<board>_<profile>_fab.zip` are written.
        factory_profile: Target factory capability profile (`jlcpcb_2layer`, `jlcpcb_4layer`, or `jlcpcb_6layer`).
        require_dfm_pass: Require 0 DFM BLOCKERs before exporting fabrication files (default True).
        refill_zones: Refill copper pour zones before DRC and Gerber plotting (default True).
    """
    return _export_fab_package(
        pcb_path=pcb_path,
        output_dir=output_dir,
        factory_profile=factory_profile,
        require_dfm_pass=require_dfm_pass,
        refill_zones=refill_zones,
    )


@mcp.tool(structured_output=True)
def render_pcb_violations(
    pcb_path: str,
    output_path: str,
    factory_profile: str = "jlcpcb_4layer",
    side: Literal["top", "bottom"] = "top",
    refill_zones: bool = True,
    include_warnings: bool = True,
    max_markers: int = 50,
) -> VisualRenderResult:
    """Render an annotated SVG image of a KiCad PCB with color-coded DFM violation callouts.

    Plots the board via headless `kicad-cli pcb export svg`, overlays red BLOCKER, amber
    COST_SURCHARGE, and cyan WARNING crosshair markers with `DFM-xxx` callout badges,
    pairwise clearance links, hover tooltips, and a dark HUD summary banner.

    Args:
        pcb_path: Path to the KiCad `.kicad_pcb` board file.
        output_path: Destination `.svg` file path for the annotated visual overlay.
        factory_profile: Target factory capability profile (default `jlcpcb_4layer`).
        side: Board view to render (`top` or `bottom` mirrored; default `top`).
        refill_zones: Refill copper pour zones before DRC when supported (default True).
        include_warnings: Include cyan WARNING markers in addition to BLOCKER/COST_SURCHARGE (default True).
        max_markers: Maximum number of spatial callout markers to overlay (default 50).
    """
    return _render_pcb_violations(
        pcb_path=pcb_path,
        output_path=output_path,
        factory_profile=factory_profile,
        side=side,
        refill_zones=refill_zones,
        include_warnings=include_warnings,
        max_markers=max_markers,
    )


@mcp.tool(structured_output=True)
def validate_schematic_erc(
    schematic_path: str,
    max_violations: int = 100,
    include_warnings: bool = True,
) -> ERCReport:
    """Run headless KiCad Schematic ERC and return structured electrical violations with fix instructions.

    Non-destructively copies the target `.kicad_sch` (along with sibling hierarchical sub-sheets
    and `.kicad_pro`) into an isolated temporary workspace, runs `kicad-cli sch erc --format json`,
    filters headless desktop library-table noise, and maps electrical defects (undriven power pins,
    unconnected pins, dangling labels/wires, pin conflicts, duplicates) to concrete repair steps.

    Args:
        schematic_path: Path to the root KiCad `.kicad_sch` schematic file.
        max_violations: Maximum ERC findings returned in `violations` (0 = unlimited; default 100).
        include_warnings: Include non-blocking ERC WARNING items in `violations` (default True).
    """
    return _validate_schematic_erc(
        schematic_path=schematic_path,
        max_violations=max_violations,
        include_warnings=include_warnings,
    )


@mcp.tool(structured_output=True)
def validate_signal_integrity(
    pcb_path: str,
    stackup_profile: str = "auto",
) -> SignalIntegrityReport:
    """Analyze high-speed differential pairs for length skew, impedance mismatch, via symmetry & sharp bends.

    Automatically detects differential pairs (`_P/_N`, `_DP/_DM`, `+/-`, `CANH/CANL`, `TD/RD`),
    computes exact routed lengths and timing skew (mm & ps), estimates microstrip single-ended (Z0)
    and edge-coupled differential impedance (Zdiff) against real factory stackups (`jlcpcb_4layer_7628`,
    `jlcpcb_4layer_3313`, `jlcpcb_6layer_3313`, `pcbway_4layer`, `oshpark_4layer`), and returns
    binary-searched target trace widths and serpentine length-matching instructions.

    Args:
        pcb_path: Path to the KiCad `.kicad_pcb` board file.
        stackup_profile: Factory dielectric stackup (`auto`, `jlcpcb_4layer_7628`, `jlcpcb_4layer_3313`,
            `jlcpcb_6layer_3313`, `jlcpcb_2layer`, `pcbway_4layer`, or `oshpark_4layer`).
    """
    return _validate_signal_integrity(
        pcb_path=pcb_path,
        stackup_profile=stackup_profile,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="hw-dfm-mcp",
        description="Agent-Native Hardware CI/CD & DFM Compiler MCP Server",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default=os.environ.get("HW_DFM_MCP_TRANSPORT", "stdio"),
        help="MCP transport protocol (default: stdio).",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HW_DFM_MCP_HOST", "127.0.0.1"),
        help="Bind host for streamable-http transport (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("HW_DFM_MCP_PORT", "8000")),
        help="Bind port for streamable-http transport (default: 8000).",
    )
    parser.add_argument(
        "--path",
        default=os.environ.get("HW_DFM_MCP_PATH", "/mcp"),
        help="HTTP endpoint path for streamable-http transport (default: /mcp).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    """CLI entry point launching the MCP server over stdio or Streamable HTTP."""
    args = _parse_args(argv)
    transport: Literal["stdio", "streamable-http"] = args.transport
    if transport == "streamable-http":
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path=args.path,
            stateless_http=True,
        )
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
