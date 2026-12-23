"""Headless DFM-gated Gerber & Excellon Drill fabrication package exporter."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import (
    KiCadExecutionError,
    find_kicad_cli,
    run_kicad_drc,
    supports_cli_flag,
)
from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.pricing.rules_estimator import get_profile_spec
from hw_dfm_mcp.schemas import FabPackageResult


_NON_COPPER_LAYERS = [
    "F.Mask",
    "B.Mask",
    "F.SilkS",
    "B.SilkS",
    "F.Paste",
    "B.Paste",
    "Edge.Cuts",
]

_LAYER_SUFFIX_HINTS: dict[str, tuple[str, ...]] = {
    "F.Cu": (".gtl", "-F_Cu.gbr", "-F_Cu.gtl"),
    "B.Cu": (".gbl", "-B_Cu.gbr", "-B_Cu.gbl"),
    "F.Mask": (".gts", "-F_Mask.gbr", "-F_Mask.gts"),
    "B.Mask": (".gbs", "-B_Mask.gbr", "-B_Mask.gbs"),
    "Edge.Cuts": (".gm1", "-Edge_Cuts.gbr", "-Edge_Cuts.gm1"),
}


def _file_matches_layer(filename: str, layer: str) -> bool:
    low = filename.lower()
    if layer in _LAYER_SUFFIX_HINTS:
        return any(low.endswith(s.lower()) for s in _LAYER_SUFFIX_HINTS[layer])
    # Inner copper layers: In1.Cu -> .g2 / .g2l / -In1_Cu.g*
    if layer.startswith("In") and layer.endswith(".Cu"):
        num_str = layer[2:-3]
        if num_str.isdigit():
            idx = int(num_str) + 1  # In1.Cu -> G2, In2.Cu -> G3 ...
            return (
                f"in{num_str}_cu" in low
                or low.endswith(f".g{idx}")
                or low.endswith(f".g{idx}l")
            )
    return layer.lower().replace(".", "_") in low


def export_fab_package(
    pcb_path: str | Path,
    output_dir: str | Path,
    factory_profile: str = "jlcpcb_4layer",
    *,
    require_dfm_pass: bool = True,
    refill_zones: bool = True,
    kicad_cli: str | Path | None = None,
    timeout_s: float = 120.0,
) -> FabPackageResult:
    """Export factory-ready Gerbers + Excellon Drills + ZIP, gated by headless DFM validation."""
    src_pcb = Path(pcb_path).resolve()
    if not src_pcb.is_file():
        raise FileNotFoundError(f"PCB file not found: {src_pcb}")
    if src_pcb.suffix.lower() != ".kicad_pcb":
        raise ValueError(f"Expected a .kicad_pcb file, got: {src_pcb.name}")

    spec = get_profile_spec(factory_profile)

    # 1. Always run headless DFM validation first
    drc_res = run_kicad_drc(
        pcb_path=src_pcb,
        factory_profile=spec.profile_id,
        kicad_cli=kicad_cli,
        refill_zones=refill_zones,
        timeout_s=timeout_s,
    )
    geo = inspect_pcb(src_pcb)
    dfm_report = parse_drc_report(
        drc_res.raw_report,
        pcb_path=src_pcb,
        factory_profile=spec.profile_id,
        kicad_version=drc_res.kicad_version,
        geometry=geo,
    )

    if require_dfm_pass and dfm_report.status != "PASSED":
        return FabPackageResult(
            status="BLOCKED_BY_DFM",
            pcb_file=str(src_pcb),
            factory_profile=spec.profile_id,
            kicad_version=drc_res.kicad_version,
            dfm_status=dfm_report.status,
            dfm_blockers=dfm_report.summary.BLOCKER,
            notes=[
                f"Fabrication export blocked by DFM gate ({dfm_report.summary.BLOCKER} BLOCKER violations).",
                "Run validate_pcb_dfm and resolve all BLOCKER findings (or pass require_dfm_pass=False to force draft export).",
            ],
        )

    cli_path = find_kicad_cli(kicad_cli)
    copper_layers = geo.copper_layers or ["F.Cu", "B.Cu"]
    export_layers = [*copper_layers, *_NON_COPPER_LAYERS]
    layers_arg = ",".join(export_layers)

    out_root = Path(output_dir).resolve()
    gerber_dir = out_root / "gerbers"
    gerber_dir.mkdir(parents=True, exist_ok=True)
    # Clear stale files from previous export in this target directory
    for stale in gerber_dir.iterdir():
        if stale.is_file():
            stale.unlink()

    with tempfile.TemporaryDirectory(prefix="hw_dfm_export_") as tmp_str:
        tmp_dir = Path(tmp_str)
        work_pcb = tmp_dir / src_pcb.name
        shutil.copy2(src_pcb, work_pcb)
        src_pro = src_pcb.with_suffix(".kicad_pro")
        if src_pro.is_file():
            shutil.copy2(src_pro, tmp_dir / src_pro.name)

        # Verified flags against kicad-cli 10.0.9 (`kicad-cli pcb export gerbers --help`)
        gerber_cmd = [
            str(cli_path),
            "pcb",
            "export",
            "gerbers",
            "--output",
            f"{gerber_dir}{Path('/').as_posix()}",
            "--layers",
            layers_arg,
            "--subtract-soldermask",
            "--precision",
            "6",
        ]
        if refill_zones and supports_cli_flag(
            cli_path, ("pcb", "export", "gerbers"), "--check-zones"
        ):
            gerber_cmd.append("--check-zones")
        gerber_cmd.append(str(work_pcb))

        g_proc = subprocess.run(
            gerber_cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if g_proc.returncode != 0:
            raise KiCadExecutionError(
                f"kicad-cli pcb export gerbers failed (exit {g_proc.returncode}): "
                f"{g_proc.stderr.strip() or g_proc.stdout.strip()}"
            )

        # Verified flags against kicad-cli 10.0.9 (`kicad-cli pcb export drill --help`)
        drill_cmd = [
            str(cli_path),
            "pcb",
            "export",
            "drill",
            "--output",
            f"{gerber_dir}{Path('/').as_posix()}",
            "--format",
            "excellon",
            "--drill-origin",
            "absolute",
            "--excellon-zeros-format",
            "decimal",
            "--excellon-units",
            "mm",
            "--excellon-separate-th",
            str(work_pcb),
        ]
        d_proc = subprocess.run(
            drill_cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if d_proc.returncode != 0:
            raise KiCadExecutionError(
                f"kicad-cli pcb export drill failed (exit {d_proc.returncode}): "
                f"{d_proc.stderr.strip() or d_proc.stdout.strip()}"
            )

    exported_files = sorted(
        f for f in gerber_dir.iterdir() if f.is_file() and f.stat().st_size > 0
    )
    drill_files = [f.name for f in exported_files if f.suffix.lower() == ".drl"]
    gerber_files = [
        f.name
        for f in exported_files
        if f.suffix.lower() != ".drl" and not f.name.endswith(".gbrjob")
    ]

    # Verify required manufacturing layers were produced
    required_layers = [*copper_layers, "F.Mask", "B.Mask", "Edge.Cuts"]
    missing_layers = [
        layer
        for layer in required_layers
        if not any(_file_matches_layer(fn, layer) for fn in gerber_files)
    ]

    # Package factory-ready ZIP archive (Gerbers + Excellon drills)
    zip_path = out_root / f"{src_pcb.stem}_{spec.profile_id}_fab.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in exported_files:
            if f.name in gerber_files or f.name in drill_files:
                zf.write(f, arcname=f.name)

    notes = [
        f"Exported {len(gerber_files)} Gerber layers and {len(drill_files)} Excellon drill files into {zip_path.name}.",
        f"DFM validation status: {dfm_report.status} (BLOCKER={dfm_report.summary.BLOCKER}, COST_SURCHARGE={dfm_report.summary.COST_SURCHARGE}).",
    ]
    if missing_layers:
        notes.append(f"Warning: expected layers missing from Gerber output: {', '.join(missing_layers)}.")
    if not drill_files:
        notes.append("Note: no drill files generated (board contains 0 vias and 0 through-hole pads).")

    return FabPackageResult(
        status="EXPORTED",
        pcb_file=str(src_pcb),
        factory_profile=spec.profile_id,
        kicad_version=drc_res.kicad_version,
        dfm_status=dfm_report.status,
        dfm_blockers=dfm_report.summary.BLOCKER,
        output_dir=str(out_root),
        zip_path=str(zip_path),
        copper_layers_exported=copper_layers,
        gerber_files=gerber_files,
        drill_files=drill_files,
        missing_expected_layers=missing_layers,
        notes=notes,
    )
