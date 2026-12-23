"""Benchmark hw-dfm-mcp across real-world open-source KiCad PCBs.

Usage:
    uv run --no-sync python scripts/benchmark_real_world.py
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import find_kicad_cli, run_kicad_drc
from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.pricing.rules_estimator import estimate_cost_risk


REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "tests" / "real_world_corpus"


def _discover_kicad_demos() -> list[tuple[str, Path]]:
    try:
        cli_path = find_kicad_cli()
    except Exception:
        return []
    demos_root = cli_path.parents[1] / "share" / "kicad" / "demos"
    candidates = [
        ("kicad_cm5_minima", demos_root / "cm5_minima" / "CM5_MINIMA_3.kicad_pcb"),
        ("kicad_nrf54l_feather", demos_root / "royalblue54L_feather" / "RoyalBlue54L-Feather.kicad_pcb"),
        ("kicad_stickhub", demos_root / "stickhub" / "StickHub.kicad_pcb"),
    ]
    return [(slug, p) for slug, p in candidates if p.is_file()]


def main() -> int:
    boards: list[tuple[str, Path]] = []
    manifest_path = CORPUS_DIR / "MANIFEST.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest:
            p = CORPUS_DIR / item["local_file"]
            if p.is_file():
                boards.append((item["slug"], p))
    boards.extend(_discover_kicad_demos())

    if not boards:
        print("No real-world PCB files found to benchmark.")
        return 1

    raw_types: Counter[str] = Counter()
    crashes = 0
    generic_fallbacks = 0

    print(
        f"{'Project':22s} {'Size':>7s} {'L':>2s} {'Profile':13s} {'Status':6s} "
        f"{'BLK':>4s} {'SUR':>4s} {'WRN':>4s} {'CostRisk':8s} {'Parse':>7s} {'DRC':>6s}"
    )
    print("-" * 100)

    for slug, pcb_path in boards:
        try:
            t0 = time.perf_counter()
            geo = inspect_pcb(pcb_path)
            parse_ms = (time.perf_counter() - t0) * 1000.0
            layers = len(geo.copper_layers) or 4
            if layers <= 2:
                profile = "jlcpcb_2layer"
            elif layers <= 4:
                profile = "jlcpcb_4layer"
            else:
                profile = "jlcpcb_6layer"

            cost = estimate_cost_risk(pcb_path, layers=layers)

            t1 = time.perf_counter()
            run_res = run_kicad_drc(pcb_path, factory_profile=profile, refill_zones=True)
            drc_s = time.perf_counter() - t1

            report = parse_drc_report(
                run_res.raw_report,
                pcb_path=pcb_path,
                factory_profile=profile,
                kicad_version=run_res.kicad_version,
                geometry=geo,
            )

            for v in run_res.raw_report.get("violations", []) or []:
                raw_types[v.get("type", "unknown")] += 1
            for v in report.violations:
                if v.fix_instruction.startswith("Inspect and adjust "):
                    generic_fallbacks += 1

            print(
                f"{slug:22s} {pcb_path.stat().st_size/1024:6.0f}K {layers:2d} "
                f"{profile:13s} {report.status:6s} {report.summary.BLOCKER:4d} "
                f"{report.summary.COST_SURCHARGE:4d} {report.summary.WARNING:4d} "
                f"{cost.risk_level:8s} {parse_ms:5.0f}ms {drc_s:5.1f}s"
            )
        except Exception as exc:
            crashes += 1
            print(f"{slug:22s} CRASH: {type(exc).__name__}: {exc}")

    print("-" * 100)
    print(
        f"Boards: {len(boards)} | Crashes: {crashes} | Distinct KiCad DRC types: {len(raw_types)} | "
        f"Generic fallback fix_instructions: {generic_fallbacks}"
    )
    return 0 if crashes == 0 and generic_fallbacks == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
