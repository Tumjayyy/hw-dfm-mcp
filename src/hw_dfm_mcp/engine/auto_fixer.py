"""Multi-fab parallel comparator and non-destructive self-healing PCB auto-fixer."""

from __future__ import annotations

import re
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import run_kicad_drc
from hw_dfm_mcp.engine.sexpr import inspect_pcb, patch_pcb_geometry, separate_vias_in_pcb
from hw_dfm_mcp.pricing.rules_estimator import (
    estimate_cost_risk,
    get_profile_spec,
)
from hw_dfm_mcp.schemas import (
    AutoFixResult,
    BoardDimensionsMM,
    DFMReport,
    FabComparisonReport,
    FabOptionSummary,
)


def _extract_target_mm(instruction: str, fallback: float) -> float:
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)?)\s*mm", instruction)
    return float(m.group(1)) if m else fallback


def _default_profiles_for_layers(layers: int) -> list[str]:
    if layers <= 2:
        return ["jlcpcb_2layer", "pcbway_2layer", "oshpark_2layer"]
    if layers <= 4:
        return ["jlcpcb_4layer", "pcbway_4layer", "oshpark_4layer"]
    return ["jlcpcb_6layer", "jlcpcb_4layer", "pcbway_4layer"]


def compare_fab_options(
    pcb_path: str | Path,
    profiles: list[str] | None = None,
    *,
    refill_zones: bool = True,
    kicad_cli: str | Path | None = None,
) -> FabComparisonReport:
    """Compare real KiCad DRC + estimated cost across multiple board houses in parallel."""
    src = Path(pcb_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"PCB file not found: {src}")

    geo = inspect_pcb(src)
    detected_layers = len(geo.copper_layers) or 4
    selected = (
        [p.strip().lower() for p in profiles if p.strip()]
        if profiles
        else _default_profiles_for_layers(detected_layers)
    )
    # Validate all profile names upfront
    specs = [get_profile_spec(p) for p in selected]

    def _eval_one(profile_id: str) -> FabOptionSummary:
        spec = get_profile_spec(profile_id)
        drc_res = run_kicad_drc(
            pcb_path=src,
            factory_profile=spec.profile_id,
            kicad_cli=kicad_cli,
            refill_zones=refill_zones,
        )
        report = parse_drc_report(
            drc_res.raw_report,
            pcb_path=src,
            factory_profile=spec.profile_id,
            kicad_version=drc_res.kicad_version,
            geometry=geo,
            max_violations=25,
            include_warnings=False,
        )
        cost = estimate_cost_risk(
            pcb_path=src,
            layers=spec.layers,
            factory_profile=spec.profile_id,
        )
        pricing_basis = (
            f"3pcs ENIG (${spec.per_sq_in_usd:.0f}/sq.in)"
            if spec.per_sq_in_usd is not None
            else f"5pcs FR4 {spec.layers}L baseline"
        )
        top_blockers = [
            f"[{v.category}] {v.issue}"
            for v in report.violations
            if v.severity == "BLOCKER"
        ][:3]
        return FabOptionSummary(
            factory_profile=spec.profile_id,
            manufacturer=spec.manufacturer,
            display_name=spec.display_name,
            dfm_status=report.status,
            blocker_count=report.summary.BLOCKER,
            surcharge_count=report.summary.COST_SURCHARGE,
            warning_count=report.summary.WARNING,
            cost_risk_level=cost.risk_level,
            estimated_total_usd=cost.estimated_total_usd_5pcs,
            pricing_basis=pricing_basis,
            top_blockers=top_blockers,
        )

    workers = max(1, min(4, len(specs)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        options = list(pool.map(_eval_one, [s.profile_id for s in specs]))

    # Rank: PASSED first, then fewest blockers, then lowest estimated total USD
    options.sort(
        key=lambda o: (
            0 if o.dfm_status == "PASSED" else 1,
            o.blocker_count,
            o.estimated_total_usd,
            o.surcharge_count,
        )
    )
    best = options[0]
    if best.dfm_status == "PASSED":
        reason = (
            f"Recommended '{best.factory_profile}' ({best.manufacturer}): passes DFM with "
            f"0 blockers at lowest estimated cost (${best.estimated_total_usd:.2f}, {best.pricing_basis})."
        )
    else:
        reason = (
            f"No profile passed with 0 blockers yet; '{best.factory_profile}' ({best.manufacturer}) "
            f"is closest with {best.blocker_count} blocker(s) (~${best.estimated_total_usd:.2f})."
        )

    area_cm2 = round((geo.width_mm * geo.height_mm) / 100.0, 2) if geo.outline_bbox else 0.0
    return FabComparisonReport(
        pcb_file=str(src),
        detected_copper_layers=detected_layers,
        board_dimensions_mm=BoardDimensionsMM(
            width_mm=geo.width_mm,
            height_mm=geo.height_mm,
            area_cm2=area_cm2,
            outline_found=geo.outline_bbox is not None,
        ),
        recommended_profile=best.factory_profile,
        recommendation_reason=reason,
        options=options,
    )


def _validate_full(
    pcb_path: Path,
    factory_profile: str,
    *,
    refill_zones: bool,
    kicad_cli: str | Path | None,
) -> DFMReport:
    res = run_kicad_drc(
        pcb_path=pcb_path,
        factory_profile=factory_profile,
        kicad_cli=kicad_cli,
        refill_zones=refill_zones,
    )
    return parse_drc_report(
        res.raw_report,
        pcb_path=pcb_path,
        factory_profile=factory_profile,
        kicad_version=res.kicad_version,
        max_violations=0,
        include_warnings=False,
    )


def auto_fix_pcb_dfm(
    pcb_path: str | Path,
    factory_profile: str = "jlcpcb_4layer",
    *,
    output_path: str | Path | None = None,
    fix_surcharges: bool = False,
    dry_run: bool = False,
    max_iterations: int = 3,
    refill_zones: bool = True,
    kicad_cli: str | Path | None = None,
) -> AutoFixResult:
    """Iteratively repair auto-fixable DFM violations in a copy-on-write .kicad_pcb file.

    Non-destructive by default: writes to `<stem>_fixed.kicad_pcb` unless `output_path`
    is explicitly set to `pcb_path`. When `dry_run=True`, runs all patches and real
    `kicad-cli` re-validation inside a temporary workspace without touching disk.
    """
    src = Path(pcb_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"PCB file not found: {src}")
    spec = get_profile_spec(factory_profile)
    max_iters = max(1, min(5, max_iterations))

    initial = _validate_full(src, spec.profile_id, refill_zones=refill_zones, kicad_cli=kicad_cli)
    needs_work = initial.summary.BLOCKER > 0 or (
        fix_surcharges and initial.summary.COST_SURCHARGE > 0
    )
    if not needs_work:
        return AutoFixResult(
            status="ALREADY_PASSED",
            source_pcb=str(src),
            output_pcb=None,
            factory_profile=spec.profile_id,
            iterations_run=0,
            before_status=initial.status,
            after_status=initial.status,
            before_blockers=initial.summary.BLOCKER,
            after_blockers=initial.summary.BLOCKER,
            before_surcharges=initial.summary.COST_SURCHARGE,
            after_surcharges=initial.summary.COST_SURCHARGE,
            notes=["Board already meets DFM requirements with 0 blockers."],
        )

    all_patches: list[str] = []
    iterations_run = 0
    current_report = initial

    with tempfile.TemporaryDirectory(prefix="hw_dfm_autofix_") as tmp_str:
        work_pcb = Path(tmp_str) / src.name
        shutil.copy2(src, work_pcb)

        for _ in range(max_iters):
            min_track: float | None = None
            min_drill: float | None = None
            min_size: float | None = None
            min_pad_drill: float | None = None
            min_edge: float | None = None
            min_clr: float | None = None
            target_thickness: float | None = None
            via_pairs: list[tuple[str, str, float]] = []

            target_severities = {"BLOCKER", "COST_SURCHARGE"} if fix_surcharges else {"BLOCKER"}
            for v in current_report.violations:
                if v.severity not in target_severities:
                    continue
                if v.category in {"track_width", "track_width_surcharge"}:
                    min_track = max(
                        min_track or 0.0,
                        _extract_target_mm(v.fix_instruction, v.required_mm or spec.safe_track_width_mm),
                    )
                elif v.category in {"via_drill", "via_drill_surcharge"}:
                    min_drill = max(
                        min_drill or 0.0,
                        _extract_target_mm(v.fix_instruction, v.required_mm or spec.safe_via_drill_mm),
                    )
                elif v.category in {"via_diameter", "via_annular_ring"}:
                    min_size = max(
                        min_size or 0.0,
                        _extract_target_mm(v.fix_instruction, v.required_mm or spec.safe_via_diameter_mm),
                        spec.safe_via_diameter_mm,
                    )
                elif v.category == "pad_drill":
                    min_pad_drill = max(
                        min_pad_drill or 0.0,
                        v.required_mm or 0.30,
                    )
                elif v.category == "edge_clearance":
                    min_edge = max(
                        min_edge or 0.0,
                        v.required_mm or spec.limits.min_copper_to_edge_mm,
                    )
                elif v.category == "clearance":
                    min_clr = max(
                        min_clr or 0.0,
                        v.required_mm or spec.limits.min_clearance_mm,
                    )
                elif v.category == "hole_to_hole" and len(v.item_uuids) >= 2:
                    via_pairs.append(
                        (v.item_uuids[0], v.item_uuids[1], v.required_mm or spec.limits.min_hole_to_hole_mm)
                    )
                elif v.category == "board_thickness_surcharge":
                    target_thickness = 1.6

            if min_drill is not None:
                min_size = max(
                    min_size or 0.0,
                    round(min_drill + 2 * spec.limits.min_annular_ring_mm + 0.05, 3),
                )

            iter_patches: list[str] = []
            if any(
                x is not None
                for x in (
                    min_track,
                    min_drill,
                    min_size,
                    min_pad_drill,
                    min_edge,
                    min_clr,
                    target_thickness,
                )
            ):
                iter_patches.extend(
                    patch_pcb_geometry(
                        work_pcb,
                        min_track_width_mm=min_track,
                        min_via_drill_mm=min_drill,
                        min_via_size_mm=min_size,
                        min_pad_drill_mm=min_pad_drill,
                        min_edge_clearance_mm=min_edge,
                        min_track_clearance_mm=min_clr,
                        target_board_thickness_mm=target_thickness,
                    )
                )
            if via_pairs:
                iter_patches.extend(separate_vias_in_pcb(work_pcb, via_pairs))

            if not iter_patches:
                break

            iterations_run += 1
            all_patches.extend(iter_patches)
            current_report = _validate_full(
                work_pcb,
                spec.profile_id,
                refill_zones=refill_zones,
                kicad_cli=kicad_cli,
            )
            still_dirty = current_report.summary.BLOCKER > 0 or (
                fix_surcharges and current_report.summary.COST_SURCHARGE > 0
            )
            if not still_dirty:
                break

        written_out: str | None = None
        if all_patches and not dry_run:
            dst = (
                Path(output_path).resolve()
                if output_path is not None
                else src.with_name(f"{src.stem}_fixed{src.suffix}")
            )
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(work_pcb, dst)
            written_out = str(dst)

    remaining_blockers = [v for v in current_report.violations if v.severity == "BLOCKER"][:25]
    notes: list[str] = []

    if not all_patches:
        status = "NO_AUTO_FIXABLE_VIOLATIONS"
        notes.append(
            "Remaining violations require layout/routing decisions (e.g. unconnected nets, "
            "courtyard collisions, or missing Edge.Cuts) beyond deterministic geometry patching."
        )
    elif dry_run:
        status = "DRY_RUN_PLAN"
        notes.append(
            f"Dry run simulated {len(all_patches)} patch(es) over {iterations_run} iteration(s) "
            f"without writing to disk (blockers: {initial.summary.BLOCKER} -> {current_report.summary.BLOCKER})."
        )
    elif current_report.status == "PASSED":
        status = "FIXED_AND_PASSED"
        notes.append(
            f"Repaired board written to {written_out} and verified PASSED via kicad-cli ({iterations_run} iteration(s))."
        )
    else:
        status = "PARTIALLY_FIXED"
        notes.append(
            f"Reduced blockers from {initial.summary.BLOCKER} to {current_report.summary.BLOCKER}; "
            f"partial repair saved to {written_out}. Inspect remaining_blockers for manual/agent routing fixes."
        )

    return AutoFixResult(
        status=status,  # type: ignore[arg-type]
        source_pcb=str(src),
        output_pcb=written_out,
        factory_profile=spec.profile_id,
        iterations_run=iterations_run,
        before_status=initial.status,
        after_status=current_report.status,
        before_blockers=initial.summary.BLOCKER,
        after_blockers=current_report.summary.BLOCKER,
        before_surcharges=initial.summary.COST_SURCHARGE,
        after_surcharges=current_report.summary.COST_SURCHARGE,
        patches_applied=all_patches,
        remaining_blockers=remaining_blockers,
        notes=notes,
    )
