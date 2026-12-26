"""Visual PCB Violation SVG Overlay Renderer.

Plots a board via headless `kicad-cli pcb export svg` and injects crisp,
color-coded DFM violation callout markers (`BLOCKER`, `COST_SURCHARGE`, `WARNING`),
pairwise clearance links, interactive `<title>` tooltips, and a dark HUD legend
banner so engineers and multimodal AI models can inspect failures visually.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape as xml_escape

from hw_dfm_mcp.engine.drc_parser import parse_drc_report
from hw_dfm_mcp.engine.kicad_runner import (
    KiCadExecutionError,
    find_kicad_cli,
    run_kicad_drc,
    supports_cli_flag,
)
from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.schemas import AnnotatedMarker, DFMReport, VisualRenderResult


_VIEWBOX_RE = re.compile(
    r'viewBox\s*=\s*"\s*([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s*"'
)
_WIDTH_ATTR_RE = re.compile(r'width\s*=\s*"[^"]*"')
_HEIGHT_ATTR_RE = re.compile(r'height\s*=\s*"[^"]*"')
_SVG_OPEN_TAG_RE = re.compile(r"<svg\b[^>]*>", re.DOTALL)

_SEVERITY_COLORS: dict[str, tuple[str, str]] = {
    "BLOCKER": ("#EF4444", "#7F1D1D"),        # bright red ring / dark red badge fill
    "COST_SURCHARGE": ("#F59E0B", "#78350F"),  # amber ring / dark amber badge fill
    "WARNING": ("#06B6D4", "#164E63"),         # cyan ring / dark cyan badge fill
}

_NON_SPATIAL_CATEGORIES = {"board_thickness_surcharge"}


def _export_raw_svg(
    src_pcb: Path,
    layers: list[str],
    *,
    side: Literal["top", "bottom"],
    kicad_cli: str | Path | None = None,
    timeout_s: float = 90.0,
) -> str:
    """Invoke `kicad-cli pcb export svg` inside an isolated temp directory."""
    cli_path = find_kicad_cli(kicad_cli)
    with tempfile.TemporaryDirectory(prefix="hw_dfm_svg_") as tmp_str:
        tmp_dir = Path(tmp_str)
        work_pcb = tmp_dir / src_pcb.name
        raw_svg = tmp_dir / "board.svg"
        shutil.copy2(src_pcb, work_pcb)

        cmd = [
            str(cli_path),
            "pcb",
            "export",
            "svg",
            "--output",
            str(raw_svg),
            "--layers",
            ",".join(layers),
            "--page-size-mode",
            "2",
            "--exclude-drawing-sheet",
            "--drill-shape-opt",
            "2",
        ]
        if supports_cli_flag(cli_path, ("pcb", "export", "svg"), "--mode-single"):
            cmd.append("--mode-single")
        if supports_cli_flag(cli_path, ("pcb", "export", "svg"), "--check-zones"):
            cmd.append("--check-zones")
        if side == "bottom":
            cmd.append("--mirror")
        cmd.append(str(work_pcb))

        proc = subprocess.run(
            cmd,
            cwd=str(tmp_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0 or not raw_svg.is_file():
            raise KiCadExecutionError(
                f"kicad-cli pcb export svg failed (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return raw_svg.read_text(encoding="utf-8")


def _board_to_svg_xy(
    x_mm: float,
    y_mm: float,
    *,
    min_x: float,
    min_y: float,
    vb_w: float,
    side: Literal["top", "bottom"],
) -> tuple[float, float]:
    """Map KiCad board coordinates (mm) to `--page-size-mode 2` SVG coordinates (mm)."""
    rel_x = x_mm - min_x
    rel_y = y_mm - min_y
    if side == "bottom":
        return round(vb_w - rel_x, 4), round(rel_y, 4)
    return round(rel_x, 4), round(rel_y, 4)


def _select_plot_layers(
    side: Literal["top", "bottom"],
    report: DFMReport,
    copper_layers: list[str],
) -> list[str]:
    """Choose clean high-contrast layers for the selected side plus any violated inner copper."""
    layers = ["F.Cu", "F.SilkS", "Edge.Cuts"] if side == "top" else ["B.Cu", "B.SilkS", "Edge.Cuts"]
    inner_violated = {
        v.location_mm.layer
        for v in report.violations
        if v.location_mm.layer in copper_layers and v.location_mm.layer not in {"F.Cu", "B.Cu"}
    }
    for inner in sorted(inner_violated):
        layers.insert(1, inner)
    return layers


def _build_overlay_svg(
    raw_svg: str,
    *,
    report: DFMReport,
    side: Literal["top", "bottom"],
    min_x: float,
    min_y: float,
    max_markers: int,
    include_warnings: bool,
) -> tuple[str, float, float, list[AnnotatedMarker]]:
    """Inject light board backdrop, dark HUD header/legend, and violation callouts into KiCad SVG."""
    open_match = _SVG_OPEN_TAG_RE.search(raw_svg)
    vb_match = _VIEWBOX_RE.search(raw_svg)
    if not open_match or not vb_match:
        raise KiCadExecutionError("Exported KiCad SVG did not contain a valid <svg viewBox=...> header.")

    vb_x = float(vb_match.group(1))
    vb_y = float(vb_match.group(2))
    vb_w = max(float(vb_match.group(3)), 1.0)
    vb_h = max(float(vb_match.group(4)), 1.0)

    ref_dim = min(vb_w, vb_h)
    pad = round(max(2.0, min(ref_dim * 0.08, 10.0)), 3)
    header_h = round(max(7.5, min(vb_w * 0.085, 16.0)), 3)

    new_vb_x = round(vb_x - pad, 4)
    new_vb_y = round(vb_y - pad - header_h, 4)
    new_vb_w = round(vb_w + 2.0 * pad, 4)
    new_vb_h = round(vb_h + 2.0 * pad + header_h, 4)

    # Update root <svg> viewBox and physical mm dimensions
    orig_open_tag = open_match.group(0)
    updated_tag = _VIEWBOX_RE.sub(
        f'viewBox="{new_vb_x:.4f} {new_vb_y:.4f} {new_vb_w:.4f} {new_vb_h:.4f}"',
        orig_open_tag,
        count=1,
    )
    updated_tag = _WIDTH_ATTR_RE.sub(f'width="{new_vb_w:.4f}mm"', updated_tag, count=1)
    updated_tag = _HEIGHT_ATTR_RE.sub(f'height="{new_vb_h:.4f}mm"', updated_tag, count=1)

    # Scale annotation primitives cleanly relative to board size
    marker_r = round(max(0.75, min(ref_dim * 0.028, 3.2)), 3)
    stroke_w = round(max(0.16, marker_r * 0.22), 3)
    font_size = round(max(1.2, min(header_h * 0.28, 3.4)), 3)
    label_font = round(max(0.95, min(marker_r * 1.15, 2.6)), 3)

    # Light canvas backdrop placed BEFORE KiCad board geometry
    backdrop_svg = (
        f'\n<g id="hw-dfm-backdrop">\n'
        f'  <rect x="{new_vb_x:.4f}" y="{new_vb_y:.4f}" width="{new_vb_w:.4f}" '
        f'height="{new_vb_h:.4f}" fill="#F8FAFC" />\n'
        f'  <rect x="{vb_x:.4f}" y="{vb_y:.4f}" width="{vb_w:.4f}" '
        f'height="{vb_h:.4f}" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="{stroke_w:.3f}" />\n'
        f"</g>\n"
    )

    # Top dark HUD banner with status pill & severity legend
    status_color = "#16A34A" if report.status == "PASSED" else "#DC2626"
    board_name = xml_escape(Path(report.pcb_file).name)
    profile_esc = xml_escape(report.factory_profile)
    side_label = side.upper()
    hdr_x = new_vb_x
    hdr_y = new_vb_y
    text_y1 = round(hdr_y + header_h * 0.42, 3)
    text_y2 = round(hdr_y + header_h * 0.78, 3)
    pill_w = round(min(new_vb_w * 0.22, font_size * 7.2), 3)
    pill_h = round(header_h * 0.56, 3)
    pill_x = round(hdr_x + new_vb_w - pill_w - pad * 0.6, 3)
    pill_y = round(hdr_y + (header_h - pill_h) * 0.5, 3)
    dot_r = round(font_size * 0.34, 3)

    s = report.summary
    hud_lines = [
        '<g id="hw-dfm-hud" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">',
        f'  <rect x="{hdr_x:.4f}" y="{hdr_y:.4f}" width="{new_vb_w:.4f}" height="{header_h:.4f}" fill="#0F172A" />',
        f'  <text x="{hdr_x + pad * 0.6:.3f}" y="{text_y1:.3f}" fill="#F8FAFC" font-size="{font_size:.3f}" font-weight="700">'
        f"HW-DFM Visual Inspection | {board_name} ({profile_esc} / {side_label})</text>",
        f'  <circle cx="{hdr_x + pad * 0.6 + dot_r:.3f}" cy="{text_y2 - dot_r * 0.7:.3f}" r="{dot_r:.3f}" fill="#EF4444" />',
        f'  <text x="{hdr_x + pad * 0.6 + dot_r * 3.0:.3f}" y="{text_y2:.3f}" fill="#CBD5E1" font-size="{font_size * 0.82:.3f}">'
        f"BLOCKER: {s.BLOCKER}   SURCHARGE: {s.COST_SURCHARGE}   WARNING: {s.WARNING}</text>",
        f'  <rect x="{pill_x:.3f}" y="{pill_y:.3f}" width="{pill_w:.3f}" height="{pill_h:.3f}" rx="{pill_h * 0.25:.3f}" fill="{status_color}" />',
        f'  <text x="{pill_x + pill_w * 0.5:.3f}" y="{pill_y + pill_h * 0.68:.3f}" fill="#FFFFFF" '
        f'font-size="{font_size * 0.88:.3f}" font-weight="700" text-anchor="middle">{report.status}</text>',
        "</g>",
    ]

    # Spatial violation callout markers
    marker_lines = [
        '<g id="hw-dfm-annotations" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">'
    ]
    markers: list[AnnotatedMarker] = []
    seen_coords: dict[tuple[float, float], int] = {}

    for v in report.violations:
        if len(markers) >= max_markers:
            break
        if not include_warnings and v.severity == "WARNING":
            continue
        if v.category in _NON_SPATIAL_CATEGORIES:
            continue

        sx, sy = _board_to_svg_xy(
            v.location_mm.x,
            v.location_mm.y,
            min_x=min_x,
            min_y=min_y,
            vb_w=vb_w,
            side=side,
        )
        ring_color, badge_fill = _SEVERITY_COLORS.get(v.severity, ("#EF4444", "#7F1D1D"))

        # Stagger label badge slightly when multiple violations overlap at identical coordinates
        coord_key = (round(sx, 1), round(sy, 1))
        stack_idx = seen_coords.get(coord_key, 0)
        seen_coords[coord_key] = stack_idx + 1

        tip = xml_escape(
            f"{v.id} [{v.severity}] {v.category} ({v.component_or_net} @ {v.location_mm.layer}): "
            f"{v.issue} -> {v.fix_instruction}"
        )
        marker_lines.append(f'  <g id="marker-{xml_escape(v.id)}" data-severity="{v.severity}" data-category="{xml_escape(v.category)}">')
        marker_lines.append(f"    <title>{tip}</title>")

        # Pairwise connecting line for clearance / hole_to_hole violations
        if v.secondary_location_mm is not None:
            sx2, sy2 = _board_to_svg_xy(
                v.secondary_location_mm.x,
                v.secondary_location_mm.y,
                min_x=min_x,
                min_y=min_y,
                vb_w=vb_w,
                side=side,
            )
            marker_lines.append(
                f'    <line x1="{sx:.4f}" y1="{sy:.4f}" x2="{sx2:.4f}" y2="{sy2:.4f}" '
                f'stroke="{ring_color}" stroke-width="{stroke_w * 0.9:.3f}" stroke-dasharray="{stroke_w * 2.5:.3f} {stroke_w * 1.5:.3f}" />'
            )
            marker_lines.append(
                f'    <circle cx="{sx2:.4f}" cy="{sy2:.4f}" r="{marker_r * 0.55:.3f}" '
                f'fill="none" stroke="{ring_color}" stroke-width="{stroke_w * 0.8:.3f}" />'
            )

        # Halo + crosshair reticle
        cross = marker_r * 1.35
        marker_lines.append(
            f'    <circle cx="{sx:.4f}" cy="{sy:.4f}" r="{marker_r:.3f}" '
            f'fill="{ring_color}" fill-opacity="0.16" stroke="{ring_color}" stroke-width="{stroke_w:.3f}" />'
        )
        marker_lines.append(
            f'    <line x1="{sx - cross:.4f}" y1="{sy:.4f}" x2="{sx + cross:.4f}" y2="{sy:.4f}" '
            f'stroke="{ring_color}" stroke-width="{stroke_w * 0.65:.3f}" />'
        )
        marker_lines.append(
            f'    <line x1="{sx:.4f}" y1="{sy - cross:.4f}" x2="{sx:.4f}" y2="{sy + cross:.4f}" '
            f'stroke="{ring_color}" stroke-width="{stroke_w * 0.65:.3f}" />'
        )

        # Compact callout pill label offset away from crosshair
        badge_w = round(label_font * (len(v.id) * 0.68 + 0.9), 3)
        badge_h = round(label_font * 1.45, 3)
        offset_dir = -1.0 if sx > vb_w * 0.72 else 1.0
        bx = round(sx + offset_dir * (marker_r * 1.15) - (badge_w if offset_dir < 0 else 0.0), 3)
        by = round(sy - marker_r * 1.15 - badge_h * 0.5 + stack_idx * (badge_h * 1.15), 3)
        # Keep badge inside canvas bounds
        bx = max(new_vb_x + 0.5, min(bx, new_vb_x + new_vb_w - badge_w - 0.5))
        by = max(vb_y - pad * 0.7, min(by, vb_y + vb_h + pad * 0.7 - badge_h))

        marker_lines.append(
            f'    <rect x="{bx:.3f}" y="{by:.3f}" width="{badge_w:.3f}" height="{badge_h:.3f}" '
            f'rx="{badge_h * 0.25:.3f}" fill="{badge_fill}" stroke="{ring_color}" stroke-width="{stroke_w * 0.55:.3f}" />'
        )
        marker_lines.append(
            f'    <text x="{bx + badge_w * 0.5:.3f}" y="{by + badge_h * 0.74:.3f}" '
            f'fill="#FFFFFF" font-size="{label_font:.3f}" font-weight="700" text-anchor="middle">{xml_escape(v.id)}</text>'
        )
        marker_lines.append("  </g>")

        markers.append(
            AnnotatedMarker(
                violation_id=v.id,
                severity=v.severity,
                category=v.category,
                component_or_net=v.component_or_net,
                board_x_mm=v.location_mm.x,
                board_y_mm=v.location_mm.y,
                svg_x_mm=sx,
                svg_y_mm=sy,
                layer=v.location_mm.layer,
            )
        )

    marker_lines.append("</g>")

    overlay_tail = "\n" + "\n".join(hud_lines) + "\n" + "\n".join(marker_lines) + "\n</svg>"

    # Reassemble SVG: replace root <svg ...>, insert backdrop right after <svg ...>, append HUD + markers before </svg>
    prefix = raw_svg[: open_match.start()]
    body = raw_svg[open_match.end() :]
    close_idx = body.rfind("</svg>")
    if close_idx == -1:
        raise KiCadExecutionError("Exported KiCad SVG is missing closing </svg> tag.")
    inner_body = body[:close_idx]
    annotated_svg = f"{prefix}{updated_tag}{backdrop_svg}{inner_body}{overlay_tail}"
    return annotated_svg, round(vb_w, 3), round(vb_h, 3), markers


def render_pcb_violations(
    pcb_path: str | Path,
    output_path: str | Path,
    *,
    factory_profile: str = "jlcpcb_4layer",
    side: Literal["top", "bottom"] = "top",
    refill_zones: bool = True,
    include_warnings: bool = True,
    max_markers: int = 50,
    kicad_cli: str | Path | None = None,
) -> VisualRenderResult:
    """Run headless DRC and generate an annotated PCB SVG highlighting DFM violations.

    Non-destructively inspects the input `.kicad_pcb` in isolated temp workspaces and writes
    a self-contained `.svg` file with color-coded crosshair callouts, pairwise clearance links,
    hover tooltips, and a top HUD status banner.
    """
    src_pcb = Path(pcb_path).resolve()
    if not src_pcb.is_file():
        raise FileNotFoundError(f"PCB file not found: {src_pcb}")
    if src_pcb.suffix.lower() != ".kicad_pcb":
        raise ValueError(f"Expected a .kicad_pcb file, got: {src_pcb.name}")
    if side not in ("top", "bottom"):
        raise ValueError(f"side must be 'top' or 'bottom', got: {side!r}")

    out_svg = Path(output_path).resolve()
    if out_svg.suffix.lower() != ".svg":
        out_svg = out_svg.with_suffix(".svg")

    geo = inspect_pcb(src_pcb)
    drc_run = run_kicad_drc(
        src_pcb,
        factory_profile=factory_profile,
        kicad_cli=kicad_cli,
        refill_zones=refill_zones,
    )
    report = parse_drc_report(
        drc_run.raw_report,
        pcb_path=src_pcb,
        factory_profile=factory_profile,
        kicad_version=drc_run.kicad_version,
        geometry=geo,
        max_violations=max(max_markers, 100),
        include_warnings=include_warnings,
    )

    layers = _select_plot_layers(side, report, geo.copper_layers)
    raw_svg = _export_raw_svg(src_pcb, layers, side=side, kicad_cli=kicad_cli)

    min_x, min_y = (geo.outline_bbox[0], geo.outline_bbox[1]) if geo.outline_bbox else (0.0, 0.0)
    annotated_svg, width_mm, height_mm, markers = _build_overlay_svg(
        raw_svg,
        report=report,
        side=side,
        min_x=min_x,
        min_y=min_y,
        max_markers=max(1, max_markers),
        include_warnings=include_warnings,
    )

    out_svg.parent.mkdir(parents=True, exist_ok=True)
    out_svg.write_text(annotated_svg, encoding="utf-8")

    notes = [
        f"Plotted layers: {', '.join(layers)} ({side} view, mirrored={side == 'bottom'}).",
        f"Annotated {len(markers)} spatial violation marker(s) onto {out_svg.name}.",
    ]
    if report.status == "PASSED" and not markers:
        notes.append("Board passed with 0 blockers; clean PCB render generated with PASSED HUD badge.")

    return VisualRenderResult(
        status=report.status,
        pcb_file=str(src_pcb),
        factory_profile=factory_profile,
        kicad_version=drc_run.kicad_version,
        side=side,
        svg_path=str(out_svg),
        width_mm=width_mm,
        height_mm=height_mm,
        annotated_count=len(markers),
        markers=markers,
        dfm_summary=report.summary,
        notes=notes,
    )
