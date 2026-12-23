# Project: Agent-Native Hardware CI/CD & DFM Compiler (MVP)

## 1. Mission & Product Context
You are helping build the MVP of an **Agent-Native Hardware DFM (Design for Manufacturability) Validation & Prototyping Platform**.
- **Core Problem**: Frontier AI models can design PCBs and enclosures, but they fail against real-world factory manufacturing limits (trace width, via size, clearances, pricing tiers). Traditional factory DFM reports are human-readable PDFs that AI agents cannot parse to self-correct.
- **Core Solution**: Build a headless "Hardware Compiler" exposed via **MCP (Model Context Protocol)** that inspects hardware designs against real factory rules (starting with JLCPCB public specs) and returns **machine-readable JSON violation reports with explicit physical fix instructions**, enabling an automated "Design -> Validate -> Auto-Fix -> Pass" loop.

## 2. Strict MVP Scope (Phase 1: Weeks 1-4)
Stay ruthlessly focused. DO NOT over-engineer or expand scope prematurely.
- **IN SCOPE (Phase 1)**:
  1. Headless KiCad (`.kicad_pcb`) DFM & DRC validation engine via `kicad-cli`.
  2. Custom factory rule injection (`.kicad_dru` files based on JLCPCB standard 2-layer & 4-layer public capabilities).
  3. Structured JSON error formatter translating raw KiCad DRC output into actionable AI repair instructions + rough cost-impact warnings.
  4. Local `stdio` MCP Server (architected to also support Streamable HTTP for future cloud deployment).
  5. Automated end-to-end "self-healing" test suite (bad PCB -> MCP detects errors -> script/agent fixes -> passes with 0 blockers).
- **OUT OF SCOPE (Do NOT build yet)**:
  - No user authentication, databases, payment gateways, or full web frontend.
  - No FreeCAD / CNC mechanical module yet (reserved for Phase 2).
  - No paid third-party BOM/ERP API integrations until local mock/public lookup works.

## 3. Tech Stack & Conventions
- **Language & Env**: Python 3.11+, managed via `uv` (`pyproject.toml`).
- **MCP Framework**: `mcp` (official Python SDK / `FastMCP`), supporting both `stdio` (local default) and Streamable HTTP.
- **Schema Validation**: `pydantic` v2 for all tool inputs/outputs.
- **EDA Engine**: Local `kicad-cli` (KiCad 8/9+) or Dockerized `kicad/kicad` Linux image. Use pure-Python S-expression parsing when reading/modifying `.kicad_pcb` files directly.
- **Containerization**: Provide a clean `Dockerfile` wrapping Python + `kicad-cli` so the local engine can deploy to a cloud server later with zero code changes.

## 4. Target Directory Structure

    hw-dfm-mcp/
    ├── AGENTS.md                 # This file
    ├── pyproject.toml            # uv project config
    ├── Dockerfile                # Headless KiCad + Python runtime (cloud-ready)
    rules/
    ├── jlcpcb_2layer.kicad_dru
    ├── jlcpcb_4layer.kicad_dru
    └── jlcpcb_6layer.kicad_dru
    src/
    └── hw_dfm_mcp/
        ├── server.py         # FastMCP/MCPServer entry point & 4 tool definitions
        ├── schemas.py        # Pydantic models for DFM reports, cost estimates & fab packages
        ├── engine/
        │   ├── kicad_runner.py   # Subprocess wrapper for kicad-cli + DRU injection
        │   ├── drc_parser.py     # Maps raw KiCad DRC JSON -> Agent Fix Instructions
        │   ├── fab_exporter.py   # DFM-gated Gerber + Excellon Drill ZIP exporter
        │   └── sexpr.py          # Pure-Python S-expression parser & patcher
        └── pricing/
            └── rules_estimator.py # Rule-based cost & surcharge trigger detector
    └── tests/
        ├── fixtures/             # Minimal valid & intentionally broken .kicad_pcb files
        └── test_dfm_loop.py      # Pytest suite verifying real kicad-cli execution

## 5. Core Engineering Standards
1. **Agent-First Output Contract**:
   Never dump raw `kicad-cli` stdout/JSON directly back to the MCP caller. Every validation tool MUST return a strict Pydantic-validated JSON object containing:
   - `status`: `"PASSED"` | `"FAILED"`
   - `summary`: counts of `BLOCKER`, `WARNING`, `COST_SURCHARGE`
   - `violations`: array where each item has `id`, `severity`, `category`, `component_or_net`, `location_mm` (`x`, `y`, `layer`), `issue`, and a concrete `fix_instruction`.
2. **Never Hallucinate CLI Flags or S-Expression Syntax**:
   Before writing wrapper code for `kicad-cli`, ALWAYS run `kicad-cli --help` and `kicad-cli pcb drc --help` in the terminal to verify exact flags supported by the installed version.
3. **No Fake Mocks for Core Verification**:
   Unit tests for parsers can use fixture JSON, but integration tests MUST invoke the actual `kicad-cli` binary against real `.kicad_pcb` fixture files in `tests/fixtures/`.
4. **Non-Destructive Rule Injection**:
   Never permanently overwrite a user's original `.kicad_pcb` or project `.kicad_dru` file during validation. Always copy inputs to an isolated temporary workspace (`tempfile.TemporaryDirectory`) before injecting factory `.kicad_dru` rules and executing DRC.
