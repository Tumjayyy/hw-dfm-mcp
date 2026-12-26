# hw-dfm-mcp — Agent-Native Hardware CI/CD & DFM Compiler

[![Hardware DFM CI](https://github.com/Tumjayyy/hw-dfm-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Tumjayyy/hw-dfm-mcp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Tumjayyy/hw-dfm-mcp)](https://github.com/Tumjayyy/hw-dfm-mcp/releases)

A headless **Hardware DFM Compiler & CI/CD Platform** exposed over **MCP (Model Context Protocol)**, CLI (`hw-dfm-ci`), and a reusable **GitHub Action** that validates KiCad schematics (`.kicad_sch`), PCBs (`.kicad_pcb`), PCBA BOM/CPL assemblies (including JLCPCB Basic vs Extended feeder fees), and mechanical enclosures (`.stl`/`.step`) against real factory manufacturing limits (JLCPCB, PCBWay, OSH Park, CNC, SLA/FDM) — returning strict, machine-readable JSON reports with exact coordinates, visual violation SVG overlays, concrete `fix_instruction`s, and non-destructive auto-repair.

Built for automated **Schematic ERC → PCB DFM → Visual Inspection → Auto-Fix → Gerber/BOM Release** loops across local AI coding agents (`stdio`) and cloud deployments (`streamable-http` + GHCR Docker).

---

## Core Capabilities

1. **Non-Destructive Headless KiCad PCB DRC (`kicad-cli pcb drc`) & Schematic ERC (`kicad-cli sch erc`)**
   - Copies the input `.kicad_pcb` (and `.kicad_pro`) or `.kicad_sch` (with sibling hierarchical sub-sheets) into an isolated `tempfile.TemporaryDirectory`, injects the target factory `.kicad_dru` ruleset, refills copper zones (`--refill-zones`), and never modifies source files.
   - `validate_schematic_erc` catches undriven power pins, unconnected pins, dangling labels/wires, pin conflicts, and duplicates with concrete schematic repair steps while filtering headless library-table noise.
2. **Multi-Fab Capability Profiles (7 Real Factory Rulesets) & Parallel Comparison**
   - **JLCPCB**: `jlcpcb_2layer` (`0.127mm` trace, `0.30/0.50mm` via), `jlcpcb_4layer` (`0.09mm` trace, `0.20/0.45mm` via), `jlcpcb_6layer` (ENIG + POFV `0.15/0.35mm` via, `0.075mm` annular ring).
   - **PCBWay**: `pcbway_2layer` (`0.127mm` hard / `0.152mm` zero-surcharge, `0.30/0.55mm` via), `pcbway_4layer` (`0.10mm` trace, `0.20/0.45mm` via).
   - **OSH Park**: `oshpark_2layer` (`0.1524mm` / 6mil, `$5/sq.in` ENIG), `oshpark_4layer` (`0.127mm` / 5mil, `$10/sq.in` ENIG).
   - `compare_fab_options` runs parallel real DRC + cost estimates across matching board houses and ranks the cheapest passing option.
3. **Visual Violation SVG Overlay Renderer (`render_pcb_violations`)**
   - Plots top or mirrored bottom board layers via `kicad-cli pcb export svg` and injects color-coded `BLOCKER` (red), `COST_SURCHARGE` (amber), and `WARNING` (cyan) crosshair callouts, pairwise clearance links, hover tooltips, and a dark HUD summary banner.
4. **Copy-on-Write Auto-Fix & DFM-Gated Gerber/Drill Release**
   - `auto_fix_pcb_dfm` iteratively repairs track/arc widths, via drills/diameters/annular rings, PTH pad drills, track/edge clearances, pairwise via hole-to-hole separation, and board thickness into `<stem>_fixed.kicad_pcb` (with `dry_run` support).
   - `export_fab_package` blocks release (`BLOCKED_BY_DFM`) until 0 BLOCKERs remain, then exports verified multi-layer Gerbers + PTH/NPTH Excellon drills into a fab-ready `.zip`.
5. **PCBA Assembly DFM & JLCPCB Basic vs Extended Parts Fee Intelligence**
   - `analyze_pcba_assembly` classifies BOM lines into JLCPCB `BASIC` (`$0`) vs `EXTENDED` (`$3/unique part` feeder setup fee), recommends drop-in Basic `Cxxxx` LCSC replacements, checks double-sided SMT, BGA/fine-pitch, 0201 passives, fiducials, edge clearance, and exports JLCPCB-ready `*_bom.csv` + `*_cpl.csv`.
6. **High-Speed Signal Integrity & Differential Pair Analyzer (`validate_signal_integrity`)**
   - Automatically discovers USB, Ethernet (`TD`/`RD`/`MDI`), HDMI/MIPI/PCIe/LVDS, CAN/RS485, and `_P`/`_N` differential pairs directly from `.kicad_pcb` copper geometry; calculates exact length skew (`mm` & `ps`), microstrip $Z_0$ and edge-coupled $Z_{\text{diff}}$ against real factory stackups (`jlcpcb_4layer_7628`, `jlcpcb_4layer_3313`, `jlcpcb_6layer_3313`, `pcbway_4layer`, `oshpark_4layer`), via symmetry, coupling ratio, and sharp 90° bends — outputting binary-searched target widths and serpentine meander instructions.
7. **Built-In Interactive Web DFM Studio (`GET /`) & Turnkey Cloud Deployment**
   - Running `--transport streamable-http` (or the GHCR Docker container / `fly.toml`) serves an interactive browser dashboard at `/` alongside `/mcp` and `/health`: drag-and-drop `.kicad_pcb` or `.kicad_sch`, inspect zoomable annotated SVGs, review PCBA/SI/Multi-Fab reports, and trigger 1-click Auto-Fix + download of repaired `.kicad_pcb`.
8. **Mechanical / CNC / 3D-Print & PCB-Enclosure Interference DFM**
   - `validate_mechanical_dfm` inspects binary/ASCII `.stl` meshes and ISO-10303-21 `.step` B-Rep models across `cnc_aluminum_6061`, `cnc_abs_delrin`, `sla_resin`, and `fdm_3dprint` (watertightness, raycast wall thickness, sharp 3-axis CNC internal vertical corners, fillet radii, overhang ratios, and physical clearance against a `.kicad_pcb`).

---

## Exposed MCP Tools (11)

| Tool | Arguments | Output Model |
| :--- | :--- | :--- |
| `validate_pcb_dfm` | `pcb_path`, `factory_profile="jlcpcb_4layer"`, `refill_zones=True`, `max_violations=100`, `include_warnings=True` | `DFMReport` |
| `validate_schematic_erc` | `schematic_path`, `max_violations=100`, `include_warnings=True` | `ERCReport` |
| `validate_signal_integrity` | `pcb_path`, `stackup_profile="auto"` | `SignalIntegrityReport` |
| `render_pcb_violations` | `pcb_path`, `output_path`, `factory_profile="jlcpcb_4layer"`, `side="top"`, `refill_zones=True`, `include_warnings=True`, `max_markers=50` | `VisualRenderResult` |
| `auto_fix_pcb_dfm` | `pcb_path`, `factory_profile="jlcpcb_4layer"`, `output_path=None`, `fix_surcharges=False`, `dry_run=False`, `max_iterations=3` | `AutoFixResult` |
| `compare_fab_options` | `pcb_path`, `profiles=None`, `refill_zones=True` | `FabComparisonReport` |
| `get_factory_capabilities` | `factory_profile="jlcpcb_4layer"` | `FactoryCapabilities` |
| `estimate_dfm_cost_risk` | `pcb_path`, `layers=4`, `factory_profile=None` | `CostRiskEstimate` |
| `export_fab_package` | `pcb_path`, `output_dir`, `factory_profile="jlcpcb_4layer"`, `require_dfm_pass=True`, `refill_zones=True` | `FabPackageResult` |
| `analyze_pcba_assembly` | `pcb_path`, `output_dir=None` | `PCBAReport` |
| `validate_mechanical_dfm` | `model_path`, `process_profile="cnc_aluminum_6061"`, `pcb_path=None` | `MechanicalDFMReport` |

---

## Zero-Config GitHub Actions CI/CD (Drop into Any Hardware Repo)

Add `.github/workflows/hardware-dfm.yml` to any KiCad / CAD repository to run headless PCB DFM, Schematic ERC, PCBA Basic/Extended cost checks, and Mechanical STL/STEP fit checks on every Pull Request with automatic Step Summary & sticky PR comments:

```yaml
name: Hardware DFM Gate
on: [pull_request]

permissions:
  contents: read
  pull-requests: write

jobs:
  dfm-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: Tumjayyy/hw-dfm-mcp@v0.4.0
        with:
          target: hardware/          # folder or single .kicad_pcb / .kicad_sch / .stl / .step
          profile: auto              # auto-detects 2/4/6-layer JLCPCB profile (or set pcbway_4layer / oshpark_4layer)
          pcba: "true"               # includes JLCPCB Basic vs Extended $3 feeder fee breakdown
          compare-fabs: "true"       # parallel JLCPCB vs PCBWay vs OSH Park cost ranking
          fail-on-blocker: "true"
          post-pr-comment: "true"
```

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
# Scan a PCB / Schematic / CAD folder, compare fabs, run PCBA checks, and generate PR Markdown + JSON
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

### Docker (GHCR Prebuilt Image or Local Build)
```bash
# Pull prebuilt image from GitHub Container Registry (includes KiCad + Python + 7 factory rulesets)
docker run --rm -p 8000:8000 ghcr.io/tumjayyy/hw-dfm-mcp:latest
# Web DFM Studio UI : http://127.0.0.1:8000/
# MCP endpoint      : http://127.0.0.1:8000/mcp
# Health check      : curl http://127.0.0.1:8000/health

# One-command Fly.io cloud deployment (uses included fly.toml)
fly launch --no-deploy && fly deploy

# Or run the PR Gate CLI directly via Docker
docker run --rm -v "$PWD:/workspace:ro" --entrypoint hw-dfm-ci ghcr.io/tumjayyy/hw-dfm-mcp:latest /workspace --pcba --fail-on-blocker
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
