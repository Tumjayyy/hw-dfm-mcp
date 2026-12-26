"""PCBA (SMT/THT Assembly) DFM analyzer and JLCPCB-ready BOM + CPL exporter."""

from __future__ import annotations

import csv
import re
import shutil
import subprocess
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from hw_dfm_mcp.engine.kicad_runner import (
    KiCadExecutionError,
    find_kicad_cli,
    get_kicad_version,
    supports_cli_flag,
)
from hw_dfm_mcp.engine.sexpr import ComponentRecord, extract_components, inspect_pcb
from hw_dfm_mcp.pricing.jlcpcb_parts import classify_jlcpcb_part
from hw_dfm_mcp.schemas import BOMLineItem, DFMSummary, PCBAFinding, PCBAReport


_ULTRA_SMALL_RE = re.compile(r"(?:^|[^0-9])(0201|01005)(?:[^0-9]|$)")
_BGA_RE = re.compile(r"\b(bga|wlcsp|csp|lga)\b", re.IGNORECASE)
_FIDUCIAL_RE = re.compile(r"(fiducial|^fid\d*$)", re.IGNORECASE)
_MECHANICAL_REF_RE = re.compile(r"^(H|MH|MP|FID|TP|LOGO|G)\d*$", re.IGNORECASE)


def _is_fiducial(comp: ComponentRecord) -> bool:
    return bool(
        _FIDUCIAL_RE.search(comp.footprint)
        or _FIDUCIAL_RE.search(comp.reference)
        or _FIDUCIAL_RE.search(comp.value)
    )


def _is_populated_electrical(comp: ComponentRecord) -> bool:
    if comp.dnp or comp.exclude_from_bom or comp.mount_type == "virtual":
        return False
    if _is_fiducial(comp):
        return False
    if _MECHANICAL_REF_RE.match(comp.reference) and comp.pad_count <= 1:
        return False
    return True


def _export_cpl_via_kicad(
    src_pcb: Path,
    cpl_csv_path: Path,
    *,
    kicad_cli: str | Path | None = None,
    timeout_s: float = 60.0,
) -> tuple[str, int]:
    """Run verified `kicad-cli pcb export pos` and normalize into JLCPCB CPL CSV format."""
    cli_path = find_kicad_cli(kicad_cli)
    kicad_ver = get_kicad_version(cli_path)

    with tempfile.TemporaryDirectory(prefix="hw_dfm_pos_") as tmp_str:
        tmp_dir = Path(tmp_str)
        work_pcb = tmp_dir / src_pcb.name
        raw_pos = tmp_dir / "kicad_pos.csv"
        shutil.copy2(src_pcb, work_pcb)

        # Verified flags against kicad-cli 10.0.9 (`kicad-cli pcb export pos --help`)
        cmd = [
            str(cli_path),
            "pcb",
            "export",
            "pos",
            "--output",
            str(raw_pos),
            "--side",
            "both",
            "--format",
            "csv",
            "--units",
            "mm",
        ]
        if supports_cli_flag(cli_path, ("pcb", "export", "pos"), "--exclude-dnp"):
            cmd.append("--exclude-dnp")
        cmd.append(str(work_pcb))
        proc = subprocess.run(
            cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not raw_pos.is_file():
            raise KiCadExecutionError(
                f"kicad-cli pcb export pos failed (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )

        rows: list[dict[str, str]] = []
        with raw_pos.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ref = (row.get("Ref") or row.get("Designator") or "").strip()
                if not ref:
                    continue
                px = (row.get("PosX") or row.get("Mid X") or "0").strip()
                py = (row.get("PosY") or row.get("Mid Y") or "0").strip()
                rot = (row.get("Rot") or row.get("Rotation") or "0").strip()
                side_raw = (row.get("Side") or row.get("Layer") or "top").strip().lower()
                layer_name = "Bottom" if side_raw.startswith("b") else "Top"
                rows.append(
                    {
                        "Designator": ref,
                        "Mid X": f"{px}mm" if not px.endswith("mm") else px,
                        "Mid Y": f"{py}mm" if not py.endswith("mm") else py,
                        "Layer": layer_name,
                        "Rotation": rot,
                    }
                )

    cpl_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with cpl_csv_path.open("w", encoding="utf-8", newline="") as out_f:
        writer = csv.DictWriter(
            out_f,
            fieldnames=["Designator", "Mid X", "Mid Y", "Layer", "Rotation"],
        )
        writer.writeheader()
        writer.writerows(rows)

    return kicad_ver, len(rows)


def _write_bom_csv(bom_items: list[BOMLineItem], bom_csv_path: Path) -> None:
    bom_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with bom_csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "Comment",
                "Designator",
                "Footprint",
                "LCSC Part #",
                "Quantity",
                "Mount Type",
                "JLCPCB Tier",
                "Suggested Basic Part",
            ],
        )
        writer.writeheader()
        for item in bom_items:
            writer.writerow(
                {
                    "Comment": item.comment,
                    "Designator": ",".join(item.designators),
                    "Footprint": item.footprint,
                    "LCSC Part #": item.part_number or "",
                    "Quantity": item.quantity,
                    "Mount Type": item.mount_type,
                    "JLCPCB Tier": item.jlcpcb_tier,
                    "Suggested Basic Part": item.suggested_basic_part or "",
                }
            )


def analyze_pcba_assembly(
    pcb_path: str | Path,
    output_dir: str | Path | None = None,
    *,
    kicad_cli: str | Path | None = None,
) -> PCBAReport:
    """Analyze SMT/THT assembly manufacturability and optionally export BOM + CPL CSV files."""
    src_pcb = Path(pcb_path).resolve()
    if not src_pcb.is_file():
        raise FileNotFoundError(f"PCB file not found: {src_pcb}")
    if src_pcb.suffix.lower() != ".kicad_pcb":
        raise ValueError(f"Expected a .kicad_pcb file, got: {src_pcb.name}")

    geo = inspect_pcb(src_pcb)
    all_comps = extract_components(src_pcb)

    populated = [c for c in all_comps if _is_populated_electrical(c)]
    dnp_count = sum(1 for c in all_comps if c.dnp)
    smd_comps = [c for c in populated if c.mount_type in {"smd", "mixed"}]
    tht_comps = [c for c in populated if c.mount_type in {"through_hole", "mixed"}]
    top_smd = [c for c in smd_comps if c.side == "top"]
    bot_smd = [c for c in smd_comps if c.side == "bottom"]
    has_fiducial = any(_is_fiducial(c) for c in all_comps)

    if top_smd and bot_smd:
        assembly_sides = "DOUBLE_SIDED"
    elif top_smd:
        assembly_sides = "TOP_ONLY"
    elif bot_smd:
        assembly_sides = "BOTTOM_ONLY"
    else:
        assembly_sides = "NONE"

    # Consolidate BOM lines
    bom_groups: dict[tuple[str, str, str], list[ComponentRecord]] = defaultdict(list)
    for c in populated:
        bom_groups[(c.value or "UNSPECIFIED", c.footprint, c.part_number or "")].append(c)

    bom_items: list[BOMLineItem] = []
    for (val, fp, part_num), group in sorted(bom_groups.items()):
        designators = sorted(c.reference for c in group)
        mtypes = {c.mount_type for c in group}
        mtype = next(iter(mtypes)) if len(mtypes) == 1 else "mixed"
        cls = classify_jlcpcb_part(
            part_number=part_num or None,
            comment=val,
            footprint=fp,
            designators=designators,
            mount_type=mtype,
        )
        bom_items.append(
            BOMLineItem(
                comment=val,
                designators=designators,
                quantity=len(group),
                footprint=fp,
                part_number=part_num or None,
                mount_type=mtype,  # type: ignore[arg-type]
                jlcpcb_tier=cls.tier,
                feeder_fee_usd=cls.feeder_fee_usd,
                suggested_basic_part=cls.suggested_basic_part,
            )
        )

    basic_part_count = sum(1 for b in bom_items if b.jlcpcb_tier == "BASIC")
    extended_lines = [b for b in bom_items if b.jlcpcb_tier == "EXTENDED"]
    extended_part_count = len(extended_lines)
    estimated_extended_fee = round(sum(b.feeder_fee_usd for b in extended_lines), 2)

    findings: list[PCBAFinding] = []

    # 1. Duplicate reference designators (BLOCKER)
    ref_counts = Counter(c.reference for c in populated)
    for ref, cnt in sorted(ref_counts.items()):
        if cnt > 1:
            findings.append(
                PCBAFinding(
                    id="PENDING",
                    severity="BLOCKER",
                    code="DUPLICATE_REFDES",
                    component=ref,
                    issue=f"Reference designator '{ref}' appears {cnt} times on populated footprints.",
                    fix_instruction=f"Re-annotate duplicate footprint '{ref}' so every assembled component has a unique reference designator.",
                    cost_impact="Duplicate designators cause BOM/CPL mismatch and assembly line rejection.",
                )
            )

    # 2. Double-sided SMT assembly (COST_SURCHARGE)
    if assembly_sides == "DOUBLE_SIDED":
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="COST_SURCHARGE",
                code="DOUBLE_SIDED_SMT",
                component=f"Top ({len(top_smd)} SMD) + Bottom ({len(bot_smd)} SMD)",
                issue=f"Board requires double-sided SMT assembly ({len(top_smd)} top, {len(bot_smd)} bottom SMD parts).",
                fix_instruction=(
                    "Move the smaller set of SMD components to a single side if enclosure height permits "
                    "to qualify for single-sided Economic PCBA (1 stencil + 1 reflow pass)."
                ),
                cost_impact="Double-sided PCBA requires Standard assembly tier (+$25-$40 extra stencil & setup fees).",
            )
        )

    # 3. Fine-pitch IC / BGA / 0201 passive checks
    fine_pitch_ics: list[ComponentRecord] = []
    ultra_small_passives: list[ComponentRecord] = []
    near_edge_comps: list[ComponentRecord] = []

    for c in smd_comps:
        if _BGA_RE.search(c.footprint) or (
            c.pad_count >= 12 and c.min_pad_pitch_mm is not None and c.min_pad_pitch_mm <= 0.45
        ):
            fine_pitch_ics.append(c)
        if _ULTRA_SMALL_RE.search(c.footprint):
            ultra_small_passives.append(c)
        if geo.outline_bbox is not None:
            min_x, min_y, max_x, max_y = geo.outline_bbox
            edge_dist = min(
                abs(c.x_mm - min_x),
                abs(max_x - c.x_mm),
                abs(c.y_mm - min_y),
                abs(max_y - c.y_mm),
            )
            if edge_dist < 2.5:
                near_edge_comps.append(c)

    if fine_pitch_ics:
        refs = ", ".join(c.reference for c in fine_pitch_ics[:6])
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="COST_SURCHARGE",
                code="FINE_PITCH_OR_BGA_ASSEMBLY",
                component=refs,
                issue=f"Detected {len(fine_pitch_ics)} fine-pitch/BGA SMT component(s) ({refs}) with pad pitch <= 0.45mm or BGA footprint.",
                fix_instruction=(
                    "Ensure 1:1 paste aperture reduction, ENIG surface finish, and optical fiducials near "
                    f"{refs}; consider >= 0.50mm QFN/LQFP alternatives if X-ray assembly surcharge is undesired."
                ),
                cost_impact="BGA/<=0.4mm pitch packages often require ENIG finish and X-ray inspection (+$20-$50).",
            )
        )

    if ultra_small_passives:
        refs = ", ".join(c.reference for c in ultra_small_passives[:8])
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="COST_SURCHARGE",
                code="ULTRA_SMALL_PASSIVE_0201",
                component=refs,
                issue=f"Detected {len(ultra_small_passives)} ultra-small 0201/01005 passive package(s) ({refs}).",
                fix_instruction=f"Upsize {refs} to 0402 or 0603 packages where space allows to remain on low-cost Economic SMT feeders.",
                cost_impact="0201/01005 packages require high-precision Standard SMT placement (+$25+).",
            )
        )

    # 4. Missing fiducials when fine-pitch or high-pin-count SMT ICs exist
    needs_fiducials = bool(fine_pitch_ics) or any(c.pad_count >= 16 for c in smd_comps)
    if needs_fiducials and not has_fiducial:
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="WARNING",
                code="MISSING_FIDUCIALS",
                component="Board Assembly",
                issue="Board contains fine-pitch or >=16-pin SMT ICs without optical fiducial markers.",
                fix_instruction="Place 3 asymmetric 1.0mm copper fiducials (2.0mm mask opening) on each SMT assembly side near opposite board corners.",
                cost_impact=None,
            )
        )

    # 5. Components near Edge.Cuts (< 2.5mm SMT conveyor clearance)
    if near_edge_comps:
        refs = ", ".join(c.reference for c in near_edge_comps[:8])
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="WARNING",
                code="COMPONENT_NEAR_BOARD_EDGE",
                component=refs,
                issue=f"{len(near_edge_comps)} SMT component(s) ({refs}) sit within 2.5mm of Edge.Cuts.",
                fix_instruction=(
                    "Keep SMD parts >= 3.0mm from panelized conveyor edges or add 5mm breakaway tooling rails "
                    "with tooling holes/fiducials for automated pick-and-place handling."
                ),
                cost_impact="May require panelization with breakaway rails during SMT assembly.",
            )
        )

    # 6. Missing LCSC / MPN part numbers on BOM lines
    missing_mpn_lines = [b for b in bom_items if not b.part_number]
    if missing_mpn_lines:
        sample = ", ".join(f"{b.designators[0]}({b.comment})" for b in missing_mpn_lines[:6])
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="WARNING",
                code="MISSING_PART_NUMBERS",
                component=f"{len(missing_mpn_lines)}/{len(bom_items)} BOM lines",
                issue=f"{len(missing_mpn_lines)} BOM line(s) lack embedded LCSC/MPN part numbers (e.g., {sample}).",
                fix_instruction="Add `(property \"LCSC\" \"Cxxxx\")` or `MPN` fields to schematic symbols / footprints for automated 1-click PCBA BOM matching.",
                cost_impact=None,
            )
        )

    # 7. JLCPCB Extended SMT feeder setup surcharge ($3.00 per unique Extended part)
    if extended_lines:
        ext_sample = ", ".join(f"{b.designators[0]}({b.comment})" for b in extended_lines[:6])
        swappable = [b for b in extended_lines if b.suggested_basic_part]
        if swappable:
            swap_hints = "; ".join(
                f"{b.designators[0]} -> {b.suggested_basic_part}" for b in swappable[:4]
            )
            fix_msg = (
                f"Replace Extended SMT part(s) with drop-in JLCPCB Basic library equivalents to save "
                f"${len(swappable) * 3.0:.2f} in feeder fees: {swap_hints}."
            )
        else:
            fix_msg = (
                "Consolidate unique Extended SMT component values where possible or verify JLCPCB Basic "
                "library equivalents to reduce $3.00/part feeder setup fees."
            )
        findings.append(
            PCBAFinding(
                id="PENDING",
                severity="COST_SURCHARGE",
                code="EXTENDED_PART_FEEDER_FEE",
                component=f"{extended_part_count} unique Extended SMT part(s): {ext_sample}",
                issue=(
                    f"{extended_part_count} unique SMT BOM line(s) are classified as JLCPCB Extended parts "
                    f"({basic_part_count} Basic, {extended_part_count} Extended)."
                ),
                fix_instruction=fix_msg,
                cost_impact=f"JLCPCB charges $3.00/part Extended feeder loading fee (~+${estimated_extended_fee:.2f} USD).",
            )
        )

    # Sort & assign deterministic IDs
    sev_order = {"BLOCKER": 0, "COST_SURCHARGE": 1, "WARNING": 2}
    findings.sort(key=lambda f: (sev_order[f.severity], f.code, f.component))
    numbered = [f.model_copy(update={"id": f"PCBA-{i:03d}"}) for i, f in enumerate(findings, start=1)]

    blockers = sum(1 for f in numbered if f.severity == "BLOCKER")
    warnings = sum(1 for f in numbered if f.severity == "WARNING")
    surcharges = sum(1 for f in numbered if f.severity == "COST_SURCHARGE")

    bom_csv_str: str | None = None
    cpl_csv_str: str | None = None
    kicad_ver: str | None = None
    notes: list[str] = []

    if output_dir is not None:
        out_root = Path(output_dir).resolve()
        bom_path = out_root / f"{src_pcb.stem}_bom.csv"
        cpl_path = out_root / f"{src_pcb.stem}_cpl.csv"
        _write_bom_csv(bom_items, bom_path)
        bom_csv_str = str(bom_path)
        kicad_ver, cpl_rows = _export_cpl_via_kicad(src_pcb, cpl_path, kicad_cli=kicad_cli)
        cpl_csv_str = str(cpl_path)
        notes.append(
            f"Exported BOM ({len(bom_items)} unique lines -> {bom_path.name}) "
            f"and JLCPCB-formatted CPL ({cpl_rows} placements via kicad-cli -> {cpl_path.name})."
        )
    else:
        notes.append("Pass `output_dir` to also export JLCPCB-ready BOM and Pick-and-Place CPL CSV files.")

    return PCBAReport(
        status="PASSED" if blockers == 0 else "FAILED",
        pcb_file=str(src_pcb),
        kicad_version=kicad_ver,
        total_components=len(populated),
        unique_bom_lines=len(bom_items),
        smd_count=len(smd_comps),
        tht_count=len(tht_comps),
        dnp_count=dnp_count,
        top_side_smd_count=len(top_smd),
        bottom_side_smd_count=len(bot_smd),
        assembly_sides=assembly_sides,  # type: ignore[arg-type]
        basic_part_count=basic_part_count,
        extended_part_count=extended_part_count,
        estimated_extended_feeder_fee_usd=estimated_extended_fee,
        summary=DFMSummary(
            BLOCKER=blockers,
            WARNING=warnings,
            COST_SURCHARGE=surcharges,
            total=len(numbered),
        ),
        findings=numbered,
        bom=bom_items,
        bom_csv_path=bom_csv_str,
        cpl_csv_path=cpl_csv_str,
        notes=notes,
    )
