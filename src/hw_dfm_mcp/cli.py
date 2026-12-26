"""Hardware CI/CD PR Gate CLI (`hw-dfm-ci`).

Scans a single file or hardware repository directory for `.kicad_pcb`, `.stl`, and `.step`
designs, runs headless PCB DFM, PCBA assembly checks, multi-fab cost comparison, and
mechanical/enclosure interference checks, and outputs a GitHub-flavored Markdown PR summary
plus machine-readable JSON report.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from hw_dfm_mcp.engine.auto_fixer import compare_fab_options
from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import run_kicad_drc
from hw_dfm_mcp.engine.pcba_analyzer import analyze_pcba_assembly
from hw_dfm_mcp.engine.sch_runner import validate_schematic_erc
from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.engine.signal_integrity import validate_signal_integrity
from hw_dfm_mcp.mechanical.cad_analyzer import validate_mechanical_dfm
from hw_dfm_mcp.pricing.rules_estimator import estimate_cost_risk


_SKIP_DIRS = {".git", ".venv", "__pycache__", "node_modules", "dist", "build", "real_world_corpus"}


def _discover_files(target: Path) -> tuple[list[Path], list[Path], list[Path]]:
    if target.is_file():
        suf = target.suffix.lower()
        if suf == ".kicad_pcb":
            return [target], [], []
        if suf == ".kicad_sch":
            return [], [target], []
        if suf in {".stl", ".step", ".stp"}:
            return [], [], [target]
        raise ValueError(f"Unsupported file extension: {target.name}")

    pcbs: list[Path] = []
    schs: list[Path] = []
    mechs: list[Path] = []
    for p in sorted(target.rglob("*")):
        if not p.is_file():
            continue
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        suf = p.suffix.lower()
        if suf == ".kicad_pcb":
            pcbs.append(p)
        elif suf == ".kicad_sch":
            schs.append(p)
        elif suf in {".stl", ".step", ".stp"}:
            mechs.append(p)
    return pcbs, schs, mechs


def _auto_profile(pcb_path: Path) -> str:
    layers = len(inspect_pcb(pcb_path).copper_layers) or 4
    if layers <= 2:
        return "jlcpcb_2layer"
    if layers <= 4:
        return "jlcpcb_4layer"
    return "jlcpcb_6layer"


def render_markdown_report(payload: dict[str, Any]) -> str:
    """Format a GitHub PR-ready Markdown Hardware CI/CD summary."""
    overall = payload["overall_status"]
    badge = "✅ PASSED" if overall == "PASSED" else "❌ FAILED"
    lines: list[str] = [
        f"# Hardware DFM CI Report — {badge}",
        "",
        f"- **Target**: `{payload['target']}`",
        f"- **Total Blockers**: `{payload['total_blockers']}` | **Cost Surcharges**: `{payload['total_surcharges']}` | **Warnings**: `{payload['total_warnings']}`",
        "",
    ]

    if payload["pcb_results"]:
        lines.extend(
            [
                "## PCB Manufacturability & Cost Summary",
                "",
                "| Board | Profile | Status | Blockers | Surcharges | Warnings | Cost Risk | Est. Total |",
                "| :--- | :--- | :---: | ---: | ---: | ---: | :--- | ---: |",
            ]
        )
        for item in payload["pcb_results"]:
            dfm = item["dfm"]
            cost = item["cost"]
            st = "✅ PASS" if dfm["status"] == "PASSED" else "❌ FAIL"
            lines.append(
                f"| `{item['name']}` | `{dfm['factory_profile']}` | {st} | "
                f"{dfm['summary']['BLOCKER']} | {dfm['summary']['COST_SURCHARGE']} | "
                f"{dfm['summary']['WARNING']} | {cost['risk_level']} | "
                f"${cost['estimated_total_usd_5pcs']:.2f} |"
            )
        lines.append("")

        for item in payload["pcb_results"]:
            dfm = item["dfm"]
            blockers = [v for v in dfm["violations"] if v["severity"] == "BLOCKER"]
            if blockers:
                lines.append(f"### Top Blockers — `{item['name']}`")
                lines.append("")
                for v in blockers[:10]:
                    loc = v["location_mm"]
                    lines.append(
                        f"- **{v['id']}** (`{v['category']}`) on `{v['component_or_net']}` "
                        f"@ `({loc['x']}, {loc['y']}, {loc['layer']})`: {v['fix_instruction']}"
                    )
                lines.append("")
            if "fab_comparison" in item:
                cmp = item["fab_comparison"]
                lines.append(f"**Multi-Fab Recommendation (`{item['name']}`)**: {cmp['recommendation_reason']}")
                lines.append("")
            if "pcba" in item:
                pcba = item["pcba"]
                lines.append(
                    f"**PCBA Assembly (`{item['name']}`)**: `{pcba['status']}` — "
                    f"{pcba['total_components']} components ({pcba['unique_bom_lines']} BOM lines, "
                    f"`{pcba['assembly_sides']}`, {pcba['basic_part_count']} Basic / "
                    f"{pcba['extended_part_count']} Extended = +${pcba['estimated_extended_feeder_fee_usd']:.2f} feeder fee)"
                )
                lines.append("")
            if "signal_integrity" in item:
                si = item["signal_integrity"]
                lines.append(
                    f"**Signal Integrity (`{item['name']}`)**: `{si['status']}` — "
                    f"{si['differential_pairs_found']} diff pair(s) on `{si['stackup_profile']}` "
                    f"({si['summary']['BLOCKER']} blockers, {si['summary']['WARNING']} warnings)"
                )
                lines.append("")

    if payload.get("schematic_results"):
        lines.extend(
            [
                "## Schematic ERC Summary",
                "",
                "| Schematic | Status | Sheets | Blockers | Warnings | Top Categories |",
                "| :--- | :---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for item in payload["schematic_results"]:
            erc = item["erc"]
            st = "✅ PASS" if erc["status"] == "PASSED" else "❌ FAIL"
            cats = ", ".join(
                f"{k} ({v})" for k, v in list(erc["category_breakdown"].items())[:4]
            ) or "none"
            lines.append(
                f"| `{item['name']}` | {st} | {erc['sheets_checked']} | "
                f"{erc['summary']['BLOCKER']} | {erc['summary']['WARNING']} | {cats} |"
            )
        lines.append("")
        for item in payload["schematic_results"]:
            erc = item["erc"]
            blockers = [v for v in erc["violations"] if v["severity"] == "BLOCKER"]
            if blockers:
                lines.append(f"### Top ERC Blockers — `{item['name']}`")
                lines.append("")
                for v in blockers[:8]:
                    lines.append(f"- **{v['id']}** (`{v['category']}`) on `{v['component_or_net']}`: {v['fix_instruction']}")
                lines.append("")

    if payload["mechanical_results"]:
        lines.extend(
            [
                "## Mechanical / CNC / Enclosure DFM",
                "",
                "| CAD Model | Process | Status | Dimensions (mm) | Min Wall | Blockers | Est. Unit |",
                "| :--- | :--- | :---: | :--- | ---: | ---: | ---: |",
            ]
        )
        for item in payload["mechanical_results"]:
            m = item["mechanical"]
            d = m["dimensions_mm"]
            st = "✅ PASS" if m["status"] == "PASSED" else "❌ FAIL"
            wall = (
                f"{m['metrics']['min_wall_thickness_mm']:.2f}mm"
                if m["metrics"]["min_wall_thickness_mm"] is not None
                else "n/a"
            )
            price = f"${m['estimated_unit_price_usd']:.2f}" if m["estimated_unit_price_usd"] is not None else "n/a"
            lines.append(
                f"| `{item['name']}` | `{m['process_profile']}` | {st} | "
                f"{d['width_mm']:.1f}×{d['depth_mm']:.1f}×{d['height_mm']:.1f} | "
                f"{wall} | {m['summary']['BLOCKER']} | {price} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def run_ci_scan(
    target: str | Path,
    *,
    profile: str = "auto",
    mech_profile: str = "cnc_aluminum_6061",
    include_pcba: bool = False,
    include_compare_fabs: bool = False,
    include_si: bool = False,
    include_warnings: bool = True,
) -> dict[str, Any]:
    target_path = Path(target).resolve()
    if not target_path.exists():
        raise FileNotFoundError(f"CI scan target not found: {target_path}")

    pcbs, schs, mechs = _discover_files(target_path)
    pcb_results: list[dict[str, Any]] = []
    sch_results: list[dict[str, Any]] = []
    mech_results: list[dict[str, Any]] = []

    total_blockers = 0
    total_surcharges = 0
    total_warnings = 0

    for pcb in pcbs:
        chosen_profile = _auto_profile(pcb) if profile == "auto" else profile
        geo = inspect_pcb(pcb)
        drc_res = run_kicad_drc(pcb, factory_profile=chosen_profile, refill_zones=True)
        dfm = parse_drc_report(
            drc_res.raw_report,
            pcb_path=pcb,
            factory_profile=chosen_profile,
            kicad_version=drc_res.kicad_version,
            geometry=geo,
            include_warnings=include_warnings,
        )
        layers = len(geo.copper_layers) or 4
        cost = estimate_cost_risk(pcb, layers=layers, factory_profile=chosen_profile)

        entry: dict[str, Any] = {
            "name": pcb.name,
            "path": str(pcb),
            "dfm": dfm.model_dump(),
            "cost": cost.model_dump(),
        }
        total_blockers += dfm.summary.BLOCKER
        total_surcharges += dfm.summary.COST_SURCHARGE
        total_warnings += dfm.summary.WARNING

        if include_pcba:
            pcba = analyze_pcba_assembly(pcb)
            entry["pcba"] = pcba.model_dump()
            total_blockers += pcba.summary.BLOCKER
            total_surcharges += pcba.summary.COST_SURCHARGE
            total_warnings += pcba.summary.WARNING

        if include_compare_fabs:
            cmp = compare_fab_options(pcb)
            entry["fab_comparison"] = cmp.model_dump()

        if include_si:
            si = validate_signal_integrity(pcb, stackup_profile="auto", geometry=geo)
            entry["signal_integrity"] = si.model_dump()
            total_blockers += si.summary.BLOCKER
            total_warnings += si.summary.WARNING

        pcb_results.append(entry)

    for sch in schs:
        erc = validate_schematic_erc(sch, include_warnings=include_warnings)
        total_blockers += erc.summary.BLOCKER
        total_warnings += erc.summary.WARNING
        sch_results.append(
            {
                "name": sch.name,
                "path": str(sch),
                "erc": erc.model_dump(),
            }
        )

    # Pair mechanical enclosures with the PCB if there is exactly 1 PCB in target scope
    paired_pcb = pcbs[0] if len(pcbs) == 1 else None
    for cad in mechs:
        mech = validate_mechanical_dfm(cad, process_profile=mech_profile, pcb_path=paired_pcb)
        total_blockers += mech.summary.BLOCKER
        total_surcharges += mech.summary.COST_SURCHARGE
        total_warnings += mech.summary.WARNING
        mech_results.append(
            {
                "name": cad.name,
                "path": str(cad),
                "mechanical": mech.model_dump(),
            }
        )

    return {
        "target": str(target_path),
        "overall_status": "PASSED" if total_blockers == 0 else "FAILED",
        "total_blockers": total_blockers,
        "total_surcharges": total_surcharges,
        "total_warnings": total_warnings,
        "pcb_results": pcb_results,
        "schematic_results": sch_results,
        "mechanical_results": mech_results,
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="hw-dfm-ci",
        description="Headless Hardware CI/CD DFM Gate (KiCad PCB + PCBA + Mechanical STL/STEP)",
    )
    parser.add_argument("target", help="Path to a .kicad_pcb, .stl/.step file, or directory to scan.")
    parser.add_argument(
        "--profile",
        default="auto",
        help="Factory PCB profile (default: auto selects jlcpcb_2layer/4layer/6layer by copper count).",
    )
    parser.add_argument(
        "--mech-profile",
        default="cnc_aluminum_6061",
        help="Mechanical process profile for .stl/.step files (default: cnc_aluminum_6061).",
    )
    parser.add_argument("--pcba", action="store_true", help="Also run PCBA assembly DFM checks.")
    parser.add_argument("--compare-fabs", action="store_true", help="Also run parallel multi-fab comparison.")
    parser.add_argument("--si", action="store_true", help="Also run high-speed differential pair Signal Integrity checks.")
    parser.add_argument("--markdown-out", default=None, help="Write GitHub-flavored Markdown report to this file.")
    parser.add_argument("--json-out", default=None, help="Write full machine-readable JSON report to this file.")
    parser.add_argument(
        "--fail-on-blocker",
        action="store_true",
        help="Exit with code 1 if any BLOCKER violations are detected (CI PR gate mode).",
    )
    args = parser.parse_args(argv)

    payload = run_ci_scan(
        args.target,
        profile=args.profile,
        mech_profile=args.mech_profile,
        include_pcba=args.pcba,
        include_compare_fabs=args.compare_fabs,
        include_si=args.si,
    )
    md = render_markdown_report(payload)
    print(md)

    if args.markdown_out:
        out_md = Path(args.markdown_out)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
    if args.json_out:
        out_json = Path(args.json_out)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.fail_on_blocker and payload["total_blockers"] > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
