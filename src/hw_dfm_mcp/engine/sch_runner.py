"""Headless KiCad Schematic ERC runner and Agent-First violation translator.

Executes `kicad-cli sch erc --format json --units mm --severity-all` inside an
isolated temporary copy of the schematic project (preserving hierarchical sub-sheets
and project ERC severity settings non-destructively) and translates raw KiCad ERC
findings into strict Pydantic `ERCReport` objects with concrete repair instructions.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hw_dfm_mcp.engine.kicad_runner import (
    KiCadExecutionError,
    find_kicad_cli,
    get_kicad_version,
)
from hw_dfm_mcp.schemas import DFMSummary, ERCReport, ERCViolation, LocationMM, Severity


# Headless CI/Docker environments do not mount desktop GUI symbol/footprint library tables.
# KiCad embeds cached symbol definitions inside `.kicad_sch` `(lib_symbols ...)`, so missing
# host table warnings are non-electrical environment noise.
_IGNORED_HEADLESS_ERC_TYPES = {
    "lib_symbol_issues",
    "footprint_link_issues",
}

_ERC_CATEGORY_MAP: dict[str, str] = {
    "power_pin_not_driven": "power_pin_not_driven",
    "pin_not_driven": "pin_not_driven",
    "pin_not_connected": "pin_not_connected",
    "pin_to_pin": "pin_conflict",
    "label_dangling": "dangling_label",
    "global_label_dangling": "dangling_global_label",
    "hier_label_mismatch": "hierarchical_label_mismatch",
    "sheet_pin_unconnected": "hierarchical_label_mismatch",
    "unconnected_wire_endpoint": "unconnected_wire",
    "wire_dangling": "unconnected_wire",
    "duplicate_reference": "duplicate_reference",
    "unannotated": "unannotated_symbol",
    "multiple_net_names": "multiple_net_names",
    "similar_labels": "similar_net_labels",
    "similar_power": "similar_net_labels",
    "no_connect_connected": "invalid_no_connect",
    "no_connect_dangling": "invalid_no_connect",
    "endpoint_off_grid": "off_grid_endpoint",
    "missing_unit": "missing_symbol_unit",
    "missing_power_pin": "missing_power_pin",
    "duplicate_sheet_name": "duplicate_sheet_name",
    "bus_entry_needed": "bus_connection_error",
    "bus_alias_conflict": "bus_connection_error",
    "different_unit_net": "multi_unit_net_mismatch",
    "different_unit_footprint": "multi_unit_footprint_mismatch",
    "extra_units": "extra_symbol_units",
    "isolated_pin_label": "isolated_pin_label",
    "same_local_global_label": "local_global_label_collision",
    "single_global_label": "single_global_label",
    "lib_symbol_mismatch": "symbol_library_mismatch",
    "four_way_junction": "four_way_junction",
    "unresolved_variable": "unresolved_variable",
}


@dataclass(frozen=True)
class KiCadERCRunResult:
    """Raw structured output from a single isolated headless `kicad-cli sch erc` run."""

    raw_report: dict[str, Any]
    kicad_version: str
    schematic_path: Path


def run_kicad_erc(
    schematic_path: str | Path,
    *,
    kicad_cli: str | Path | None = None,
    timeout_s: float = 90.0,
) -> KiCadERCRunResult:
    """Execute headless KiCad Schematic ERC in an isolated temporary workspace.

    Copies the target `.kicad_sch`, sibling hierarchical `.kicad_sch` sub-sheets,
    and optional `.kicad_pro` / `sym-lib-table` files into a temp directory so source
    schematics are never modified.
    """
    src_sch = Path(schematic_path).resolve()
    if not src_sch.is_file():
        raise FileNotFoundError(f"Schematic file not found: {src_sch}")
    if src_sch.suffix.lower() != ".kicad_sch":
        raise ValueError(f"Expected a .kicad_sch file, got: {src_sch.name}")

    cli_path = find_kicad_cli(kicad_cli)

    with tempfile.TemporaryDirectory(prefix="hw_dfm_erc_") as tmp_str:
        tmp_dir = Path(tmp_str)
        # Copy target schematic plus sibling sub-sheets and project config for hierarchical schematics
        for pattern in ("*.kicad_sch", "*.kicad_pro"):
            for sibling in src_sch.parent.glob(pattern):
                if sibling.is_file():
                    shutil.copy2(sibling, tmp_dir / sibling.name)
        sym_table = src_sch.parent / "sym-lib-table"
        if sym_table.is_file():
            shutil.copy2(sym_table, tmp_dir / sym_table.name)

        work_sch = tmp_dir / src_sch.name
        report_json = tmp_dir / "erc_report.json"

        # Verified flags against kicad-cli 10.0.9 (`kicad-cli sch erc --help`)
        cmd = [
            str(cli_path),
            "sch",
            "erc",
            "--format",
            "json",
            "--units",
            "mm",
            "--severity-all",
            "--output",
            str(report_json),
            str(work_sch),
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not report_json.is_file():
            raise KiCadExecutionError(
                f"kicad-cli sch erc failed (exit {proc.returncode}).\n"
                f"Command: {' '.join(cmd)}\n"
                f"Stdout: {proc.stdout.strip()}\n"
                f"Stderr: {proc.stderr.strip()}"
            )

        try:
            raw_report = json.loads(report_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise KiCadExecutionError(
                f"kicad-cli sch erc produced invalid JSON report: {exc}"
            ) from exc

    kicad_version = str(raw_report.get("kicad_version") or get_kicad_version(cli_path))
    return KiCadERCRunResult(
        raw_report=raw_report,
        kicad_version=kicad_version,
        schematic_path=src_sch,
    )


def _extract_subject(items: list[dict[str, Any]]) -> str:
    descriptions = [str(it.get("description", "")).strip() for it in items if it.get("description")]
    if not descriptions:
        return "Schematic item"
    if len(descriptions) == 1:
        return descriptions[0]
    return f"{descriptions[0]} <-> {descriptions[1]}"


def _extract_location(items: list[dict[str, Any]], sheet: str) -> LocationMM:
    if items and isinstance(items[0].get("pos"), dict):
        pos = items[0]["pos"]
        return LocationMM(
            x=round(float(pos.get("x", 0.0)), 4),
            y=round(float(pos.get("y", 0.0)), 4),
            layer=f"Schematic:{sheet}",
        )
    return LocationMM(x=0.0, y=0.0, layer=f"Schematic:{sheet}")


def _build_erc_fix_instruction(
    rule_code: str,
    category: str,
    subject: str,
    location: LocationMM,
    sheet: str,
    description: str,
) -> str:
    coord = f"({location.x:.2f}mm, {location.y:.2f}mm) on sheet '{sheet}'"

    if category == "power_pin_not_driven":
        return (
            f"Connect power input pin {subject} at {coord} to a power output rail (e.g., regulator output) "
            "or attach a `power:PWR_FLAG` symbol to the power net if supplied via an off-board connector/passive filter."
        )
    if category == "pin_not_driven":
        return (
            f"Drive input pin {subject} at {coord} from a valid output/bidirectional signal or pull-up/pull-down resistor, "
            "or change its pin electrical type if intentionally passive."
        )
    if category == "pin_not_connected":
        return (
            f"Wire pin {subject} at {coord} to its target net, or explicitly terminate it with a "
            "KiCad No-Connect (`no_connect`) flag if the pin is intentionally unused."
        )
    if category == "pin_conflict":
        return (
            f"Resolve electrical pin conflict between {subject} at {coord} (e.g., two outputs or power outputs shorted): "
            "separate the nets, add series isolation/multiplexing, or verify pin electrical directions in the symbol."
        )
    if category in {"dangling_label", "dangling_global_label"}:
        return (
            f"Snap net label {subject} at {coord} directly onto an active wire endpoint or pin, "
            "or delete the unused floating label."
        )
    if category == "hierarchical_label_mismatch":
        return (
            f"Match the hierarchical sheet pin and child sheet hierarchical label for {subject} at {coord} "
            "(exact spelling, case, and pin direction)."
        )
    if category == "unconnected_wire":
        return (
            f"Terminate or trim the dangling wire endpoint ({subject}) at {coord} so it snaps exactly onto "
            "a symbol pin, junction, or net label."
        )
    if category == "duplicate_reference":
        return (
            f"Re-annotate duplicate reference designator {subject} at {coord} so every distinct symbol instance "
            "has a unique reference before PCB netlist export."
        )
    if category == "unannotated_symbol":
        return (
            f"Assign a concrete numeric reference designator (replacing '?') to {subject} at {coord}."
        )
    if category == "multiple_net_names":
        return (
            f"Remove conflicting net aliases on {subject} at {coord} so each continuous electrical net has a single canonical name."
        )
    if category == "similar_net_labels":
        return (
            f"Verify spelling/case of closely named labels {subject} at {coord} to rule out accidental typos "
            "(e.g., `SDA` vs `SDA1` or case-only differences)."
        )
    if category == "invalid_no_connect":
        return (
            f"Remove the misplaced `no_connect` marker at {coord} ({subject}): either delete the flag on a wired pin "
            "or snap it onto an unconnected symbol pin."
        )
    if category == "off_grid_endpoint":
        return (
            f"Snap {subject} at {coord} onto the standard 1.27mm (50mil) schematic grid so wires and pins connect reliably."
        )
    if category in {"missing_symbol_unit", "missing_power_pin", "extra_symbol_units"}:
        return (
            f"Place all required units (including power units) of multi-unit symbol {subject} at {coord} "
            "and ensure no stray extra units exist."
        )
    if category == "duplicate_sheet_name":
        return (
            f"Rename duplicate hierarchical sheet {subject} at {coord} so every sibling sheet has a unique name."
        )
    if category == "bus_connection_error":
        return (
            f"Fix bus syntax or add a proper bus entry between the bus and individual wire for {subject} at {coord}."
        )
    if category in {"multi_unit_net_mismatch", "multi_unit_footprint_mismatch"}:
        return (
            f"Unify shared properties/power nets across all units of {subject} at {coord} so PCB netlist synchronization stays consistent."
        )
    if category == "isolated_pin_label":
        return (
            f"Net label {subject} at {coord} connects to only a single pin: connect a matching net label on the destination "
            "pin/sheet, replace with a global/hierarchical label if crossing sheets, or remove the unused label and place a No-Connect flag."
        )
    if category == "local_global_label_collision":
        return (
            f"Local and global labels share the same name on {subject} at {coord}: standardize on either a local label "
            "(single-sheet scope) or a global/hierarchical label across all sheets to avoid unintended net bridging."
        )
    if category == "single_global_label":
        return (
            f"Global label {subject} at {coord} appears only once: connect its matching destination global label on another sheet "
            "or convert it to a local label if the net is sheet-local."
        )
    if category == "symbol_library_mismatch":
        return (
            f"Update cached symbol {subject} at {coord} from its project symbol library (Tools -> Update Symbols from Library) "
            "to keep pin definitions synchronized."
        )
    if category == "four_way_junction":
        return (
            f"Split the 4-way wire crossing at {coord} ({subject}) into two staggered 3-way T-junctions so connectivity is unambiguous."
        )
    if category == "unresolved_variable":
        return (
            f"Define the missing KiCad text variable referenced by {subject} at {coord} in project properties (`.kicad_pro`) "
            "or replace it with a literal value."
        )
    return (
        f"Resolve schematic ERC '{rule_code}' ({description}) on {subject} at {coord} "
        "and re-run `validate_schematic_erc`."
    )


def parse_erc_report(
    raw_report: dict[str, Any],
    *,
    schematic_path: Path,
    kicad_version: str | None = None,
    max_violations: int = 100,
    include_warnings: bool = True,
) -> ERCReport:
    """Translate raw `kicad-cli sch erc --format json` output into a strict `ERCReport`."""
    version = kicad_version or str(raw_report.get("kicad_version") or "unknown")
    sheets = raw_report.get("sheets") or []
    all_violations: list[ERCViolation] = []
    skipped_lib_warnings = 0

    for sheet_obj in sheets:
        sheet_path = str(sheet_obj.get("path") or "/")
        for v in sheet_obj.get("violations") or []:
            v_type = str(v.get("type") or "erc_violation")
            raw_sev = str(v.get("severity") or "error").lower()
            if raw_sev == "exclusion":
                continue
            if v_type in _IGNORED_HEADLESS_ERC_TYPES:
                skipped_lib_warnings += 1
                continue

            severity: Severity = "BLOCKER" if raw_sev == "error" else "WARNING"
            category = _ERC_CATEGORY_MAP.get(v_type, v_type)
            items = v.get("items") or []
            subject = _extract_subject(items)
            loc = _extract_location(items, sheet_path)
            desc = str(v.get("description") or v_type).strip()
            fix = _build_erc_fix_instruction(v_type, category, subject, loc, sheet_path, desc)

            all_violations.append(
                ERCViolation(
                    id="PENDING",
                    severity=severity,
                    category=category,
                    rule_code=v_type,
                    sheet=sheet_path,
                    component_or_net=subject,
                    location_mm=loc,
                    issue=desc,
                    fix_instruction=fix,
                )
            )

    sev_order = {"BLOCKER": 0, "COST_SURCHARGE": 1, "WARNING": 2}
    all_violations.sort(
        key=lambda item: (
            sev_order[item.severity],
            item.sheet,
            item.category,
            item.location_mm.x,
            item.location_mm.y,
        )
    )

    blockers = sum(1 for v in all_violations if v.severity == "BLOCKER")
    warnings = sum(1 for v in all_violations if v.severity == "WARNING")
    surcharges = sum(1 for v in all_violations if v.severity == "COST_SURCHARGE")
    category_counts = dict(sorted(Counter(v.category for v in all_violations).items()))

    visible = [v for v in all_violations if include_warnings or v.severity != "WARNING"]
    truncated_count = 0
    if max_violations > 0 and len(visible) > max_violations:
        truncated_count = len(visible) - max_violations
        visible = visible[:max_violations]

    numbered = [
        v.model_copy(update={"id": f"ERC-{idx:03d}"})
        for idx, v in enumerate(visible, start=1)
    ]

    notes: list[str] = []
    if skipped_lib_warnings:
        notes.append(
            f"Filtered {skipped_lib_warnings} headless symbol/footprint library-table lookup warning(s); "
            "embedded schematic `(lib_symbols ...)` definitions were checked directly."
        )
    if blockers == 0:
        notes.append("Schematic passed ERC with 0 electrical blockers.")

    return ERCReport(
        status="PASSED" if blockers == 0 else "FAILED",
        schematic_file=str(schematic_path),
        kicad_version=version,
        sheets_checked=len(sheets) or 1,
        summary=DFMSummary(
            BLOCKER=blockers,
            WARNING=warnings,
            COST_SURCHARGE=surcharges,
            total=len(all_violations),
        ),
        category_breakdown=category_counts,
        truncated_count=truncated_count,
        violations=numbered,
        notes=notes,
    )


def validate_schematic_erc(
    schematic_path: str | Path,
    *,
    max_violations: int = 100,
    include_warnings: bool = True,
    kicad_cli: str | Path | None = None,
) -> ERCReport:
    """High-level helper executing headless `kicad-cli sch erc` and returning an `ERCReport`."""
    run_res = run_kicad_erc(schematic_path, kicad_cli=kicad_cli)
    return parse_erc_report(
        run_res.raw_report,
        schematic_path=run_res.schematic_path,
        kicad_version=run_res.kicad_version,
        max_violations=max_violations,
        include_warnings=include_warnings,
    )
