"""End-to-end live stdio MCP Self-Healing DFM & Fab Export Demo.

Demonstrates the full Agent-Native Hardware CI/CD loop over real JSON-RPC stdio:
    1. Spawn the `hw-dfm-mcp` MCP server over stdio.
    2. Inspect factory capabilities (`get_factory_capabilities`).
    3. Validate a broken `.kicad_pcb` (`validate_pcb_dfm`) & estimate cost risk (`estimate_dfm_cost_risk`).
    4. Parse structured `fix_instruction` & `item_uuids` fields and patch the `.kicad_pcb` S-expression
       (handles track widths, via drills/diameters, clearances, edge clearances, and pairwise hole-to-hole separation).
    5. Re-validate over the same MCP session until `status == "PASSED"` with 0 blockers.
    6. Export DFM-gated Gerber + Excellon Drill production ZIP (`export_fab_package`).

Usage:
    uv run --no-sync python scripts/demo_self_healing.py
    uv run --no-sync python scripts/demo_self_healing.py tests/real_world_corpus/usbc_eload/USB-C-Eload-V1.kicad_pcb --profile jlcpcb_2layer
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from hw_dfm_mcp.engine.sexpr import patch_pcb_geometry, separate_vias_in_pcb
from hw_dfm_mcp.schemas import (
    CostRiskEstimate,
    DFMReport,
    FabPackageResult,
    FactoryCapabilities,
)


DEFAULT_FIXTURE = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "broken_4layer.kicad_pcb"
)


def _extract_payload(call_result: Any) -> dict[str, Any]:
    structured = getattr(call_result, "structured_content", None) or getattr(
        call_result, "structuredContent", None
    )
    if structured is not None:
        return dict(structured)
    return json.loads(call_result.content[0].text)


def _extract_target_mm(instruction: str, fallback: float) -> float:
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)?)\s*mm", instruction)
    return float(m.group(1)) if m else fallback


async def run_demo(pcb_source: Path, factory_profile: str) -> int:
    if not pcb_source.is_file():
        print(f"ERROR: PCB file not found: {pcb_source}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="hw_dfm_demo_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        working_pcb = tmp_root / pcb_source.name
        fab_out_dir = tmp_root / "fab_output"
        shutil.copy2(pcb_source, working_pcb)

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "hw_dfm_mcp.server", "--transport", "stdio"],
        )

        print(f"[1/6] Starting hw-dfm-mcp stdio server for profile '{factory_profile}'...")
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # Query factory capabilities
                cap_res = await session.call_tool(
                    "get_factory_capabilities",
                    {"factory_profile": factory_profile},
                )
                caps = FactoryCapabilities.model_validate(_extract_payload(cap_res))
                print(
                    f"[2/6] Loaded {caps.display_name} "
                    f"(min track={caps.standard_limits.min_track_width_mm}mm, "
                    f"min clearance={caps.standard_limits.min_clearance_mm}mm, "
                    f"min via={caps.standard_limits.min_via_drill_mm}/{caps.standard_limits.min_via_diameter_mm}mm, "
                    f"edge={caps.standard_limits.min_copper_to_edge_mm}mm)"
                )

                # Initial validation & cost risk
                before_dfm_res = await session.call_tool(
                    "validate_pcb_dfm",
                    {
                        "pcb_path": str(working_pcb),
                        "factory_profile": factory_profile,
                        "include_warnings": False,
                    },
                )
                before_dfm = DFMReport.model_validate(_extract_payload(before_dfm_res))

                before_cost_res = await session.call_tool(
                    "estimate_dfm_cost_risk",
                    {"pcb_path": str(working_pcb), "layers": caps.layers},
                )
                before_cost = CostRiskEstimate.model_validate(_extract_payload(before_cost_res))

                print(
                    f"\n[3/6] Initial DFM Result: status={before_dfm.status} "
                    f"(BLOCKER={before_dfm.summary.BLOCKER}, "
                    f"COST_SURCHARGE={before_dfm.summary.COST_SURCHARGE}, "
                    f"WARNING={before_dfm.summary.WARNING}) | "
                    f"Cost Risk={before_cost.risk_level} (~${before_cost.estimated_total_usd_5pcs:.2f}/5pcs)"
                )
                for v in before_dfm.violations[:12]:
                    print(
                        f"  - {v.id} [{v.severity}] ({v.category}) {v.component_or_net} "
                        f"@ ({v.location_mm.x:.2f}, {v.location_mm.y:.2f}, {v.location_mm.layer})"
                    )
                    print(f"    Fix: {v.fix_instruction}")

                if before_dfm.status != "PASSED":
                    # Derive deterministic patch targets from structured violation report
                    min_track: float | None = None
                    min_drill: float | None = None
                    min_size: float | None = None
                    min_edge: float | None = None
                    min_clr: float | None = None
                    via_pairs: list[tuple[str, str, float]] = []

                    for v in before_dfm.violations:
                        if v.severity != "BLOCKER":
                            continue
                        if v.category == "track_width":
                            min_track = max(
                                min_track or 0.0,
                                _extract_target_mm(v.fix_instruction, v.required_mm or 0.10),
                            )
                        elif v.category == "via_drill":
                            min_drill = max(
                                min_drill or 0.0,
                                _extract_target_mm(v.fix_instruction, v.required_mm or 0.30),
                            )
                        elif v.category in {"via_diameter", "via_annular_ring"}:
                            min_size = max(
                                min_size or 0.0,
                                _extract_target_mm(v.fix_instruction, v.required_mm or 0.50),
                                0.55,
                            )
                        elif v.category == "edge_clearance":
                            min_edge = max(
                                min_edge or 0.0,
                                v.required_mm or _extract_target_mm(v.fix_instruction, 0.30),
                            )
                        elif v.category == "clearance":
                            min_clr = max(
                                min_clr or 0.0,
                                v.required_mm or _extract_target_mm(v.fix_instruction, 0.09),
                            )
                        elif v.category == "hole_to_hole" and len(v.item_uuids) >= 2:
                            via_pairs.append(
                                (v.item_uuids[0], v.item_uuids[1], v.required_mm or 0.50)
                            )

                    if min_drill is not None:
                        min_size = max(min_size or 0.0, round(min_drill + 0.25, 3))

                    print("\n[4/6] Applying S-expression patches derived from MCP report...")
                    patches: list[str] = []
                    if any(x is not None for x in (min_track, min_drill, min_size, min_edge, min_clr)):
                        patches.extend(
                            patch_pcb_geometry(
                                working_pcb,
                                min_track_width_mm=min_track,
                                min_via_drill_mm=min_drill,
                                min_via_size_mm=min_size,
                                min_edge_clearance_mm=min_edge,
                                min_track_clearance_mm=min_clr,
                            )
                        )
                    if via_pairs:
                        patches.extend(separate_vias_in_pcb(working_pcb, via_pairs))
                    for p in patches:
                        print(f"  + {p}")

                # Re-validate after repair
                after_dfm_res = await session.call_tool(
                    "validate_pcb_dfm",
                    {
                        "pcb_path": str(working_pcb),
                        "factory_profile": factory_profile,
                        "include_warnings": False,
                    },
                )
                after_dfm = DFMReport.model_validate(_extract_payload(after_dfm_res))

                after_cost_res = await session.call_tool(
                    "estimate_dfm_cost_risk",
                    {"pcb_path": str(working_pcb), "layers": caps.layers},
                )
                after_cost = CostRiskEstimate.model_validate(_extract_payload(after_cost_res))

                print(
                    f"\n[5/6] Post-Repair DFM Result: status={after_dfm.status} "
                    f"(BLOCKER={after_dfm.summary.BLOCKER}, "
                    f"COST_SURCHARGE={after_dfm.summary.COST_SURCHARGE}, "
                    f"WARNING={after_dfm.summary.WARNING}) | "
                    f"Cost Risk={after_cost.risk_level} (~${after_cost.estimated_total_usd_5pcs:.2f}/5pcs)"
                )

                if after_dfm.status != "PASSED":
                    print("Remaining blockers:")
                    print(after_dfm.model_dump_json(indent=2))
                    return 1

                # Export DFM-gated Gerber + Excellon Drill fab package
                fab_res = await session.call_tool(
                    "export_fab_package",
                    {
                        "pcb_path": str(working_pcb),
                        "output_dir": str(fab_out_dir),
                        "factory_profile": factory_profile,
                        "require_dfm_pass": True,
                    },
                )
                fab = FabPackageResult.model_validate(_extract_payload(fab_res))
                print(
                    f"\n[6/6] Fab Export Gate: status={fab.status} | "
                    f"gerbers={len(fab.gerber_files)} | drills={len(fab.drill_files)} | "
                    f"missing_layers={fab.missing_expected_layers} | zip={Path(fab.zip_path).name if fab.zip_path else None}"
                )

                if fab.status != "EXPORTED" or fab.missing_expected_layers:
                    return 1

                print(
                    "\nSELF-HEALING CI/CD LOOP PASSED: "
                    "FAILED -> PATCHED -> PASSED (0 blockers) -> GERBER+DRILL ZIP EXPORTED."
                )
                return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Live stdio MCP self-healing DFM & fab export demo.")
    parser.add_argument(
        "pcb_path",
        nargs="?",
        default=str(DEFAULT_FIXTURE),
        help="Path to input .kicad_pcb file (default: tests/fixtures/broken_4layer.kicad_pcb).",
    )
    parser.add_argument(
        "--profile",
        default="jlcpcb_4layer",
        choices=("jlcpcb_2layer", "jlcpcb_4layer", "jlcpcb_6layer"),
        help="Factory capability profile (default: jlcpcb_4layer).",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_demo(Path(args.pcb_path), args.profile)))


if __name__ == "__main__":
    main()
