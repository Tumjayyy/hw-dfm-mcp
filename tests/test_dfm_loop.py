"""Unit, real kicad-cli integration, MCP protocol, and self-healing DFM loop tests."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import httpx2
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from hw_dfm_mcp.cli import main as ci_main
from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import find_kicad_cli, get_kicad_version, supports_cli_flag
from hw_dfm_mcp.engine.sexpr import (
    dumps_sexpr,
    inspect_pcb,
    parse_sexpr,
    patch_pcb_geometry,
    separate_vias_in_pcb,
)
from hw_dfm_mcp.engine.signal_integrity import (
    calc_microstrip_impedance,
    resolve_stackup,
    solve_target_width_mm,
)
from hw_dfm_mcp.pricing.jlcpcb_parts import classify_jlcpcb_part
from hw_dfm_mcp.schemas import (
    AutoFixResult,
    CostRiskEstimate,
    DFMReport,
    ERCReport,
    FabComparisonReport,
    FabPackageResult,
    FactoryCapabilities,
    MechanicalDFMReport,
    PCBAReport,
    SignalIntegrityReport,
    VisualRenderResult,
)
from hw_dfm_mcp.server import (
    analyze_pcba_assembly,
    auto_fix_pcb_dfm,
    compare_fab_options,
    estimate_dfm_cost_risk,
    export_fab_package,
    get_factory_capabilities,
    mcp,
    render_pcb_violations,
    validate_mechanical_dfm,
    validate_pcb_dfm,
    validate_schematic_erc,
    validate_signal_integrity,
)


FIXTURES_DIR = Path(__file__).parent / "fixtures"
CORPUS_DIR = Path(__file__).parent / "real_world_corpus"
VALID_4L_PCB = FIXTURES_DIR / "valid_4layer.kicad_pcb"
BROKEN_4L_PCB = FIXTURES_DIR / "broken_4layer.kicad_pcb"
SURCHARGE_PCB = FIXTURES_DIR / "surcharge_board.kicad_pcb"
REALISTIC_4L_PCB = FIXTURES_DIR / "realistic_mcu_4layer.kicad_pcb"
VALID_ENCLOSURE_STL = FIXTURES_DIR / "valid_enclosure_cnc.stl"
BROKEN_ENCLOSURE_STL = FIXTURES_DIR / "broken_enclosure_cnc.stl"
SMALL_FILLET_STEP = FIXTURES_DIR / "small_fillet_bracket.step"
VALID_SCH = FIXTURES_DIR / "valid_circuit.kicad_sch"
BROKEN_SCH = FIXTURES_DIR / "broken_circuit.kicad_sch"

EXPECTED_MCP_TOOLS = {
    "validate_pcb_dfm",
    "validate_schematic_erc",
    "validate_signal_integrity",
    "render_pcb_violations",
    "get_factory_capabilities",
    "estimate_dfm_cost_risk",
    "export_fab_package",
    "analyze_pcba_assembly",
    "validate_mechanical_dfm",
    "compare_fab_options",
    "auto_fix_pcb_dfm",
}


# ---------------------------------------------------------------------------
# 1. Environment & Parser Unit Tests
# ---------------------------------------------------------------------------


def test_kicad_cli_available_and_version_parses() -> None:
    cli_path = find_kicad_cli()
    assert cli_path.is_file()
    version = get_kicad_version(cli_path)
    assert re.match(r"^\d+\.\d+", version), f"Unexpected KiCad version string: {version!r}"


def test_sexpr_roundtrip_and_inspection() -> None:
    raw = VALID_4L_PCB.read_text(encoding="utf-8")
    parsed = parse_sexpr(raw)
    reserialized = dumps_sexpr(parsed)
    reparsed = parse_sexpr(reserialized)
    assert parsed == reparsed

    summary = inspect_pcb(VALID_4L_PCB)
    assert len(summary.copper_layers) == 4
    assert summary.width_mm == pytest.approx(50.0)
    assert summary.height_mm == pytest.approx(40.0)
    assert len(summary.segments) == 6
    assert len(summary.vias) == 3
    assert summary.footprint_count == 2


def test_drc_parser_unit_fixture_json() -> None:
    sample_raw = {
        "kicad_version": "10.0.9",
        "unconnected_items": [],
        "violations": [
            {
                "type": "track_width",
                "severity": "error",
                "description": "Track width (rule 'jlcpcb_4l_min_track_width' min width 0.0900 mm; actual 0.0800 mm)",
                "items": [
                    {
                        "description": "Track [USB_DP] on F.Cu, length 10.0000 mm",
                        "pos": {"x": 12.5, "y": 18.25},
                    }
                ],
            },
            {
                "type": "lib_footprint_issues",
                "severity": "warning",
                "description": "The current configuration does not include the footprint library 'Local'",
                "items": [{"description": "Footprint R1", "pos": {"x": 1.0, "y": 1.0}}],
            },
        ],
    }

    report = parse_drc_report(
        sample_raw,
        pcb_path=Path("nonexistent_unit_only.kicad_pcb"),
        factory_profile="jlcpcb_4layer",
        geometry=None,
    )
    assert report.status == "FAILED"
    assert report.summary.BLOCKER == 1
    assert report.summary.WARNING == 0  # lib_footprint_issues filtered
    assert len(report.violations) == 1
    v = report.violations[0]
    assert v.id == "DFM-001"
    assert v.severity == "BLOCKER"
    assert v.category == "track_width"
    assert "USB_DP" in v.component_or_net
    assert v.location_mm.x == pytest.approx(12.5)
    assert v.location_mm.y == pytest.approx(18.25)
    assert v.location_mm.layer == "F.Cu"
    assert v.measured_mm == pytest.approx(0.08)
    assert v.required_mm == pytest.approx(0.09)
    assert "0.100mm" in v.fix_instruction


# ---------------------------------------------------------------------------
# 2. Real Headless kicad-cli Integration Tests (No Mocks)
# ---------------------------------------------------------------------------


def test_validate_valid_4layer_pcb_passes() -> None:
    report = validate_pcb_dfm(str(VALID_4L_PCB), factory_profile="jlcpcb_4layer")
    assert isinstance(report, DFMReport)
    assert report.status == "PASSED"
    assert report.summary.BLOCKER == 0
    assert report.summary.WARNING == 0
    assert report.summary.COST_SURCHARGE == 0
    assert report.violations == []
    assert report.factory_profile == "jlcpcb_4layer"


def test_validate_broken_4layer_pcb_detects_all_dfm_blockers_non_destructively(
    tmp_path: Path,
) -> None:
    # Copy broken PCB into tmp_path alongside a sentinel user .kicad_dru to verify non-destructive behavior
    pcb_copy = tmp_path / "board_under_test.kicad_pcb"
    shutil.copy2(BROKEN_4L_PCB, pcb_copy)
    original_pcb_bytes = pcb_copy.read_bytes()

    sentinel_dru = tmp_path / "board_under_test.kicad_dru"
    sentinel_content = "(version 1)\n# USER ORIGINAL RULES - MUST NOT BE MODIFIED\n"
    sentinel_dru.write_text(sentinel_content, encoding="utf-8")

    report = validate_pcb_dfm(str(pcb_copy), factory_profile="jlcpcb_4layer")

    # Non-destructive guarantee
    assert pcb_copy.read_bytes() == original_pcb_bytes
    assert sentinel_dru.read_text(encoding="utf-8") == sentinel_content

    # Actionable structured JSON contract
    assert report.status == "FAILED"
    assert report.summary.BLOCKER >= 6
    categories = {v.category for v in report.violations if v.severity == "BLOCKER"}
    assert {
        "track_width",
        "via_drill",
        "via_diameter",
        "via_annular_ring",
        "clearance",
        "edge_clearance",
    }.issubset(categories)

    for v in report.violations:
        assert v.id.startswith("DFM-")
        assert v.fix_instruction.strip() != ""
        assert v.component_or_net.strip() != ""
        assert v.location_mm.layer.strip() != ""


def test_factory_profile_switching_changes_real_drc_outcome() -> None:
    """surcharge_board passes jlcpcb_4layer (with COST_SURCHARGE) but fails jlcpcb_2layer (BLOCKER)."""
    report_4l = validate_pcb_dfm(str(SURCHARGE_PCB), factory_profile="jlcpcb_4layer")
    assert report_4l.status == "PASSED"
    assert report_4l.summary.BLOCKER == 0
    assert report_4l.summary.COST_SURCHARGE == 3
    surcharge_cats = {v.category for v in report_4l.violations}
    assert {
        "board_size_surcharge",
        "track_width_surcharge",
        "via_drill_surcharge",
    } == surcharge_cats

    report_2l = validate_pcb_dfm(str(SURCHARGE_PCB), factory_profile="jlcpcb_2layer")
    assert report_2l.status == "FAILED"
    assert report_2l.summary.BLOCKER >= 2
    blocker_cats_2l = {v.category for v in report_2l.violations if v.severity == "BLOCKER"}
    assert "track_width" in blocker_cats_2l
    assert "via_drill" in blocker_cats_2l
    assert "via_diameter" in blocker_cats_2l


# ---------------------------------------------------------------------------
# 3. Capabilities, Cost Risk Estimator, and MCP Protocol Tests
# ---------------------------------------------------------------------------


def test_get_factory_capabilities_profiles() -> None:
    cap4 = get_factory_capabilities("jlcpcb_4layer")
    assert isinstance(cap4, FactoryCapabilities)
    assert cap4.layers == 4
    assert cap4.standard_limits.min_track_width_mm == pytest.approx(0.09)
    assert cap4.standard_limits.min_via_drill_mm == pytest.approx(0.20)
    assert cap4.standard_limits.min_via_diameter_mm == pytest.approx(0.45)
    assert cap4.standard_limits.min_copper_to_edge_mm == pytest.approx(0.30)
    assert Path(cap4.dru_file).is_file()

    cap2 = get_factory_capabilities("jlcpcb_2layer")
    assert cap2.layers == 2
    assert cap2.standard_limits.min_track_width_mm == pytest.approx(0.127)
    assert Path(cap2.dru_file).is_file()

    cap6 = get_factory_capabilities("jlcpcb_6layer")
    assert cap6.layers == 6
    assert cap6.standard_limits.min_via_drill_mm == pytest.approx(0.15)
    assert cap6.standard_limits.min_via_diameter_mm == pytest.approx(0.35)
    assert cap6.standard_limits.min_annular_ring_mm == pytest.approx(0.075)
    assert Path(cap6.dru_file).is_file()

    with pytest.raises(ValueError, match="Unknown factory_profile"):
        get_factory_capabilities("unknown_fab")


def test_estimate_dfm_cost_risk_tiers() -> None:
    low = estimate_dfm_cost_risk(str(VALID_4L_PCB), layers=4)
    assert isinstance(low, CostRiskEstimate)
    assert low.risk_level == "LOW"
    assert low.estimated_tier == "STANDARD_PROTOTYPE"
    assert low.estimated_surcharge_usd == 0.0
    assert low.surcharge_triggers == []

    med = estimate_dfm_cost_risk(str(SURCHARGE_PCB), layers=4)
    assert med.risk_level == "MEDIUM"
    assert med.estimated_tier == "EXTENDED_SURCHARGE"
    assert med.estimated_surcharge_usd > 0.0
    assert {t.code for t in med.surcharge_triggers} >= {
        "BOARD_SIZE_OVER_100MM",
        "FINE_TRACK_SURCHARGE_RISK",
        "SMALL_VIA_DRILL_SURCHARGE",
    }

    high = estimate_dfm_cost_risk(str(BROKEN_4L_PCB), layers=4)
    assert high.risk_level == "HIGH"
    assert high.estimated_tier == "UNMANUFACTURABLE_STANDARD"
    assert any(t.severity == "BLOCKER" for t in high.surcharge_triggers)


def test_mcp_server_registers_and_executes_all_tools() -> None:
    async def _run_mcp_checks() -> None:
        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        assert tool_names == EXPECTED_MCP_TOOLS

        # Invoke get_factory_capabilities over MCP dispatcher
        cap_result = await mcp.call_tool(
            "get_factory_capabilities",
            {"factory_profile": "jlcpcb_4layer"},
        )
        # Validate JSON payload returned via MCP content / structured output
        if isinstance(cap_result, tuple):
            _, structured = cap_result
            cap_model = FactoryCapabilities.model_validate(structured)
        else:
            payload = (
                cap_result.structuredContent
                if getattr(cap_result, "structuredContent", None)
                else json.loads(cap_result.content[0].text)
            )
            cap_model = FactoryCapabilities.model_validate(payload)
        assert cap_model.profile_id == "jlcpcb_4layer"

        # Invoke validate_pcb_dfm over MCP dispatcher
        val_result = await mcp.call_tool(
            "validate_pcb_dfm",
            {"pcb_path": str(VALID_4L_PCB), "factory_profile": "jlcpcb_4layer"},
        )
        if isinstance(val_result, tuple):
            _, structured = val_result
            dfm_model = DFMReport.model_validate(structured)
        else:
            payload = (
                val_result.structuredContent
                if getattr(val_result, "structuredContent", None)
                else json.loads(val_result.content[0].text)
            )
            dfm_model = DFMReport.model_validate(payload)
        assert dfm_model.status == "PASSED"
        assert dfm_model.summary.BLOCKER == 0

    asyncio.run(_run_mcp_checks())


# ---------------------------------------------------------------------------
# 4. Milestone 4: End-to-End Automated Self-Healing DFM Loop
# ---------------------------------------------------------------------------


def _extract_target_mm(instruction: str, fallback: float) -> float:
    """Parse target `>= X.XXXmm` threshold directly from a violation's fix_instruction."""
    m = re.search(r">=\s*([0-9]+(?:\.[0-9]+)?)\s*mm", instruction)
    return float(m.group(1)) if m else fallback


def test_self_healing_dfm_loop_repairs_broken_pcb_to_pass(tmp_path: Path) -> None:
    """Broken PCB -> validate_pcb_dfm -> parse fix_instructions -> patch S-expr -> PASS."""
    working_pcb = tmp_path / "self_healing_demo.kicad_pcb"
    shutil.copy2(BROKEN_4L_PCB, working_pcb)

    # Step 1: Initial validation MUST fail with concrete blockers
    initial_report = validate_pcb_dfm(str(working_pcb), factory_profile="jlcpcb_4layer")
    assert initial_report.status == "FAILED"
    assert initial_report.summary.BLOCKER > 0

    # Step 2: Derive repair parameters purely from structured DFM violations + fix_instructions
    min_track_width: float | None = None
    min_via_drill: float | None = None
    min_via_size: float | None = None
    min_edge_clearance: float | None = None
    min_track_clearance: float | None = None

    for v in initial_report.violations:
        if v.severity != "BLOCKER":
            continue
        if v.category == "track_width":
            target = _extract_target_mm(v.fix_instruction, v.required_mm or 0.10)
            min_track_width = max(min_track_width or 0.0, target)
        elif v.category == "via_drill":
            target = _extract_target_mm(v.fix_instruction, v.required_mm or 0.30)
            min_via_drill = max(min_via_drill or 0.0, target)
        elif v.category in {"via_diameter", "via_annular_ring"}:
            target = _extract_target_mm(v.fix_instruction, v.required_mm or 0.50)
            # Ensure pad diameter satisfies annular ring once drill is widened
            min_via_size = max(min_via_size or 0.0, target, 0.55)
        elif v.category == "edge_clearance":
            target = v.required_mm or _extract_target_mm(v.fix_instruction, 0.30)
            min_edge_clearance = max(min_edge_clearance or 0.0, target)
        elif v.category == "clearance":
            target = v.required_mm or _extract_target_mm(v.fix_instruction, 0.09)
            min_track_clearance = max(min_track_clearance or 0.0, target)

    # Ensure annular ring stays valid if both drill and diameter were adjusted
    if min_via_drill is not None:
        min_via_size = max(min_via_size or 0.0, round(min_via_drill + 0.25, 3))

    # Step 3: Patch the .kicad_pcb S-expression automatically
    patches = patch_pcb_geometry(
        working_pcb,
        min_track_width_mm=min_track_width,
        min_via_drill_mm=min_via_drill,
        min_via_size_mm=min_via_size,
        min_edge_clearance_mm=min_edge_clearance,
        min_track_clearance_mm=min_track_clearance,
    )
    assert len(patches) >= 4

    # Step 4: Re-run real kicad-cli validation via validate_pcb_dfm -> MUST PASS with 0 blockers
    repaired_report = validate_pcb_dfm(str(working_pcb), factory_profile="jlcpcb_4layer")
    assert repaired_report.status == "PASSED", (
        f"Expected PASSED after auto-repair, got remaining violations:\n"
        f"{repaired_report.model_dump_json(indent=2)}"
    )
    assert repaired_report.summary.BLOCKER == 0
    assert repaired_report.summary.WARNING == 0
    assert repaired_report.summary.COST_SURCHARGE == 0
    assert repaired_report.violations == []


def test_streamable_http_asgi_app_builds() -> None:
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
    )
    assert callable(app)


def test_live_stdio_mcp_subprocess_self_healing_loop(tmp_path: Path) -> None:
    """Spawn the real stdio MCP server subprocess and run the full validate -> patch -> pass loop."""
    working_pcb = tmp_path / "stdio_self_healing.kicad_pcb"
    shutil.copy2(BROKEN_4L_PCB, working_pcb)

    async def _run_stdio_loop() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "hw_dfm_mcp.server", "--transport", "stdio"],
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_result = await session.initialize()
                server_info = getattr(init_result, "server_info", None) or getattr(
                    init_result, "serverInfo", None
                )
                assert server_info is not None
                assert server_info.name == "hw-dfm-mcp"

                tools_resp = await session.list_tools()
                assert {t.name for t in tools_resp.tools} == EXPECTED_MCP_TOOLS

                # 1. Validate broken board over live stdio JSON-RPC
                first_res = await session.call_tool(
                    "validate_pcb_dfm",
                    {"pcb_path": str(working_pcb), "factory_profile": "jlcpcb_4layer"},
                )
                first_structured = getattr(first_res, "structured_content", None) or getattr(
                    first_res, "structuredContent", None
                )
                first_payload = first_structured or json.loads(first_res.content[0].text)
                first_report = DFMReport.model_validate(first_payload)
                assert first_report.status == "FAILED"
                assert first_report.summary.BLOCKER >= 6

                # 2. Apply fixes driven strictly by the MCP JSON report
                min_track = max(
                    (
                        _extract_target_mm(v.fix_instruction, v.required_mm or 0.10)
                        for v in first_report.violations
                        if v.category == "track_width"
                    ),
                    default=None,
                )
                min_drill = max(
                    (
                        _extract_target_mm(v.fix_instruction, v.required_mm or 0.30)
                        for v in first_report.violations
                        if v.category == "via_drill"
                    ),
                    default=None,
                )
                min_size = (
                    round(min_drill + 0.25, 3)
                    if min_drill is not None
                    else 0.55
                )
                min_edge = max(
                    (
                        v.required_mm or 0.30
                        for v in first_report.violations
                        if v.category == "edge_clearance"
                    ),
                    default=None,
                )
                min_clr = max(
                    (
                        v.required_mm or 0.09
                        for v in first_report.violations
                        if v.category == "clearance"
                    ),
                    default=None,
                )

                patch_pcb_geometry(
                    working_pcb,
                    min_track_width_mm=min_track,
                    min_via_drill_mm=min_drill,
                    min_via_size_mm=min_size,
                    min_edge_clearance_mm=min_edge,
                    min_track_clearance_mm=min_clr,
                )

                # 3. Re-validate over the SAME live stdio MCP session -> PASSED
                second_res = await session.call_tool(
                    "validate_pcb_dfm",
                    {"pcb_path": str(working_pcb), "factory_profile": "jlcpcb_4layer"},
                )
                second_structured = getattr(second_res, "structured_content", None) or getattr(
                    second_res, "structuredContent", None
                )
                second_payload = second_structured or json.loads(second_res.content[0].text)
                second_report = DFMReport.model_validate(second_payload)
                assert second_report.status == "PASSED"
                assert second_report.summary.BLOCKER == 0
                assert second_report.violations == []

    asyncio.run(_run_stdio_loop())


def test_all_factory_dru_files_load_without_fallback() -> None:
    """Regression guard: every factory .kicad_dru MUST parse cleanly in KiCad (no silent fallback)."""
    for profile, expected_prefix in (
        ("jlcpcb_2layer", "jlcpcb_2l_"),
        ("jlcpcb_4layer", "jlcpcb_4l_"),
        ("jlcpcb_6layer", "jlcpcb_6l_"),
        ("pcbway_2layer", "pcbway_2l_"),
        ("pcbway_4layer", "pcbway_4l_"),
        ("oshpark_2layer", "oshpark_2l_"),
        ("oshpark_4layer", "oshpark_4l_"),
    ):
        report = validate_pcb_dfm(str(BROKEN_4L_PCB), factory_profile=profile)
        assert report.status == "FAILED"
        custom_rules = [v.rule_code for v in report.violations if v.rule_code.startswith(expected_prefix)]
        assert len(custom_rules) >= 3, (
            f"DRU rules for '{profile}' did not load cleanly; observed rule codes: "
            f"{[v.rule_code for v in report.violations]}"
        )


def test_realistic_4layer_zone_pcb_rules_and_cost_risk() -> None:
    """Verify internal copper zone refill, curved arc trace, THT pad drill, hole-to-hole, silkscreen, and thickness."""
    report = validate_pcb_dfm(str(REALISTIC_4L_PCB), factory_profile="jlcpcb_4layer")
    assert report.status == "FAILED"
    assert report.summary.BLOCKER >= 4
    assert report.summary.WARNING >= 1
    assert report.summary.COST_SURCHARGE >= 1

    # Internal In1.Cu GND zone is auto-refilled when kicad-cli supports --refill-zones (KiCad 10+)
    cats = {v.category for v in report.violations}
    if supports_cli_flag(find_kicad_cli(), ("pcb", "drc"), "--refill-zones"):
        assert "unconnected_net" not in cats
    assert {
        "hole_clearance",
        "hole_to_hole",
        "pad_drill",
        "track_width",
        "silkscreen",
        "board_thickness_surcharge",
    }.issubset(cats)

    h2h = next(v for v in report.violations if v.category == "hole_to_hole")
    assert h2h.rule_code == "jlcpcb_4l_hole_to_hole_diff_net"
    assert h2h.required_mm == pytest.approx(0.5, abs=0.002)
    assert h2h.measured_mm == pytest.approx(0.35, abs=0.002)

    cost = estimate_dfm_cost_risk(str(REALISTIC_4L_PCB), layers=4)
    assert cost.design_metrics.zone_count == 1
    assert cost.design_metrics.arc_track_count == 1
    assert cost.design_metrics.tht_pad_count == 3
    assert cost.design_metrics.board_thickness_mm == pytest.approx(2.0)
    assert "NON_STANDARD_THICKNESS" in {t.code for t in cost.surcharge_triggers}


def test_live_streamable_http_mcp_and_health_endpoint() -> None:
    """Start the real Streamable HTTP MCP server on localhost and exercise /health + MCP tool calls."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    async def _run_http_e2e() -> None:
        serve_task = asyncio.create_task(server.serve())
        try:
            # Wait for uvicorn to bind the loopback socket
            for _ in range(50):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started, "Streamable HTTP uvicorn server failed to start"

            # trust_env=False prevents host OS HTTP_PROXY/WinINET settings from hijacking localhost
            async with httpx2.AsyncClient(trust_env=False, timeout=30.0) as http_client:
                # 1. Verify /health endpoint and interactive Web DFM Studio UI + REST API
                health_resp = await http_client.get(f"http://127.0.0.1:{port}/health")
                assert health_resp.status_code == 200
                health_data = health_resp.json()
                assert health_data["status"] == "ok"
                assert health_data["service"] == "hw-dfm-mcp"
                assert "jlcpcb_4layer" in health_data["available_profiles"]
                assert "kicad_version" in health_data

                studio_resp = await http_client.get(f"http://127.0.0.1:{port}/")
                assert studio_resp.status_code == 200
                assert "Hardware DFM Studio" in studio_resp.text
                assert "/api/inspect" in studio_resp.text

                inspect_pcb_resp = await http_client.post(
                    f"http://127.0.0.1:{port}/api/inspect",
                    json={
                        "filename": "broken_4layer.kicad_pcb",
                        "content": BROKEN_4L_PCB.read_text(encoding="utf-8"),
                        "factory_profile": "jlcpcb_4layer",
                        "side": "top",
                        "include_pcba": True,
                        "include_si": True,
                    },
                )
                assert inspect_pcb_resp.status_code == 200
                web_pcb = inspect_pcb_resp.json()
                assert web_pcb["kind"] == "pcb"
                assert web_pcb["dfm"]["status"] == "FAILED"
                assert "DFM-001" in web_pcb["svg"]
                assert web_pcb["signal_integrity"]["differential_pairs_found"] == 1

                inspect_sch_resp = await http_client.post(
                    f"http://127.0.0.1:{port}/api/inspect",
                    json={
                        "filename": "valid_circuit.kicad_sch",
                        "content": VALID_SCH.read_text(encoding="utf-8"),
                    },
                )
                assert inspect_sch_resp.status_code == 200
                assert inspect_sch_resp.json()["erc"]["status"] == "PASSED"

                autofix_resp = await http_client.post(
                    f"http://127.0.0.1:{port}/api/autofix",
                    json={
                        "filename": "broken_4layer.kicad_pcb",
                        "content": BROKEN_4L_PCB.read_text(encoding="utf-8"),
                        "factory_profile": "jlcpcb_4layer",
                    },
                )
                assert autofix_resp.status_code == 200
                web_fix = autofix_resp.json()
                assert web_fix["autofix"]["status"] == "FIXED_AND_PASSED"
                assert web_fix["autofix"]["after_blockers"] == 0
                assert "PASSED" in web_fix["svg"]
                assert "(kicad_pcb" in web_fix["fixed_content"]

                # 2. Exercise real MCP Streamable HTTP session over /mcp
                mcp_url = f"http://127.0.0.1:{port}/mcp"
                async with streamable_http_client(
                    mcp_url, http_client=http_client
                ) as streams:
                    read_stream, write_stream = streams[0], streams[1]
                    async with ClientSession(read_stream, write_stream) as session:
                        init_res = await session.initialize()
                        info = getattr(init_res, "server_info", None) or getattr(
                            init_res, "serverInfo", None
                        )
                        assert info is not None and info.name == "hw-dfm-mcp"

                        tools_resp = await session.list_tools()
                        assert {t.name for t in tools_resp.tools} == EXPECTED_MCP_TOOLS

                        val_res = await session.call_tool(
                            "validate_pcb_dfm",
                            {"pcb_path": str(VALID_4L_PCB), "factory_profile": "jlcpcb_4layer"},
                        )
                        structured = getattr(val_res, "structured_content", None) or getattr(
                            val_res, "structuredContent", None
                        )
                        payload = structured or json.loads(val_res.content[0].text)
                        report = DFMReport.model_validate(payload)
                        assert report.status == "PASSED"
                        assert report.summary.BLOCKER == 0

                        cost_res = await session.call_tool(
                            "estimate_dfm_cost_risk",
                            {"pcb_path": str(SURCHARGE_PCB), "layers": 4},
                        )
                        cost_structured = getattr(
                            cost_res, "structured_content", None
                        ) or getattr(cost_res, "structuredContent", None)
                        cost_payload = cost_structured or json.loads(cost_res.content[0].text)
                        estimate = CostRiskEstimate.model_validate(cost_payload)
                        assert estimate.risk_level == "MEDIUM"
        finally:
            server.should_exit = True
            await serve_task

    asyncio.run(_run_http_e2e())


def test_parser_scientific_notation_truncation_and_warning_filter() -> None:
    """Verify scientific-notation measurement parsing, max_violations cap, and include_warnings filter."""
    sample_raw = {
        "kicad_version": "10.0.9",
        "unconnected_items": [],
        "violations": [
            {
                "type": "text_thickness",
                "severity": "warning",
                "description": (
                    "Text thickness out of range (board setup constraints silk text "
                    "thickness min thickness 0.0800 mm; actual 3.000e-06 mm)"
                ),
                "items": [{"description": "Text on F.SilkS", "pos": {"x": 1.0, "y": 2.0}}],
            },
            {
                "type": "zones_intersect",
                "severity": "error",
                "description": "Copper zones intersect (intersecting zones must have distinct priorities)",
                "items": [{"description": "Zone [GND] on F.Cu", "pos": {"x": 5.0, "y": 5.0}}],
            },
            {
                "type": "holes_co_located",
                "severity": "error",
                "description": "Drilled holes co-located",
                "items": [{"description": "Via [GND] on F.Cu - B.Cu", "pos": {"x": 8.0, "y": 9.0}}],
            },
        ],
    }

    full = parse_drc_report(
        sample_raw,
        pcb_path=Path("unit_only.kicad_pcb"),
        factory_profile="jlcpcb_4layer",
        geometry=None,
        max_violations=2,
        include_warnings=True,
    )
    assert full.status == "FAILED"
    assert full.summary.BLOCKER == 2
    assert full.summary.WARNING == 1
    assert full.summary.total == 3
    assert full.truncated_count == 1
    assert len(full.violations) == 2
    assert all(v.severity == "BLOCKER" for v in full.violations)
    assert full.category_breakdown == {
        "holes_co_located": 1,
        "silkscreen_text_thickness": 1,
        "zones_intersect": 1,
    }

    no_warn = parse_drc_report(
        sample_raw,
        pcb_path=Path("unit_only.kicad_pcb"),
        factory_profile="jlcpcb_4layer",
        geometry=None,
        include_warnings=False,
    )
    assert no_warn.summary.WARNING == 1
    assert len(no_warn.violations) == 2

    unlimited = parse_drc_report(
        sample_raw,
        pcb_path=Path("unit_only.kicad_pcb"),
        factory_profile="jlcpcb_4layer",
        geometry=None,
        max_violations=0,
    )
    txt = next(v for v in unlimited.violations if v.category == "silkscreen_text_thickness")
    assert txt.required_mm == pytest.approx(0.08)
    assert txt.measured_mm == pytest.approx(3.0e-6)
    assert not txt.fix_instruction.startswith("Inspect and adjust ")


@pytest.mark.skipif(
    not (CORPUS_DIR / "MANIFEST.json").is_file(),
    reason="Real-world open-source KiCad corpus not downloaded",
)
def test_real_world_opensource_pcb_regressions() -> None:
    """Validate diverse real GitHub KiCad 5/6/7/8 2-layer and 4-layer production PCBs."""
    # 1. Phil's Lab STM32F4 Reference (KiCad 5 legacy `module` syntax, 4-layer JLCPCB board -> PASSED)
    stm32_ref = CORPUS_DIR / "stm32f4_reference" / "STM32F4_REV2.kicad_pcb"
    geo_ref = inspect_pcb(stm32_ref)
    assert len(geo_ref.copper_layers) == 4
    assert geo_ref.footprint_count == 54
    assert geo_ref.pad_count == 232
    report_ref = validate_pcb_dfm(
        str(stm32_ref),
        factory_profile="jlcpcb_4layer",
        include_warnings=False,
    )
    assert report_ref.status == "PASSED"
    assert report_ref.summary.BLOCKER == 0
    assert report_ref.violations == []
    assert report_ref.summary.WARNING > 0  # Silkscreen warnings still counted in summary

    # 2. USB-C Electronic Load (2-layer board: calibrated 2L rules yield LOW cost risk & 0 false via blockers)
    usbc_eload = CORPUS_DIR / "usbc_eload" / "USB-C-Eload-V1.kicad_pcb"
    cost_eload = estimate_dfm_cost_risk(str(usbc_eload), layers=2)
    assert cost_eload.risk_level == "LOW"
    report_eload = validate_pcb_dfm(
        str(usbc_eload),
        factory_profile="jlcpcb_2layer",
        include_warnings=False,
    )
    assert report_eload.status == "FAILED"
    assert report_eload.summary.BLOCKER == 2
    assert all(v.category == "hole_to_hole" for v in report_eload.violations)

    # 3. ESP32 Devkit Type-C (KiCad 5 2-layer: grouped fine-line surcharges + 0 generic fallbacks)
    esp32_tc = CORPUS_DIR / "esp32_devkit_typec" / "ESP32_Devkit_TypeC.kicad_pcb"
    geo_esp = inspect_pcb(esp32_tc)
    assert geo_esp.footprint_count == 57
    report_esp = validate_pcb_dfm(
        str(esp32_tc),
        factory_profile="jlcpcb_2layer",
        max_violations=100,
    )
    assert len(report_esp.violations) <= 100
    assert report_esp.summary.COST_SURCHARGE < 100  # Grouped by net/layer instead of 492 raw segments
    assert not any(v.fix_instruction.startswith("Inspect and adjust ") for v in report_esp.violations)

    # 4. STM32 USB Buck Converter (real broken 4-layer board: malformed outline + clearance + unconnected)
    stm32_buck = CORPUS_DIR / "stm32_usb_buck" / "KiCAD STM32 + USB + Buck Converter.kicad_pcb"
    report_buck = validate_pcb_dfm(
        str(stm32_buck),
        factory_profile="jlcpcb_4layer",
        include_warnings=False,
    )
    assert report_buck.status == "FAILED"
    cats = {v.category for v in report_buck.violations}
    assert {"invalid_outline", "clearance", "unconnected_net", "courtyard_overlap"}.issubset(cats)
    assert not any(v.fix_instruction.startswith("Inspect and adjust ") for v in report_buck.violations)


def test_export_fab_package_dfm_gate_blocks_broken_and_exports_valid(tmp_path: Path) -> None:
    """Verify DFM gate blocks failing PCBs and exports complete Gerbers + Drills + ZIP on passing PCBs."""
    # 1. Broken PCB MUST be blocked when require_dfm_pass=True
    blocked = export_fab_package(
        str(BROKEN_4L_PCB),
        output_dir=str(tmp_path / "blocked_out"),
        factory_profile="jlcpcb_4layer",
        require_dfm_pass=True,
    )
    assert isinstance(blocked, FabPackageResult)
    assert blocked.status == "BLOCKED_BY_DFM"
    assert blocked.dfm_status == "FAILED"
    assert blocked.dfm_blockers > 0
    assert blocked.zip_path is None

    # 2. Valid 4-layer PCB MUST export all copper/mask/silk/Edge.Cuts Gerbers + Excellon drills + ZIP
    exported = export_fab_package(
        str(VALID_4L_PCB),
        output_dir=str(tmp_path / "valid_out"),
        factory_profile="jlcpcb_4layer",
        require_dfm_pass=True,
    )
    assert exported.status == "EXPORTED"
    assert exported.dfm_status == "PASSED"
    assert exported.dfm_blockers == 0
    assert exported.missing_expected_layers == []
    assert exported.copper_layers_exported == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert len(exported.gerber_files) >= 7
    assert len(exported.drill_files) >= 1
    assert exported.zip_path is not None
    zip_file = Path(exported.zip_path)
    assert zip_file.is_file() and zip_file.stat().st_size > 0
    with zipfile.ZipFile(zip_file) as zf:
        names = set(zf.namelist())
        assert set(exported.gerber_files).issubset(names)
        assert set(exported.drill_files).issubset(names)


@pytest.mark.skipif(
    not (CORPUS_DIR / "usbc_eload" / "USB-C-Eload-V1.kicad_pcb").is_file(),
    reason="Real-world usbc_eload board not downloaded",
)
def test_real_world_github_pcb_self_healing_and_fab_export(tmp_path: Path) -> None:
    """End-to-end real 907 KB GitHub PCB (usbc_eload): FAILED -> via separation -> PASSED -> Gerber ZIP."""
    src = CORPUS_DIR / "usbc_eload" / "USB-C-Eload-V1.kicad_pcb"
    working = tmp_path / src.name
    shutil.copy2(src, working)

    # 1. Initial validation fails with 2 real hole_to_hole blockers
    before = validate_pcb_dfm(str(working), factory_profile="jlcpcb_2layer", include_warnings=False)
    assert before.status == "FAILED"
    assert before.summary.BLOCKER == 2
    assert all(v.category == "hole_to_hole" and len(v.item_uuids) == 2 for v in before.violations)

    # 2. Fab export gate rejects the board before repair
    blocked = export_fab_package(
        str(working),
        output_dir=str(tmp_path / "fab_blocked"),
        factory_profile="jlcpcb_2layer",
        require_dfm_pass=True,
    )
    assert blocked.status == "BLOCKED_BY_DFM"

    # 3. Apply surgical UUID-based via separation driven purely by MCP violation report
    pairs = [
        (v.item_uuids[0], v.item_uuids[1], v.required_mm or 0.50)
        for v in before.violations
        if v.category == "hole_to_hole" and len(v.item_uuids) >= 2
    ]
    patches = separate_vias_in_pcb(working, pairs)
    assert len(patches) == 2

    # 4. Re-validate -> real 907 KB open-source PCB now PASSES with 0 blockers & 0 broken nets
    after = validate_pcb_dfm(str(working), factory_profile="jlcpcb_2layer", include_warnings=False)
    assert after.status == "PASSED", f"Unexpected remaining blockers:\n{after.model_dump_json(indent=2)}"
    assert after.summary.BLOCKER == 0
    assert "unconnected_net" not in after.category_breakdown

    # 5. Export factory-ready Gerber + Excellon Drill ZIP -> succeeds with 0 missing layers
    fab = export_fab_package(
        str(working),
        output_dir=str(tmp_path / "fab_passed"),
        factory_profile="jlcpcb_2layer",
        require_dfm_pass=True,
    )
    assert fab.status == "EXPORTED"
    assert fab.missing_expected_layers == []
    assert len(fab.gerber_files) >= 5
    assert len(fab.drill_files) >= 1
    assert fab.zip_path is not None and Path(fab.zip_path).is_file()


def test_multifab_profiles_pcbway_and_oshpark() -> None:
    """Verify PCBWay and OSH Park capability specs and OSH Park area-based ENIG pricing."""
    osh4 = get_factory_capabilities("oshpark_4layer")
    assert osh4.manufacturer == "OSH Park"
    assert osh4.standard_limits.min_track_width_mm == pytest.approx(0.127)
    assert osh4.standard_limits.min_copper_to_edge_mm == pytest.approx(0.381)

    pw2 = get_factory_capabilities("pcbway_2layer")
    assert pw2.manufacturer == "PCBWay"
    assert pw2.standard_limits.min_via_diameter_mm == pytest.approx(0.55)

    # 50mm x 40mm = 20 cm^2 = 3.10 sq.in -> OSH Park 4L @ $10/sq.in ~= $31.00
    osh_cost = estimate_dfm_cost_risk(
        str(VALID_4L_PCB), layers=4, factory_profile="oshpark_4layer"
    )
    assert osh_cost.factory_profile == "oshpark_4layer"
    assert osh_cost.risk_level == "LOW"
    assert 30.0 <= osh_cost.estimated_base_price_usd_5pcs <= 32.0


def test_analyze_pcba_assembly_and_bom_cpl_export(tmp_path: Path) -> None:
    """Verify PCBA DFM analysis and real kicad-cli BOM + CPL CSV generation."""
    report = analyze_pcba_assembly(str(VALID_4L_PCB), output_dir=str(tmp_path / "pcba"))
    assert isinstance(report, PCBAReport)
    assert report.status == "PASSED"
    assert report.total_components == 2
    assert report.top_side_smd_count == 1
    assert report.bottom_side_smd_count == 1
    assert report.assembly_sides == "DOUBLE_SIDED"
    assert any(f.code == "DOUBLE_SIDED_SMT" for f in report.findings)
    assert report.bom_csv_path is not None and Path(report.bom_csv_path).is_file()
    assert report.cpl_csv_path is not None and Path(report.cpl_csv_path).is_file()
    cpl_text = Path(report.cpl_csv_path).read_text(encoding="utf-8")
    assert "Designator,Mid X,Mid Y,Layer,Rotation" in cpl_text
    assert "J1" in cpl_text and "U1" in cpl_text


def test_validate_mechanical_dfm_stl_cnc_and_pcb_interference() -> None:
    """Verify watertightness, wall thickness, CNC internal corners, and PCB-enclosure fit."""
    # 1. Valid CNC aluminum enclosure fitting valid_4layer.kicad_pcb (50x40mm)
    ok = validate_mechanical_dfm(
        str(VALID_ENCLOSURE_STL),
        process_profile="cnc_aluminum_6061",
        pcb_path=str(VALID_4L_PCB),
    )
    assert isinstance(ok, MechanicalDFMReport)
    assert ok.status == "PASSED"
    assert ok.summary.BLOCKER == 0
    assert ok.metrics.is_watertight is True
    assert ok.metrics.min_wall_thickness_mm == pytest.approx(2.5, abs=0.05)
    assert ok.metrics.sharp_internal_vertical_edges == 0
    assert ok.pcb_fit_check is not None
    assert ok.pcb_fit_check.fits is True
    assert ok.pcb_fit_check.min_side_clearance_mm == pytest.approx(2.5, abs=0.1)

    # 2. Broken CNC enclosure: 0.4mm thin walls + sharp 90-deg internal corners + collides with 50x40mm PCB
    bad = validate_mechanical_dfm(
        str(BROKEN_ENCLOSURE_STL),
        process_profile="cnc_aluminum_6061",
        pcb_path=str(VALID_4L_PCB),
    )
    assert bad.status == "FAILED"
    assert bad.metrics.is_watertight is True
    assert bad.metrics.min_wall_thickness_mm == pytest.approx(0.4, abs=0.05)
    assert bad.metrics.sharp_internal_vertical_edges == 4
    assert bad.pcb_fit_check is not None and bad.pcb_fit_check.fits is False
    cats = {v.category for v in bad.violations if v.severity == "BLOCKER"}
    assert {"thin_wall", "sharp_internal_corner", "pcb_enclosure_interference"}.issubset(cats)


def test_validate_mechanical_dfm_step_brep_fillet_radius() -> None:
    """Verify pure-Python ISO-10303-21 STEP B-Rep radius & bounding box DFM validation."""
    cnc = validate_mechanical_dfm(str(SMALL_FILLET_STEP), process_profile="cnc_aluminum_6061")
    assert cnc.status == "FAILED"
    assert cnc.dimensions_mm.width_mm == pytest.approx(60.0)
    assert cnc.dimensions_mm.depth_mm == pytest.approx(40.0)
    assert cnc.dimensions_mm.height_mm == pytest.approx(12.0)
    assert cnc.metrics.min_cylinder_radius_mm == pytest.approx(0.45)
    assert any(v.category == "small_internal_radius" and v.severity == "BLOCKER" for v in cnc.violations)

    # Same STEP part passes FDM 3D printing (0.45mm >= 0.40mm min radius)
    fdm = validate_mechanical_dfm(str(SMALL_FILLET_STEP), process_profile="fdm_3dprint")
    assert fdm.status == "PASSED"


def test_compare_fab_options_ranks_board_houses() -> None:
    """Verify parallel multi-fab comparison ranks passing fabs by cost and flags stricter fabs."""
    cmp_valid = compare_fab_options(str(VALID_4L_PCB))
    assert isinstance(cmp_valid, FabComparisonReport)
    assert cmp_valid.detected_copper_layers == 4
    assert {o.factory_profile for o in cmp_valid.options} == {
        "jlcpcb_4layer",
        "pcbway_4layer",
        "oshpark_4layer",
    }
    assert all(o.dfm_status == "PASSED" for o in cmp_valid.options)
    assert cmp_valid.recommended_profile == "jlcpcb_4layer"

    # surcharge_board has 0.095mm trace: passes JLCPCB 4L (0.09mm) but fails PCBWay (0.10mm) & OSH Park (0.127mm)
    cmp_tight = compare_fab_options(str(SURCHARGE_PCB))
    by_profile = {o.factory_profile: o for o in cmp_tight.options}
    assert by_profile["jlcpcb_4layer"].dfm_status == "PASSED"
    assert by_profile["pcbway_4layer"].dfm_status == "FAILED"
    assert by_profile["oshpark_4layer"].dfm_status == "FAILED"
    assert cmp_tight.recommended_profile == "jlcpcb_4layer"


def test_auto_fix_pcb_dfm_dry_run_and_full_pass(tmp_path: Path) -> None:
    """Verify non-destructive dry_run, full repair to PASSED, and PTH pad + thickness repair."""
    working_bad = tmp_path / "broken_copy.kicad_pcb"
    shutil.copy2(BROKEN_4L_PCB, working_bad)
    orig_bytes = working_bad.read_bytes()

    # 1. Dry run simulates repair without modifying disk
    dry = auto_fix_pcb_dfm(str(working_bad), factory_profile="jlcpcb_4layer", dry_run=True)
    assert isinstance(dry, AutoFixResult)
    assert dry.status == "DRY_RUN_PLAN"
    assert dry.output_pcb is None
    assert dry.before_blockers >= 6
    assert dry.after_blockers == 0
    assert working_bad.read_bytes() == orig_bytes
    assert not (tmp_path / "broken_copy_fixed.kicad_pcb").exists()

    # 2. Real non-destructive repair writes `<stem>_fixed.kicad_pcb` and passes real DRC
    fixed = auto_fix_pcb_dfm(str(working_bad), factory_profile="jlcpcb_4layer")
    assert fixed.status == "FIXED_AND_PASSED"
    assert fixed.after_status == "PASSED"
    assert fixed.after_blockers == 0
    assert fixed.output_pcb is not None
    out_path = Path(fixed.output_pcb)
    assert out_path.is_file() and out_path != working_bad
    assert working_bad.read_bytes() == orig_bytes

    # 3. Verify pad_drill + arc track + board thickness repair on realistic_mcu_4layer
    working_real = tmp_path / "real_mcu.kicad_pcb"
    shutil.copy2(REALISTIC_4L_PCB, working_real)
    real_fix = auto_fix_pcb_dfm(
        str(working_real),
        factory_profile="jlcpcb_4layer",
        fix_surcharges=True,
    )
    assert real_fix.after_blockers < real_fix.before_blockers
    assert real_fix.after_surcharges == 0
    assert any("PTH pad drill" in p for p in real_fix.patches_applied)
    assert any("board thickness" in p for p in real_fix.patches_applied)


def test_hw_dfm_ci_cli_markdown_and_json_gate(tmp_path: Path) -> None:
    """Verify hw-dfm-ci scans PCB + Schematic + STL enclosure, writes Markdown/JSON, and enforces PR gate."""
    pass_dir = tmp_path / "passing_hw_repo"
    pass_dir.mkdir()
    shutil.copy2(VALID_4L_PCB, pass_dir / "board.kicad_pcb")
    shutil.copy2(VALID_SCH, pass_dir / "circuit.kicad_sch")
    shutil.copy2(VALID_ENCLOSURE_STL, pass_dir / "enclosure.stl")

    md_out = tmp_path / "pr_report.md"
    json_out = tmp_path / "pr_report.json"

    ci_main(
        [
            str(pass_dir),
            "--pcba",
            "--compare-fabs",
            "--si",
            "--markdown-out",
            str(md_out),
            "--json-out",
            str(json_out),
            "--fail-on-blocker",
        ]
    )
    assert md_out.is_file() and json_out.is_file()
    md_text = md_out.read_text(encoding="utf-8")
    assert "PASSED" in md_text
    assert "board.kicad_pcb" in md_text
    assert "Signal Integrity" in md_text
    assert "circuit.kicad_sch" in md_text
    assert "Schematic ERC Summary" in md_text
    assert "enclosure.stl" in md_text
    report_data = json.loads(json_out.read_text(encoding="utf-8"))
    assert report_data["overall_status"] == "PASSED"
    assert report_data["total_blockers"] == 0
    assert report_data["pcb_results"][0]["signal_integrity"]["status"] == "PASSED"
    assert len(report_data["schematic_results"]) == 1
    assert report_data["schematic_results"][0]["erc"]["status"] == "PASSED"
    assert report_data["mechanical_results"][0]["mechanical"]["pcb_fit_check"]["fits"] is True

    # Failing PCB and failing schematic MUST exit with status 1 when --fail-on-blocker is set
    with pytest.raises(SystemExit) as exc_info:
        ci_main([str(BROKEN_4L_PCB), "--fail-on-blocker"])
    assert exc_info.value.code == 1

    with pytest.raises(SystemExit) as exc_sch:
        ci_main([str(BROKEN_SCH), "--fail-on-blocker"])
    assert exc_sch.value.code == 1


def test_render_pcb_violations_top_and_bottom_svg(tmp_path: Path) -> None:
    """Verify headless KiCad SVG plotting + violation callout overlay on top, mirrored bottom, and passing boards."""
    top_out = tmp_path / "broken_top.svg"
    bot_out = tmp_path / "broken_bottom.svg"
    ok_out = tmp_path / "valid_top.svg"

    top_res = render_pcb_violations(
        str(BROKEN_4L_PCB),
        output_path=str(top_out),
        factory_profile="jlcpcb_4layer",
        side="top",
    )
    assert isinstance(top_res, VisualRenderResult)
    assert top_res.status == "FAILED"
    assert top_res.side == "top"
    assert top_res.annotated_count >= 6
    assert top_out.is_file()
    top_svg = top_out.read_text(encoding="utf-8")
    root = ET.fromstring(top_svg)
    assert root.tag.endswith("svg")
    assert 'id="hw-dfm-annotations"' in top_svg
    assert 'id="hw-dfm-hud"' in top_svg
    assert "DFM-001" in top_svg
    assert "FAILED" in top_svg

    bot_res = render_pcb_violations(
        str(BROKEN_4L_PCB),
        output_path=str(bot_out),
        factory_profile="jlcpcb_4layer",
        side="bottom",
    )
    assert bot_res.side == "bottom"
    assert bot_res.annotated_count == top_res.annotated_count
    ET.fromstring(bot_out.read_text(encoding="utf-8"))
    # Mirrored bottom view reflects svg_x across the board width
    m_top = top_res.markers[0]
    m_bot = bot_res.markers[0]
    assert m_top.svg_y_mm == pytest.approx(m_bot.svg_y_mm, abs=0.01)
    assert (m_top.svg_x_mm + m_bot.svg_x_mm) == pytest.approx(top_res.width_mm, abs=0.05)

    ok_res = render_pcb_violations(
        str(VALID_4L_PCB),
        output_path=str(ok_out),
        factory_profile="jlcpcb_4layer",
        side="top",
    )
    assert ok_res.status == "PASSED"
    assert ok_res.annotated_count == 0
    ok_svg = ok_out.read_text(encoding="utf-8")
    ET.fromstring(ok_svg)
    assert "PASSED" in ok_svg


def test_validate_schematic_erc_valid_and_broken() -> None:
    """Verify headless `kicad-cli sch erc` passes clean schematics and translates electrical errors."""
    valid = validate_schematic_erc(str(VALID_SCH))
    assert isinstance(valid, ERCReport)
    assert valid.status == "PASSED"
    assert valid.summary.BLOCKER == 0
    assert valid.summary.WARNING == 0
    assert valid.sheets_checked == 1
    assert valid.violations == []

    broken = validate_schematic_erc(str(BROKEN_SCH))
    assert broken.status == "FAILED"
    assert broken.summary.BLOCKER >= 6
    assert broken.summary.WARNING >= 1
    assert {
        "dangling_label",
        "pin_not_connected",
        "pin_not_driven",
        "power_pin_not_driven",
        "unconnected_wire",
    }.issubset(set(broken.category_breakdown))
    assert all(v.id.startswith("ERC-") for v in broken.violations)
    assert all(not v.fix_instruction.startswith("Resolve schematic ERC") for v in broken.violations)

    # include_warnings=False omits warnings from list while keeping summary count accurate
    no_warn = validate_schematic_erc(str(BROKEN_SCH), include_warnings=False)
    assert no_warn.summary.WARNING == broken.summary.WARNING
    assert all(v.severity != "WARNING" for v in no_warn.violations)


def test_jlcpcb_basic_vs_extended_parts_and_feeder_fees(tmp_path: Path) -> None:
    """Verify JLCPCB Basic ($0) vs Extended ($3) part classification, drop-in swaps, and PCBA reporting."""
    # 1. Explicit Basic LCSC part -> BASIC ($0)
    basic_exact = classify_jlcpcb_part(
        part_number="C25804",
        comment="10k",
        footprint="Resistor_SMD:R_0603_1608Metric",
        designators=["R1"],
        mount_type="smd",
    )
    assert basic_exact.tier == "BASIC"
    assert basic_exact.feeder_fee_usd == 0.0

    # 2. Explicit Extended LCSC part with standard 10k 0603 equivalent -> EXTENDED ($3) + swap suggestion
    ext_swappable = classify_jlcpcb_part(
        part_number="C999999",
        comment="10k",
        footprint="Resistor_SMD:R_0603_1608Metric",
        designators=["R2"],
        mount_type="smd",
    )
    assert ext_swappable.tier == "EXTENDED"
    assert ext_swappable.feeder_fee_usd == pytest.approx(3.0)
    assert ext_swappable.suggested_basic_part is not None
    assert "C25804" in ext_swappable.suggested_basic_part

    # 3. Unspecified standard 100nF 0603 MLCC -> BASIC eligible + C14663 recommendation
    inferred_basic = classify_jlcpcb_part(
        part_number=None,
        comment="100nF",
        footprint="Capacitor_SMD:C_0603_1608Metric",
        designators=["C1"],
        mount_type="smd",
    )
    assert inferred_basic.tier == "BASIC"
    assert inferred_basic.feeder_fee_usd == 0.0
    assert inferred_basic.suggested_basic_part is not None
    assert "C14663" in inferred_basic.suggested_basic_part

    # 4. Specialty SMD IC -> EXTENDED ($3)
    ext_ic = classify_jlcpcb_part(
        part_number=None,
        comment="STM32F405RGT6",
        footprint="Package_QFP:LQFP-64_10x10mm_P0.5mm",
        designators=["U1"],
        mount_type="smd",
    )
    assert ext_ic.tier == "EXTENDED"
    assert ext_ic.feeder_fee_usd == pytest.approx(3.0)

    # 5. End-to-end PCBA report integrates Basic/Extended counts, feeder fee & BOM CSV column
    pcba = analyze_pcba_assembly(str(VALID_4L_PCB), output_dir=str(tmp_path / "pcba_tiers"))
    assert pcba.extended_part_count >= 1
    assert pcba.estimated_extended_feeder_fee_usd == pytest.approx(pcba.extended_part_count * 3.0)
    assert any(f.code == "EXTENDED_PART_FEEDER_FEE" and f.severity == "COST_SURCHARGE" for f in pcba.findings)
    assert pcba.bom_csv_path is not None
    bom_csv = Path(pcba.bom_csv_path).read_text(encoding="utf-8")
    assert "JLCPCB Tier" in bom_csv
    assert "Suggested Basic Part" in bom_csv


def test_validate_signal_integrity_physics_and_diff_pairs() -> None:
    """Verify microstrip impedance formulas, inverse width solver, and differential pair skew/impedance detection."""
    s7628 = resolve_stackup("jlcpcb_4layer_7628", 4)
    s3313 = resolve_stackup("jlcpcb_4layer_3313", 4)
    z0_50, _, _ = calc_microstrip_impedance(0.18, None, s3313)
    assert 46.0 <= z0_50 <= 54.0

    _, zdiff_90, _ = calc_microstrip_impedance(0.25, 0.15, s7628)
    assert zdiff_90 is not None and 85.0 <= zdiff_90 <= 96.0

    solved_w = solve_target_width_mm(90.0, 0.15, s7628)
    _, verified_z, _ = calc_microstrip_impedance(solved_w, 0.15, s7628)
    assert verified_z == pytest.approx(90.0, abs=1.0)

    # Broken 4-layer PCB has USB_DP / USB_DM with 5.516mm skew -> BLOCKER
    bad_si = validate_signal_integrity(str(BROKEN_4L_PCB), stackup_profile="jlcpcb_4layer_7628")
    assert isinstance(bad_si, SignalIntegrityReport)
    assert bad_si.status == "FAILED"
    assert bad_si.differential_pairs_found == 1
    usb = bad_si.differential_pairs[0]
    assert usb.protocol == "USB_2_0"
    assert usb.skew_mm == pytest.approx(5.516, abs=0.05)
    assert any(v.category == "intra_pair_skew" and v.severity == "BLOCKER" for v in bad_si.violations)

    # Valid 4-layer PCB has 0.0mm matched USB_DP / USB_DM -> PASSED
    ok_si = validate_signal_integrity(str(VALID_4L_PCB))
    assert ok_si.status == "PASSED"
    assert ok_si.differential_pairs_found == 1
    assert ok_si.differential_pairs[0].skew_mm == pytest.approx(0.0, abs=0.01)


@pytest.mark.skipif(
    not (CORPUS_DIR / "esp32_custom_4l" / "ESP32_Custom_DevBoard.kicad_sch").is_file(),
    reason="Real-world open-source KiCad schematics not downloaded",
)
def test_real_world_opensource_schematics_and_si_regressions() -> None:
    """Verify 0 generic ERC fallbacks across real GitHub schematics & accurate SI on real production PCBs."""
    sch_paths = [
        CORPUS_DIR / "rp2040_minimal" / "RP2040_minimal.kicad_sch",
        CORPUS_DIR / "rp2040_dev_board" / "rp2040_dev_board.kicad_sch",
        CORPUS_DIR / "rp2040_breadstick" / "RP2040 Dev Board.kicad_sch",
        CORPUS_DIR / "esp32_custom_4l" / "ESP32_Custom_DevBoard.kicad_sch",
    ]
    for sch in sch_paths:
        rep = validate_schematic_erc(str(sch), max_violations=0)
        assert rep.sheets_checked >= 1
        assert not any(v.fix_instruction.startswith("Resolve schematic ERC") for v in rep.violations)

    # Hierarchical Breadstick RP2040 schematic has 2 sheets
    hier = validate_schematic_erc(str(CORPUS_DIR / "rp2040_breadstick" / "RP2040 Dev Board.kicad_sch"))
    assert hier.sheets_checked == 2

    # Real STM32F4 production PCB has matched USB_D pair -> SI PASSED
    stm32_pcb = CORPUS_DIR / "stm32f4_reference" / "STM32F4_REV2.kicad_pcb"
    if stm32_pcb.is_file():
        si_stm32 = validate_signal_integrity(str(stm32_pcb))
        assert si_stm32.status == "PASSED"
        assert si_stm32.differential_pairs_found == 2

    # Real ESP32-P4 PCB: power rail /PW must NOT be flagged; TD/RD classify as ETHERNET; CSI/DSI as HDMI_MIPI_LVDS
    p4_pcb = CORPUS_DIR / "olimex_esp32_p4" / "ESP32-P4-PC_Rev_D.kicad_pcb"
    if p4_pcb.is_file():
        si_p4 = validate_signal_integrity(str(p4_pcb), stackup_profile="jlcpcb_4layer_3313")
        names = {p.pair_name for p in si_p4.differential_pairs}
        assert "/PW" not in names
        by_name = {p.pair_name: p for p in si_p4.differential_pairs}
        assert by_name["/CSI_CLK"].protocol == "HDMI_MIPI_LVDS"
        assert by_name["/TD"].protocol == "ETHERNET"
        assert by_name["/RD"].protocol == "ETHERNET"

