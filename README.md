# hw-dfm-mcp — Agent-Native Hardware CI/CD & DFM Compiler

[![Hardware DFM CI](https://github.com/Tumjayyy/hw-dfm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Tumjayyy/hw-dfm-mcp/actions/workflows/ci.yml)

A headless **Hardware DFM Compiler & CI/CD Platform** exposed over **MCP (Model Context Protocol)** and CLI (`hw-dfm-ci`) that validates KiCad (`.kicad_pcb`) designs, PCBA assemblies (BOM/CPL), and mechanical enclosures (`.stl`/`.step`) against real factory manufacturing capabilities (JLCPCB, PCBWay, OSH Park, CNC, SLA/FDM) and returns strict, machine-readable JSON reports with exact physical coordinates, concrete `fix_instruction`s, and non-destructive auto-repair.

Built for automated **Design → Validate → Auto-Fix → Pass** loops across local AI coding agents (`stdio`) and cloud deployments (`streamable-http` + Docker).

---

## Core Capabilities

1. **Non-Destructive Headless KiCad DRC (`kicad-cli pcb drc`)**
   - Copies the input `.kicad_pcb` (and optional `.kicad_pro`) into an isolated `tempfile.TemporaryDirectory`, injects the target factory `.kicad_dru` ruleset, refills copper zones (`--refill-zones`), and never modifies the user's original PCB or project DRU file.
2. **Multi-Fab Capability Profiles (7 Real Factory Rulesets)**
   - **JLCPCB**: `jlcpcb_2layer` (`0.127mm` trace, `0.30/0.50mm` via), `jlcpcb_4layer` (`0.09mm` trace, `0.20/0.45mm` via), `jlcpcb_6layer` (ENIG + POFV `0.15/0.35mm` via, `0.075mm` annular ring).
   - **PCBWay**: `pcbway_2layer` (`0.127mm` hard / `0.152mm` zero-surcharge, `0.30/0.55mm` via), `pcbway_4layer` (`0.10mm` trace, `0.20/0.45mm` via).
   - **OSH Park**: `oshpark_2layer` (`0.1524mm` / 6mil, `$5/sq.in` ENIG), `oshpark_4layer` (`0.127mm` / 5mil, `$10/sq.in` ENIG).
3. **Agent-First Pydantic v2 Output Contract**
   - Every violation includes `id`, `severity` (`BLOCKER` | `COST_SURCHARGE` | `WARNING`), `category`, `rule_code`, `component_or_net`, `location_mm` (`x`, `y`, `layer`), `secondary_location_mm`, `item_uuids`, `measured_mm`, `required_mm`, `issue`, `fix_instruction`, and `cost_impact`.
   - Context-window protection for large real-world PCBs: `summary` + `category_breakdown` always report complete totals while `violations` prioritizes `BLOCKER`s first with configurable `max_violations` (default `100`), `truncated_count`, `include_warnings`, and net-grouped `COST_SURCHARGE` items.
4. **DFM-Gated Gerber & Excellon Drill Export + PCBA BOM/CPL Analysis**
   - `export_fab_package` blocks release (`BLOCKED_BY_DFM`) until 0 BLOCKERs remain, then exports verified multi-layer Gerbers + PTH/NPTH Excellon drills into a fab-ready `.zip`.
   - `analyze_pcba_assembly` detects double-sided SMT surcharges, fine-pitch/BGA/0201 packages, missing fiducials, near-edge SMT parts, duplicate designators, and missing LCSC/MPN part numbers, and exports JLCPCB-ready `*_bom.csv` + `*_cpl.csv` (via `kicad-cli pcb export pos`).
5. **Phase 2 Mechanical / CNC / 3D-Print & PCB-Enclosure Interference DFM**
   - `validate_mechanical_dfm` inspects binary/ASCII `.stl` meshes and ISO-10303-21 `.step` B-Rep models (with optional headless `FreeCADCmd` tessellation) across `cnc_aluminum_6061`, `cnc_abs_delrin`, `sla_resin`, and `fdm_3dprint`: checks watertight manifold integrity, raycast wall thickness, unmachinable sharp 3-axis CNC internal vertical corners, fillet radii, overhang ratios, and physical clearance against a `.kicad_pcb` outline.
6. **Dual-Transport MCP Server**
   - Local `stdio` (default) for Antigravity, Claude Code, and Cursor.
   - Cloud-ready `streamable-http` (`/mcp`) with a `GET /health` probe and containerized `Dockerfile`.

---

## Exposed MCP Tools

| Tool | Arguments | Output Model |
| :--- | :--- | :--- |
| `validate_pcb_dfm` | `pcb_path`, `factory_profile="jlcpcb_4layer"`, `refill_zones=True`, `max_violations=100`, `include_warnings=True` | `DFMReport` |
| `auto_fix_pcb_dfm` | `pcb_path`, `factory_profile="jlcpcb_4layer"`, `output_path=None`, `fix_surcharges=False`, `dry_run=False`, `max_iterations=3` | `AutoFixResult` |
| `compare_fab_options` | `pcb_path`, `profiles=None`, `refill_zones=True` | `FabComparisonReport` |
| `get_factory_capabilities` | `factory_profile="jlcpcb_4layer"` | `FactoryCapabilities` |
| `estimate_dfm_cost_risk` | `pcb_path`, `layers=4`, `factory_profile=None` | `CostRiskEstimate` |
| `export_fab_package` | `pcb_path`, `output_dir`, `factory_profile="jlcpcb_4layer"`, `require_dfm_pass=True`, `refill_zones=True` | `FabPackageResult` |
| `analyze_pcba_assembly` | `pcb_path`, `output_dir=None` | `PCBAReport` |
| `validate_mechanical_dfm` | `model_path`, `process_profile="cnc_aluminum_6061"`, `pcb_path=None` | `MechanicalDFMReport` |

---

## Quick Start

### Prerequisites
- Python 3.11+ & [`uv`](https://docs.astral.sh/uv/)
- KiCad 8 / 9 / 10+ (`kicad-cli` on `PATH`, standard OS install directory, or `KICAD_CLI_PATH`)

### Install & Run Tests
```bash
uv sync --python 3.12
uv run --no-sync pytest -v
```

### Run Hardware CI/CD PR Gate CLI (`hw-dfm-ci`)
```bash
# Scan a PCB/CAD folder, compare fabs, run PCBA checks, and generate GitHub PR Markdown + JSON
uv run --no-sync hw-dfm-ci tests/fixtures/valid_4layer.kicad_pcb --pcba --compare-fabs --markdown-out dfm_report.md --fail-on-blocker
```

### Run the Live Self-Healing & Fab Export Demo (over `stdio` MCP)
```bash
# Synthetic broken 4-layer fixture (FAILED -> PATCHED -> PASSED -> Gerber+Drill ZIP)
uv run --no-sync python scripts/demo_self_healing.py

# Real 907 KB open-source GitHub PCB (usbc_eload: 2 real hole-to-hole blockers -> PASSED -> Gerber+Drill ZIP)
uv run --no-sync python scripts/demo_self_healing.py tests/real_world_corpus/usbc_eload/USB-C-Eload-V1.kicad_pcb --profile jlcpcb_2layer
```

### Run the Real-World Open-Source PCB Benchmark
Validated against 13 real open-source KiCad 5/6/7/8/9/10 projects (269 KB – 5.9 MB, 2/4/6/8-layer boards including STM32F4, RP2040, ESP32-P4, Corne split keyboard, USB-C eLoad, Raspberry Pi CM5 carrier, nRF54L Feather, and StickHub): **0 crashes, 0 generic fallback fix instructions across 26 real KiCad DRC violation types**.
```bash
uv run --no-sync python scripts/benchmark_real_world.py
```

### Launch MCP Server
```bash
# Local stdio (default)
uv run --no-sync hw-dfm-mcp --transport stdio

# Cloud / Streamable HTTP (serves /mcp and /health)
uv run --no-sync hw-dfm-mcp --transport streamable-http --host 0.0.0.0 --port 8000
```

### Register in Antigravity (`~/.gemini/config/mcp_config.json`)
Copy and adjust paths from `mcp_config.example.json` into `~/.gemini/config/mcp_config.json`:
```json
{
  "mcpServers": {
    "hw-dfm-mcp": {
      "command": "uv",
      "args": [
        "run",
        "--project",
        "d:\\newera\\hw-dfm-mcp",
        "--no-sync",
        "hw-dfm-mcp",
        "--transport",
        "stdio"
      ],
      "env": {
        "KICAD_CLI_PATH": "C:\\Users\\19144\\AppData\\Local\\Programs\\KiCad\\10.0\\bin\\kicad-cli.exe"
      }
    }
  }
}
```

### Docker (Cloud Deployment)
```bash
docker build -t hw-dfm-mcp:latest .
docker run --rm -p 8000:8000 hw-dfm-mcp:latest
# Health check: curl http://127.0.0.1:8000/health
# MCP endpoint: http://127.0.0.1:8000/mcp
```
