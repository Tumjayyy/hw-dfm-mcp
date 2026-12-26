"""Interactive Web DFM Studio UI & JSON API for the Streamable HTTP Server.

Mounted directly alongside `/mcp` and `/health` on the existing Starlette ASGI app:
  - `GET  /`            : Single-page Hardware DFM Studio (drag-and-drop PCB/Schematic,
                          live annotated SVG violation viewer, multi-fab cost comparison,
                          PCBA Basic/Extended fee breakdown, Signal Integrity, and
                          1-click Auto-Fix + download of repaired `.kicad_pcb`).
  - `POST /api/inspect` : Non-destructive headless validation + inline SVG overlay JSON API.
  - `POST /api/autofix` : Copy-on-write iterative self-healing + repaired `.kicad_pcb` payload.

Zero extra Python dependencies (accepts UTF-8 JSON payloads for `.kicad_pcb`/`.kicad_sch`).
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any, Literal

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from hw_dfm_mcp import __version__
from hw_dfm_mcp.engine.auto_fixer import auto_fix_pcb_dfm, compare_fab_options
from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import run_kicad_drc
from hw_dfm_mcp.engine.pcba_analyzer import analyze_pcba_assembly
from hw_dfm_mcp.engine.sch_runner import validate_schematic_erc
from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.engine.signal_integrity import validate_signal_integrity
from hw_dfm_mcp.engine.visual_renderer import render_pcb_violations
from hw_dfm_mcp.pricing.rules_estimator import FACTORY_PROFILES, estimate_cost_risk


MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB text cap
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_filename(raw_name: str, default_name: str) -> str:
    base = Path(raw_name or default_name).name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    return cleaned or default_name


async def handle_inspect_api(request: Request) -> JSONResponse:
    """POST /api/inspect — validate uploaded `.kicad_pcb` or `.kicad_sch` content."""
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON request body."}, status_code=400)

    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return JSONResponse({"error": "Missing non-empty 'content' field."}, status_code=400)
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "File exceeds 15 MB limit."}, status_code=413)

    filename = _sanitize_filename(str(body.get("filename") or "board.kicad_pcb"), "board.kicad_pcb")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".kicad_pcb", ".kicad_sch"}:
        return JSONResponse(
            {"error": f"Unsupported file extension '{suffix}'. Upload a .kicad_pcb or .kicad_sch file."},
            status_code=400,
        )

    factory_profile = str(body.get("factory_profile") or "jlcpcb_4layer")
    if factory_profile not in FACTORY_PROFILES:
        return JSONResponse(
            {"error": f"Unknown factory_profile '{factory_profile}'.", "available_profiles": sorted(FACTORY_PROFILES)},
            status_code=400,
        )

    side_raw = str(body.get("side") or "top").lower()
    side: Literal["top", "bottom"] = "bottom" if side_raw == "bottom" else "top"
    include_pcba = bool(body.get("include_pcba", True))
    include_si = bool(body.get("include_si", True))
    include_compare = bool(body.get("include_compare_fabs", False))

    try:
        with tempfile.TemporaryDirectory(prefix="hw_dfm_web_") as tmp_str:
            tmp_dir = Path(tmp_str)
            work_file = tmp_dir / filename
            work_file.write_text(content, encoding="utf-8")

            if suffix == ".kicad_sch":
                erc = validate_schematic_erc(work_file)
                return JSONResponse(
                    {
                        "kind": "schematic",
                        "filename": filename,
                        "erc": erc.model_dump(),
                    }
                )

            geo = inspect_pcb(work_file)
            drc_run = run_kicad_drc(work_file, factory_profile=factory_profile, refill_zones=True)
            dfm = parse_drc_report(
                drc_run.raw_report,
                pcb_path=work_file,
                factory_profile=factory_profile,
                kicad_version=drc_run.kicad_version,
                geometry=geo,
            )
            layers = len(geo.copper_layers) or 4
            cost = estimate_cost_risk(work_file, layers=layers, factory_profile=factory_profile)

            svg_out = tmp_dir / "overlay.svg"
            visual = render_pcb_violations(
                work_file,
                output_path=svg_out,
                factory_profile=factory_profile,
                side=side,
                refill_zones=True,
            )
            svg_markup = svg_out.read_text(encoding="utf-8")

            payload: dict[str, Any] = {
                "kind": "pcb",
                "filename": filename,
                "dfm": dfm.model_dump(),
                "cost": cost.model_dump(),
                "visual": visual.model_dump(),
                "svg": svg_markup,
            }
            if include_pcba:
                payload["pcba"] = analyze_pcba_assembly(work_file).model_dump()
            if include_si:
                payload["signal_integrity"] = validate_signal_integrity(
                    work_file, stackup_profile="auto", geometry=geo
                ).model_dump()
            if include_compare:
                payload["fab_comparison"] = compare_fab_options(work_file).model_dump()

            return JSONResponse(payload)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)


async def handle_autofix_api(request: Request) -> JSONResponse:
    """POST /api/autofix — iteratively repair a `.kicad_pcb` and return repaired file + SVG."""
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON request body."}, status_code=400)

    content = body.get("content")
    if not isinstance(content, str) or not content.strip():
        return JSONResponse({"error": "Missing non-empty 'content' field."}, status_code=400)
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        return JSONResponse({"error": "File exceeds 15 MB limit."}, status_code=413)

    filename = _sanitize_filename(str(body.get("filename") or "board.kicad_pcb"), "board.kicad_pcb")
    if Path(filename).suffix.lower() != ".kicad_pcb":
        return JSONResponse({"error": "Auto-fix currently supports .kicad_pcb files only."}, status_code=400)

    factory_profile = str(body.get("factory_profile") or "jlcpcb_4layer")
    if factory_profile not in FACTORY_PROFILES:
        return JSONResponse({"error": f"Unknown factory_profile '{factory_profile}'."}, status_code=400)

    fix_surcharges = bool(body.get("fix_surcharges", False))
    side_raw = str(body.get("side") or "top").lower()
    side: Literal["top", "bottom"] = "bottom" if side_raw == "bottom" else "top"

    try:
        with tempfile.TemporaryDirectory(prefix="hw_dfm_fixweb_") as tmp_str:
            tmp_dir = Path(tmp_str)
            src_file = tmp_dir / filename
            fixed_name = f"{Path(filename).stem}_fixed.kicad_pcb"
            fixed_file = tmp_dir / fixed_name
            src_file.write_text(content, encoding="utf-8")

            fix_res = auto_fix_pcb_dfm(
                src_file,
                factory_profile=factory_profile,
                output_path=fixed_file,
                fix_surcharges=fix_surcharges,
            )

            target_for_render = fixed_file if fixed_file.is_file() else src_file
            svg_out = tmp_dir / "fixed_overlay.svg"
            visual = render_pcb_violations(
                target_for_render,
                output_path=svg_out,
                factory_profile=factory_profile,
                side=side,
                refill_zones=True,
            )
            fixed_content = target_for_render.read_text(encoding="utf-8")
            return JSONResponse(
                {
                    "autofix": fix_res.model_dump(),
                    "fixed_filename": fixed_name,
                    "fixed_content": fixed_content,
                    "visual": visual.model_dump(),
                    "svg": svg_out.read_text(encoding="utf-8"),
                }
            )
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)


def render_studio_html() -> HTMLResponse:
    """GET / — serve the self-contained interactive Hardware DFM Studio web page."""
    profile_options = "\n".join(
        f'          <option value="{p}"{" selected" if p == "jlcpcb_4layer" else ""}>{p}</option>'
        for p in sorted(FACTORY_PROFILES)
    )
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>hw-dfm-mcp v{__version__} — Hardware DFM Studio</title>
  <style>
    :root {{
      --bg: #0b1120; --panel: #111827; --panel-alt: #1e293b; --border: #334155;
      --text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8;
      --pass: #22c55e; --fail: #ef4444; --warn: #f59e0b; --info: #06b6d4;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5;
    }}
    header {{
      display: flex; align-items: center; justify-content: space-between; gap: 16px;
      padding: 16px 24px; border-bottom: 1px solid var(--border); background: #0f172a;
    }}
    .brand {{ display: flex; align-items: center; gap: 12px; }}
    .brand h1 {{ margin: 0; font-size: 1.15rem; letter-spacing: 0.01em; }}
    .pill {{
      display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 0.75rem;
      font-weight: 700; font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      background: #1e293b; color: var(--accent); border: 1px solid #334155;
    }}
    .pill.pass {{ background: rgba(34,197,94,.16); color: #4ade80; border-color: rgba(34,197,94,.4); }}
    .pill.fail {{ background: rgba(239,68,68,.16); color: #f87171; border-color: rgba(239,68,68,.4); }}
    .pill.warn {{ background: rgba(245,158,11,.16); color: #fbbf24; border-color: rgba(245,158,11,.4); }}
    main {{ max-width: 1360px; margin: 0 auto; padding: 24px; display: grid; gap: 20px; }}
    .controls {{
      display: grid; grid-template-columns: 1.5fr 1fr; gap: 18px;
    }}
    @media (max-width: 900px) {{ .controls {{ grid-template-columns: 1fr; }} }}
    .card {{
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px;
    }}
    .dropzone {{
      border: 2px dashed #475569; border-radius: 10px; padding: 28px 18px; text-align: center;
      cursor: pointer; transition: border-color .15s, background .15s;
    }}
    .dropzone.dragover {{ border-color: var(--accent); background: rgba(56,189,248,.08); }}
    .dropzone strong {{ display: block; font-size: 1rem; margin-bottom: 4px; }}
    .dropzone span {{ color: var(--muted); font-size: 0.85rem; }}
    .row {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 12px; }}
    label {{ font-size: 0.85rem; color: var(--muted); display: flex; align-items: center; gap: 6px; }}
    select, button {{
      background: var(--panel-alt); color: var(--text); border: 1px solid var(--border);
      border-radius: 8px; padding: 8px 12px; font-size: 0.88rem; cursor: pointer;
    }}
    button.primary {{ background: #0284c7; border-color: #38bdf8; font-weight: 600; }}
    button.fix {{ background: #15803d; border-color: #22c55e; font-weight: 600; }}
    button:disabled {{ opacity: 0.45; cursor: not-allowed; }}
    .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }}
    .kpi {{
      background: var(--panel-alt); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
    }}
    .kpi .label {{ font-size: 0.75rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }}
    .kpi .val {{ font-size: 1.35rem; font-weight: 700; margin-top: 4px; font-family: ui-monospace, monospace; }}
    .grid-2 {{ display: grid; grid-template-columns: 1.15fr 1fr; gap: 18px; }}
    @media (max-width: 1024px) {{ .grid-2 {{ grid-template-columns: 1fr; }} }}
    .svg-stage {{
      background: #f8fafc; border-radius: 10px; overflow: auto; max-height: 560px;
      border: 1px solid var(--border); padding: 8px; text-align: center;
    }}
    .svg-stage svg {{ width: 100%; height: auto; transition: transform .15s; transform-origin: top left; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.84rem; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #1e293b; vertical-align: top; }}
    th {{ color: var(--muted); font-weight: 600; font-size: 0.76rem; text-transform: uppercase; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 0.8rem; }}
    .status-bar {{ font-size: 0.86rem; color: var(--accent); min-height: 22px; }}
    .hidden {{ display: none; }}
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <h1>hw-dfm-mcp — Hardware DFM Studio</h1>
      <span class="pill">v{__version__}</span>
      <span class="pill">MCP /mcp</span>
      <span class="pill">REST /api/inspect</span>
    </div>
    <div class="mono" style="color:var(--muted)">Headless KiCad DRC · ERC · SI · PCBA · Auto-Fix</div>
  </header>

  <main>
    <section class="controls">
      <div class="card">
        <div id="dropzone" class="dropzone">
          <strong>Drop a KiCad <code>.kicad_pcb</code> or <code>.kicad_sch</code> file here</strong>
          <span id="fileLabel">or click to browse — processed non-destructively in an isolated sandbox</span>
          <input id="fileInput" type="file" accept=".kicad_pcb,.kicad_sch" class="hidden" />
        </div>
        <div id="statusBar" class="status-bar" style="margin-top:10px"></div>
      </div>

      <div class="card">
        <div class="row" style="margin-top:0">
          <label>Factory Profile
            <select id="profileSelect">
{profile_options}
            </select>
          </label>
          <label>Side
            <select id="sideSelect">
              <option value="top" selected>Top</option>
              <option value="bottom">Bottom (Mirrored)</option>
            </select>
          </label>
        </div>
        <div class="row">
          <label><input id="chkPcba" type="checkbox" checked /> PCBA Basic/Extended Fees</label>
          <label><input id="chkSi" type="checkbox" checked /> Signal Integrity (Diff Pairs)</label>
          <label><input id="chkCompare" type="checkbox" /> Compare All Fabs</label>
        </div>
        <div class="row">
          <button id="btnInspect" class="primary" disabled>Run Hardware DFM</button>
          <button id="btnFix" class="fix" disabled>Auto-Fix &amp; Download PCB</button>
        </div>
      </div>
    </section>

    <section id="resultsSection" class="hidden" style="display:grid; gap:18px;">
      <div id="kpiRow" class="kpis"></div>
      <div id="visualAndViolations" class="grid-2">
        <div class="card" id="svgCard">
          <div class="row" style="margin-top:0; justify-content:space-between;">
            <strong>Visual Violation Overlay (SVG)</strong>
            <div class="row" style="margin-top:0">
              <button id="btnZoomOut" type="button">−</button>
              <button id="btnZoomReset" type="button">100%</button>
              <button id="btnZoomIn" type="button">+</button>
            </div>
          </div>
          <div id="svgStage" class="svg-stage" style="margin-top:10px"></div>
        </div>
        <div class="card">
          <strong>Actionable Violations &amp; Fix Instructions</strong>
          <div style="overflow:auto; max-height:560px; margin-top:10px">
            <table>
              <thead><tr><th>ID</th><th>Severity</th><th>Location / Target</th><th>Fix Instruction</th></tr></thead>
              <tbody id="violationsBody"></tbody>
            </table>
          </div>
        </div>
      </div>
      <div id="extrasGrid" class="grid-2"></div>
    </section>
  </main>

  <script>
    const state = {{ filename: null, content: null, zoom: 1.0 }};
    const dropzone = document.getElementById('dropzone');
    const fileInput = document.getElementById('fileInput');
    const fileLabel = document.getElementById('fileLabel');
    const statusBar = document.getElementById('statusBar');
    const btnInspect = document.getElementById('btnInspect');
    const btnFix = document.getElementById('btnFix');
    const resultsSection = document.getElementById('resultsSection');
    const kpiRow = document.getElementById('kpiRow');
    const svgStage = document.getElementById('svgStage');
    const svgCard = document.getElementById('svgCard');
    const violationsBody = document.getElementById('violationsBody');
    const extrasGrid = document.getElementById('extrasGrid');

    function esc(s) {{
      return String(s ?? '').replace(/[&<>"]/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
    }}

    function loadFile(file) {{
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {{
        state.filename = file.name;
        state.content = reader.result;
        fileLabel.textContent = `Loaded ${{file.name}} (${{(file.size / 1024).toFixed(1)}} KB)`;
        btnInspect.disabled = false;
        btnFix.disabled = !file.name.toLowerCase().endsWith('.kicad_pcb');
        statusBar.textContent = 'Ready. Click "Run Hardware DFM" to validate.';
      }};
      reader.readAsText(file);
    }}

    dropzone.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', e => loadFile(e.target.files[0]));
    dropzone.addEventListener('dragover', e => {{ e.preventDefault(); dropzone.classList.add('dragover'); }});
    dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
    dropzone.addEventListener('drop', e => {{
      e.preventDefault(); dropzone.classList.remove('dragover'); loadFile(e.dataTransfer.files[0]);
    }});

    function applyZoom() {{
      const svg = svgStage.querySelector('svg');
      if (svg) svg.style.transform = `scale(${{state.zoom}})`;
      document.getElementById('btnZoomReset').textContent = `${{Math.round(state.zoom * 100)}}%`;
    }}
    document.getElementById('btnZoomIn').onclick = () => {{ state.zoom = Math.min(4, state.zoom + 0.25); applyZoom(); }};
    document.getElementById('btnZoomOut').onclick = () => {{ state.zoom = Math.max(0.5, state.zoom - 0.25); applyZoom(); }};
    document.getElementById('btnZoomReset').onclick = () => {{ state.zoom = 1.0; applyZoom(); }};

    function sevBadge(sev) {{
      const cls = sev === 'BLOCKER' ? 'fail' : (sev === 'COST_SURCHARGE' ? 'warn' : '');
      return `<span class="pill ${{cls}}">${{esc(sev)}}</span>`;
    }}

    btnInspect.addEventListener('click', async () => {{
      if (!state.content) return;
      statusBar.textContent = 'Running headless KiCad compiler...';
      btnInspect.disabled = true; btnFix.disabled = true;
      try {{
        const resp = await fetch('/api/inspect', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            filename: state.filename,
            content: state.content,
            factory_profile: document.getElementById('profileSelect').value,
            side: document.getElementById('sideSelect').value,
            include_pcba: document.getElementById('chkPcba').checked,
            include_si: document.getElementById('chkSi').checked,
            include_compare_fabs: document.getElementById('chkCompare').checked,
          }}),
        }});
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || 'Validation failed');
        renderInspectResult(data);
        statusBar.textContent = `Completed inspection for ${{data.filename}}.`;
      }} catch (err) {{
        statusBar.textContent = `Error: ${{err.message}}`;
      }} finally {{
        btnInspect.disabled = false;
        btnFix.disabled = !state.filename.toLowerCase().endsWith('.kicad_pcb');
      }}
    }});

    btnFix.addEventListener('click', async () => {{
      if (!state.content) return;
      statusBar.textContent = 'Running iterative copy-on-write Auto-Fix + DRC verification...';
      btnFix.disabled = true;
      try {{
        const resp = await fetch('/api/autofix', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            filename: state.filename,
            content: state.content,
            factory_profile: document.getElementById('profileSelect').value,
            side: document.getElementById('sideSelect').value,
          }}),
        }});
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || 'Auto-fix failed');
        const af = data.autofix;
        statusBar.textContent = `Auto-Fix: ${{af.status}} (Blockers ${{af.before_blockers}} -> ${{af.after_blockers}}, ${{af.patches_applied.length}} patch(es)). Downloading ${{data.fixed_filename}}...`;
        svgStage.innerHTML = data.svg;
        state.zoom = 1.0; applyZoom();
        const blob = new Blob([data.fixed_content], {{ type: 'text/plain;charset=utf-8' }});
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = data.fixed_filename;
        a.click();
      }} catch (err) {{
        statusBar.textContent = `Auto-Fix error: ${{err.message}}`;
      }} finally {{
        btnFix.disabled = false;
      }}
    }});

    function renderInspectResult(data) {{
      resultsSection.classList.remove('hidden');
      extrasGrid.innerHTML = '';

      if (data.kind === 'schematic') {{
        const erc = data.erc;
        svgCard.classList.add('hidden');
        kpiRow.innerHTML = [
          ['ERC Status', `<span class="pill ${{erc.status==='PASSED'?'pass':'fail'}}">${{erc.status}}</span>`],
          ['Blockers', erc.summary.BLOCKER],
          ['Warnings', erc.summary.WARNING],
          ['Sheets', erc.sheets_checked],
          ['KiCad', esc(erc.kicad_version)],
        ].map(([l, v]) => `<div class="kpi"><div class="label">${{l}}</div><div class="val">${{v}}</div></div>`).join('');
        violationsBody.innerHTML = erc.violations.length
          ? erc.violations.map(v => `<tr><td class="mono">${{esc(v.id)}}</td><td>${{sevBadge(v.severity)}}</td><td class="mono">${{esc(v.component_or_net)}}<br/>(${{v.location_mm.x}}, ${{v.location_mm.y}})</td><td>${{esc(v.fix_instruction)}}</td></tr>`).join('')
          : '<tr><td colspan="4" style="color:#4ade80">0 ERC violations — schematic passed!</td></tr>';
        return;
      }}

      svgCard.classList.remove('hidden');
      const dfm = data.dfm, cost = data.cost;
      kpiRow.innerHTML = [
        ['DFM Status', `<span class="pill ${{dfm.status==='PASSED'?'pass':'fail'}}">${{dfm.status}}</span>`],
        ['Blockers', dfm.summary.BLOCKER],
        ['Surcharges', dfm.summary.COST_SURCHARGE],
        ['Warnings', dfm.summary.WARNING],
        ['Est. 5pcs Cost', `$${{cost.estimated_total_usd_5pcs.toFixed(2)}}`],
        ['Board Size', `${{cost.board_dimensions_mm.width_mm}}×${{cost.board_dimensions_mm.height_mm}}mm`],
      ].map(([l, v]) => `<div class="kpi"><div class="label">${{l}}</div><div class="val">${{v}}</div></div>`).join('');

      svgStage.innerHTML = data.svg;
      state.zoom = 1.0; applyZoom();

      violationsBody.innerHTML = dfm.violations.length
        ? dfm.violations.map(v => `<tr><td class="mono">${{esc(v.id)}}</td><td>${{sevBadge(v.severity)}}</td><td class="mono">${{esc(v.component_or_net)}}<br/>(${{v.location_mm.x}}, ${{v.location_mm.y}}, ${{esc(v.location_mm.layer)}})</td><td>${{esc(v.fix_instruction)}}</td></tr>`).join('')
        : '<tr><td colspan="4" style="color:#4ade80">0 DFM violations — ready for fabrication!</td></tr>';

      if (data.pcba) {{
        const p = data.pcba;
        extrasGrid.innerHTML += `<div class="card"><strong>PCBA Assembly &amp; JLCPCB Basic/Extended Fees</strong>
          <p class="mono" style="color:var(--muted)">${{p.total_components}} parts · ${{p.assembly_sides}} · ${{p.basic_part_count}} Basic ($0) / ${{p.extended_part_count}} Extended (+$${{p.estimated_extended_feeder_fee_usd.toFixed(2)}})</p>
          <table><thead><tr><th>Comment</th><th>Qty</th><th>Tier</th><th>Basic Swap</th></tr></thead><tbody>
          ${{p.bom.slice(0, 12).map(b => `<tr><td>${{esc(b.comment)}}</td><td>${{b.quantity}}</td><td>${{esc(b.jlcpcb_tier)}}</td><td class="mono">${{esc(b.suggested_basic_part || '—')}}</td></tr>`).join('')}}
          </tbody></table></div>`;
      }}
      if (data.signal_integrity) {{
        const si = data.signal_integrity;
        extrasGrid.innerHTML += `<div class="card"><strong>High-Speed Signal Integrity (${{esc(si.stackup_profile)}})</strong>
          <p class="mono" style="color:var(--muted)">${{si.differential_pairs_found}} diff pair(s) · Status: ${{si.status}}</p>
          <table><thead><tr><th>Pair</th><th>Protocol</th><th>Skew</th><th>Est. Zdiff</th></tr></thead><tbody>
          ${{si.differential_pairs.length
            ? si.differential_pairs.map(d => `<tr><td class="mono">${{esc(d.pair_name)}}</td><td>${{esc(d.protocol)}}</td><td class="mono">${{d.skew_mm}}mm (${{d.skew_ps}}ps)</td><td class="mono">${{d.estimated_zdiff_ohm ?? 'n/a'}}Ω / ${{d.target_zdiff_ohm}}Ω</td></tr>`).join('')
            : '<tr><td colspan="4" style="color:var(--muted)">No differential pairs detected.</td></tr>'}}
          </tbody></table></div>`;
      }}
      if (data.fab_comparison) {{
        const cmp = data.fab_comparison;
        extrasGrid.innerHTML += `<div class="card"><strong>Multi-Fab Comparison</strong>
          <p style="color:#4ade80; font-size:0.86rem">${{esc(cmp.recommendation_reason)}}</p>
          <table><thead><tr><th>Profile</th><th>Status</th><th>Blockers</th><th>Est. Total</th></tr></thead><tbody>
          ${{cmp.options.map(o => `<tr><td class="mono">${{esc(o.factory_profile)}}</td><td>${{o.dfm_status}}</td><td>${{o.blocker_count}}</td><td class="mono">$${{o.estimated_total_usd.toFixed(2)}}</td></tr>`).join('')}}
          </tbody></table></div>`;
      }}
    }}
  </script>
</body>
</html>"""
    return HTMLResponse(html, status_code=200)
