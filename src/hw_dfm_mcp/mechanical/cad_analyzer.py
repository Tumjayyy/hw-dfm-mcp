"""Headless Mechanical / CNC / 3D Printing & PCB-Enclosure Fit DFM Engine (Phase 2).

Supports:
- Binary and ASCII `.stl` meshes natively in pure Python (watertightness, volume,
  raycast wall thickness, concave 3-axis CNC vertical corner detection, overhang ratio).
- ISO-10303-21 `.step` / `.stp` B-Rep files via optional headless `FreeCADCmd`
  tessellation with automatic pure-Python STEP geometric entity inspection fallback.
- Cross-domain PCB-to-enclosure interference checking against a `.kicad_pcb`.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from hw_dfm_mcp.engine.sexpr import inspect_pcb
from hw_dfm_mcp.schemas import (
    DFMSummary,
    MechanicalDFMReport,
    MechanicalDimensionsMM,
    MechanicalMetrics,
    MechanicalViolation,
    PCBFitCheck,
)

Vec3 = tuple[float, float, float]
Tri = tuple[Vec3, Vec3, Vec3, Vec3]  # (v0, v1, v2, unit_normal)


@dataclass(frozen=True)
class MechanicalProcessSpec:
    profile_id: str
    display_name: str
    process_type: str  # "cnc" or "3dprint"
    min_wall_mm: float
    recommended_wall_mm: float
    min_internal_radius_mm: float
    max_envelope_mm: tuple[float, float, float]
    max_overhang_ratio: float | None
    base_unit_usd: float
    per_cm3_usd: float


MECHANICAL_PROFILES: dict[str, MechanicalProcessSpec] = {
    "cnc_aluminum_6061": MechanicalProcessSpec(
        profile_id="cnc_aluminum_6061",
        display_name="3-Axis CNC Milling — Aluminum 6061-T6",
        process_type="cnc",
        min_wall_mm=0.80,
        recommended_wall_mm=1.00,
        min_internal_radius_mm=1.00,
        max_envelope_mm=(250.0, 250.0, 100.0),
        max_overhang_ratio=None,
        base_unit_usd=18.0,
        per_cm3_usd=0.35,
    ),
    "cnc_abs_delrin": MechanicalProcessSpec(
        profile_id="cnc_abs_delrin",
        display_name="3-Axis CNC Milling — POM (Delrin) / ABS Plastic",
        process_type="cnc",
        min_wall_mm=1.50,
        recommended_wall_mm=2.00,
        min_internal_radius_mm=1.00,
        max_envelope_mm=(250.0, 250.0, 100.0),
        max_overhang_ratio=None,
        base_unit_usd=14.0,
        per_cm3_usd=0.22,
    ),
    "sla_resin": MechanicalProcessSpec(
        profile_id="sla_resin",
        display_name="SLA Stereolithography Resin 3D Printing",
        process_type="3dprint",
        min_wall_mm=0.80,
        recommended_wall_mm=1.20,
        min_internal_radius_mm=0.50,
        max_envelope_mm=(200.0, 200.0, 200.0),
        max_overhang_ratio=0.35,
        base_unit_usd=3.0,
        per_cm3_usd=0.18,
    ),
    "fdm_3dprint": MechanicalProcessSpec(
        profile_id="fdm_3dprint",
        display_name="FDM 3D Printing (PLA / PETG / ABS, 0.4mm Nozzle)",
        process_type="3dprint",
        min_wall_mm=1.20,
        recommended_wall_mm=1.60,
        min_internal_radius_mm=0.40,
        max_envelope_mm=(220.0, 220.0, 220.0),
        max_overhang_ratio=0.15,
        base_unit_usd=2.0,
        per_cm3_usd=0.08,
    ),
}


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm(v: Vec3) -> Vec3:
    mag = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if mag < 1e-12:
        return (0.0, 0.0, 0.0)
    return (v[0] / mag, v[1] / mag, v[2] / mag)


def _quantize(v: Vec3) -> tuple[int, int, int]:
    return (round(v[0] * 10000), round(v[1] * 10000), round(v[2] * 10000))


def find_freecad_cmd() -> Path | None:
    """Locate headless FreeCADCmd if installed on the host."""
    env_p = os.environ.get("FREECAD_CMD_PATH")
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    for name in ("freecadcmd", "FreeCADCmd", "freecadcmd.exe", "FreeCADCmd.exe"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates: list[Path] = []
    for root in (Path(r"C:\Program Files"), Path(os.environ.get("LOCALAPPDATA", "")) / "Programs"):
        if root.is_dir():
            candidates.extend(root.glob("FreeCAD*/bin/freecadcmd.exe"))
    for up in (
        Path("/usr/bin/freecadcmd"),
        Path("/usr/local/bin/freecadcmd"),
        Path("/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"),
    ):
        if up.is_file():
            candidates.append(up)
    return candidates[0] if candidates else None


def _tessellate_step_with_freecad(step_path: Path, stl_out: Path, freecad_cmd: Path) -> bool:
    script = (
        "import Part, MeshPart\n"
        f"shape = Part.read({str(step_path)!r})\n"
        "mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=0.1, AngularDeflection=0.35)\n"
        f"mesh.write({str(stl_out)!r})\n"
    )
    with tempfile.TemporaryDirectory(prefix="hw_dfm_fc_") as tmp_str:
        py_file = Path(tmp_str) / "tessellate.py"
        py_file.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [str(freecad_cmd), str(py_file)],
            cwd=tmp_str,
            capture_output=True,
            text=True,
            timeout=90.0,
            check=False,
        )
        return proc.returncode == 0 and stl_out.is_file() and stl_out.stat().st_size > 84


def parse_stl(stl_path: Path) -> tuple[str, list[Tri]]:
    """Parse binary or ASCII STL into a list of `(v0, v1, v2, unit_normal)` triangles."""
    data = stl_path.read_bytes()
    if len(data) >= 84:
        tri_count = struct.unpack_from("<I", data, 80)[0]
        if 84 + tri_count * 50 == len(data):
            tris: list[Tri] = []
            offset = 84
            for _ in range(tri_count):
                vals = struct.unpack_from("<12fH", data, offset)
                offset += 50
                v0 = (vals[3], vals[4], vals[5])
                v1 = (vals[6], vals[7], vals[8])
                v2 = (vals[9], vals[10], vals[11])
                computed_n = _norm(_cross(_sub(v1, v0), _sub(v2, v0)))
                if computed_n == (0.0, 0.0, 0.0):
                    computed_n = _norm((vals[0], vals[1], vals[2]))
                tris.append((v0, v1, v2, computed_n))
            return "stl_binary", tris

    # ASCII STL parser
    text = data.decode("utf-8", errors="replace")
    vertex_re = re.compile(
        r"vertex\s+([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s+"
        r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s+"
        r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)"
    )
    verts = [(float(m.group(1)), float(m.group(2)), float(m.group(3))) for m in vertex_re.finditer(text)]
    if len(verts) < 3 or len(verts) % 3 != 0:
        raise ValueError(f"Invalid or empty STL file: {stl_path}")
    tris = []
    for i in range(0, len(verts), 3):
        v0, v1, v2 = verts[i], verts[i + 1], verts[i + 2]
        n = _norm(_cross(_sub(v1, v0), _sub(v2, v0)))
        tris.append((v0, v1, v2, n))
    return "stl_ascii", tris


def _ray_triangle_intersect(
    orig: Vec3,
    direction: Vec3,
    v0: Vec3,
    v1: Vec3,
    v2: Vec3,
) -> float | None:
    """Möller–Trumbore ray-triangle intersection returning distance t > 0 or None."""
    e1 = _sub(v1, v0)
    e2 = _sub(v2, v0)
    pvec = _cross(direction, e2)
    det = _dot(e1, pvec)
    if abs(det) < 1e-9:
        return None
    inv_det = 1.0 / det
    tvec = _sub(orig, v0)
    u = _dot(tvec, pvec) * inv_det
    if u < -1e-6 or u > 1.0 + 1e-6:
        return None
    qvec = _cross(tvec, e1)
    v = _dot(direction, qvec) * inv_det
    if v < -1e-6 or u + v > 1.0 + 1e-6:
        return None
    t = _dot(e2, qvec) * inv_det
    return t if t > 1e-4 else None


def _analyze_mesh(
    fmt: str,
    tris: list[Tri],
) -> tuple[MechanicalDimensionsMM, MechanicalMetrics]:
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    signed_vol_6 = 0.0
    total_area = 0.0

    # Track directed half-edges for watertightness & dihedral angle checks
    directed_edges: dict[tuple[tuple[int, int, int], tuple[int, int, int]], int] = {}
    edge_faces: dict[
        tuple[tuple[int, int, int], tuple[int, int, int]],
        list[tuple[int, Vec3, Vec3, Vec3]],
    ] = defaultdict(list)

    tri_bboxes: list[tuple[float, float, float, float, float, float]] = []

    for idx, (v0, v1, v2, n) in enumerate(tris):
        for v in (v0, v1, v2):
            xs.append(v[0])
            ys.append(v[1])
            zs.append(v[2])
        tri_bboxes.append(
            (
                min(v0[0], v1[0], v2[0]),
                max(v0[0], v1[0], v2[0]),
                min(v0[1], v1[1], v2[1]),
                max(v0[1], v1[1], v2[1]),
                min(v0[2], v1[2], v2[2]),
                max(v0[2], v1[2], v2[2]),
            )
        )
        c = _cross(_sub(v1, v0), _sub(v2, v0))
        area = 0.5 * math.sqrt(_dot(c, c))
        total_area += area
        signed_vol_6 += _dot(v0, _cross(v1, v2))

        q0, q1, q2 = _quantize(v0), _quantize(v1), _quantize(v2)
        for qa, qb, va, vb, opp in (
            (q0, q1, v0, v1, v2),
            (q1, q2, v1, v2, v0),
            (q2, q0, v2, v0, v1),
        ):
            directed_edges[(qa, qb)] = directed_edges.get((qa, qb), 0) + 1
            undirected = (qa, qb) if qa < qb else (qb, qa)
            edge_faces[undirected].append((idx, n, va, opp))

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    min_z, max_z = min(zs), max(zs)
    width = round(max_x - min_x, 3)
    depth = round(max_y - min_y, 3)
    height = round(max_z - min_z, 3)
    volume_cm3 = round(abs(signed_vol_6) / 6000.0, 4)
    area_cm2 = round(total_area / 100.0, 4)

    # Watertightness: every half-edge (a, b) must have a matching reverse half-edge (b, a)
    open_edges = sum(
        cnt
        for (qa, qb), cnt in directed_edges.items()
        if directed_edges.get((qb, qa), 0) != cnt
    )
    is_watertight = open_edges == 0 and len(tris) >= 4

    # Downward overhang area ratio (> 45 deg overhang above build plate min_z)
    overhang_area = 0.0
    non_bottom_area = 0.0
    cos45 = math.cos(math.radians(45.0))
    for v0, v1, v2, n in tris:
        c = _cross(_sub(v1, v0), _sub(v2, v0))
        area = 0.5 * math.sqrt(_dot(c, c))
        cz = (v0[2] + v1[2] + v2[2]) / 3.0
        if cz <= min_z + 0.15 and n[2] < -0.95:
            continue
        non_bottom_area += area
        if n[2] < -cos45:
            overhang_area += area
    overhang_ratio = round(overhang_area / non_bottom_area, 4) if non_bottom_area > 1e-6 else 0.0

    # Detect sharp concave vertical edges (3-axis CNC unmachinable sharp internal corners)
    sharp_internal_vertical = 0
    for (qa, qb), faces in edge_faces.items():
        if len(faces) != 2:
            continue
        # Edge must be predominantly vertical (dz dominates dx, dy)
        edx = abs(qb[0] - qa[0])
        edy = abs(qb[1] - qa[1])
        edz = abs(qb[2] - qa[2])
        if edz < 5000 or edz < 3 * max(edx, edy, 1):  # >= 0.5mm tall vertical edge
            continue
        (_, n1, va1, opp1), (_, n2, _va2, opp2) = faces
        # Both adjacent faces roughly vertical (walls)
        if abs(n1[2]) > 0.25 or abs(n2[2]) > 0.25:
            continue
        cos_ang = max(-1.0, min(1.0, _dot(n1, n2)))
        if cos_ang > 0.70:  # Coplanar or gentle curve (< ~45 deg turn) -> machinable fillet
            continue
        # Concave check: opposite vertex of face 2 lies in positive normal half-space of face 1
        vec_to_opp2 = _sub(opp2, va1)
        if _dot(vec_to_opp2, n1) > 1e-3:
            sharp_internal_vertical += 1

    # Estimate local wall thickness via inward ray-casting from sampled triangles
    step = max(1, len(tris) // 300)
    wall_hits: list[float] = []
    max_dim = max(width, depth, height, 1.0)
    for idx in range(0, len(tris), step):
        v0, v1, v2, n = tris[idx]
        if n == (0.0, 0.0, 0.0):
            continue
        cx = (v0[0] + v1[0] + v2[0]) / 3.0
        cy = (v0[1] + v1[1] + v2[1]) / 3.0
        cz = (v0[2] + v1[2] + v2[2]) / 3.0
        # Offset slightly inward to avoid self-intersection
        orig = (cx - n[0] * 1e-3, cy - n[1] * 1e-3, cz - n[2] * 1e-3)
        ray_dir = (-n[0], -n[1], -n[2])

        best_t = float("inf")
        for j, (tv0, tv1, tv2, tn) in enumerate(tris):
            if j == idx:
                continue
            # Opposite-facing wall surface has dot(tn, n) < -0.5
            if _dot(tn, n) > -0.5:
                continue
            # Quick slab rejection for axis-aligned rays
            bx0, bx1, by0, by1, bz0, bz1 = tri_bboxes[j]
            if abs(ray_dir[0]) < 1e-6 and not (bx0 - 1e-4 <= orig[0] <= bx1 + 1e-4):
                continue
            if abs(ray_dir[1]) < 1e-6 and not (by0 - 1e-4 <= orig[1] <= by1 + 1e-4):
                continue
            if abs(ray_dir[2]) < 1e-6 and not (bz0 - 1e-4 <= orig[2] <= bz1 + 1e-4):
                continue
            t = _ray_triangle_intersect(orig, ray_dir, tv0, tv1, tv2)
            if t is not None and 0.02 < t < best_t:
                best_t = t
        if best_t < max_dim * 0.99:
            wall_hits.append(best_t + 1e-3)

    min_wall = round(min(wall_hits), 3) if wall_hits else None

    dims = MechanicalDimensionsMM(
        width_mm=width,
        depth_mm=depth,
        height_mm=height,
        volume_cm3=volume_cm3,
        surface_area_cm2=area_cm2,
    )
    metrics = MechanicalMetrics(
        format=fmt,  # type: ignore[arg-type]
        triangle_count=len(tris),
        is_watertight=is_watertight,
        open_boundary_edges=open_edges,
        min_wall_thickness_mm=min_wall,
        sharp_internal_vertical_edges=sharp_internal_vertical,
        overhang_area_ratio=overhang_ratio,
        freecad_used=False,
    )
    return dims, metrics


_STEP_PT_RE = re.compile(
    r"CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*\(\s*([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*,\s*"
    r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*,\s*"
    r"([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*\)\s*\)",
    re.IGNORECASE,
)
_STEP_CYL_RE = re.compile(
    r"(?:CYLINDRICAL_SURFACE|CIRCLE)\s*\(\s*'[^']*'\s*,\s*#\d+\s*,\s*([+-]?[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)\s*\)",
    re.IGNORECASE,
)


def _analyze_step_pure_python(step_path: Path) -> tuple[MechanicalDimensionsMM, MechanicalMetrics]:
    """Pure-Python ISO-10303-21 STEP B-Rep geometry extractor (AABB + cylinder/fillet radii)."""
    text = step_path.read_text(encoding="utf-8", errors="replace")
    if "ISO-10303-21" not in text.upper() and "CARTESIAN_POINT" not in text.upper():
        raise ValueError(f"Not a valid ISO-10303-21 STEP file: {step_path}")

    # Detect SI meter vs millimeter scale
    scale = 1000.0 if ("SI_UNIT($,.METRE.)" in text.upper() and ".MILLI." not in text.upper()) else 1.0

    pts = [
        (float(m.group(1)) * scale, float(m.group(2)) * scale, float(m.group(3)) * scale)
        for m in _STEP_PT_RE.finditer(text)
    ]
    if not pts:
        raise ValueError(f"No CARTESIAN_POINT entities found in STEP file: {step_path}")

    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    zs = [p[2] for p in pts]
    dims = MechanicalDimensionsMM(
        width_mm=round(max(xs) - min(xs), 3),
        depth_mm=round(max(ys) - min(ys), 3),
        height_mm=round(max(zs) - min(zs), 3),
        volume_cm3=None,
        surface_area_cm2=None,
    )

    radii = [
        float(m.group(1)) * scale
        for m in _STEP_CYL_RE.finditer(text)
        if float(m.group(1)) * scale > 0.01
    ]
    min_radius = round(min(radii), 4) if radii else None

    metrics = MechanicalMetrics(
        format="step",
        triangle_count=0,
        is_watertight=None,
        open_boundary_edges=0,
        min_wall_thickness_mm=None,
        min_cylinder_radius_mm=min_radius,
        sharp_internal_vertical_edges=0,
        overhang_area_ratio=None,
        freecad_used=False,
    )
    return dims, metrics


def validate_mechanical_dfm(
    model_path: str | Path,
    process_profile: str = "cnc_aluminum_6061",
    pcb_path: str | Path | None = None,
) -> MechanicalDFMReport:
    """Validate an STL or STEP mechanical part/enclosure against CNC or 3D printing DFM rules."""
    src = Path(model_path).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Mechanical CAD file not found: {src}")

    key = process_profile.strip().lower()
    if key not in MECHANICAL_PROFILES:
        valid = ", ".join(sorted(MECHANICAL_PROFILES))
        raise ValueError(f"Unknown process_profile '{process_profile}'. Supported: {valid}")
    spec = MECHANICAL_PROFILES[key]

    ext = src.suffix.lower()
    notes: list[str] = []

    if ext == ".stl":
        fmt, tris = parse_stl(src)
        dims, metrics = _analyze_mesh(fmt, tris)
    elif ext in {".step", ".stp"}:
        # Try headless FreeCADCmd B-Rep tessellation first if available; fallback to pure-Python STEP parser
        fc_cmd = find_freecad_cmd()
        step_dims, step_metrics = _analyze_step_pure_python(src)
        if fc_cmd is not None:
            with tempfile.TemporaryDirectory(prefix="hw_dfm_step_") as tmp_str:
                stl_tmp = Path(tmp_str) / "part.stl"
                if _tessellate_step_with_freecad(src, stl_tmp, fc_cmd):
                    _, tris = parse_stl(stl_tmp)
                    dims, metrics = _analyze_mesh("step", tris)
                    metrics.min_cylinder_radius_mm = step_metrics.min_cylinder_radius_mm
                    metrics.freecad_used = True
                    notes.append(f"Tessellated STEP B-Rep via headless FreeCADCmd ({fc_cmd.name}).")
                else:
                    dims, metrics = step_dims, step_metrics
                    notes.append("FreeCADCmd tessellation failed; evaluated STEP B-Rep entities directly in pure Python.")
        else:
            dims, metrics = step_dims, step_metrics
            notes.append(
                "Evaluated ISO-10303-21 STEP B-Rep entities directly (install FreeCADCmd for full mesh wall-thickness raycasting on STEP files)."
            )
    else:
        raise ValueError(f"Unsupported CAD format '{ext}'. Supported: .stl, .step, .stp")

    violations: list[MechanicalViolation] = []

    # 1. Mesh watertightness / manifold check
    if metrics.is_watertight is False:
        violations.append(
            MechanicalViolation(
                id="PENDING",
                severity="BLOCKER",
                category="non_manifold_mesh",
                measured_mm=float(metrics.open_boundary_edges),
                required_mm=0.0,
                issue=f"STL mesh is not watertight ({metrics.open_boundary_edges} open/non-manifold boundary edges).",
                fix_instruction="Repair open holes, flipped normals, or non-manifold edges so the solid forms a closed watertight shell before CAM/slicing.",
                cost_impact="Non-manifold meshes cannot be sliced or toolpath-generated.",
            )
        )

    # 2. Minimum wall thickness check
    if metrics.min_wall_thickness_mm is not None:
        if metrics.min_wall_thickness_mm < spec.min_wall_mm:
            violations.append(
                MechanicalViolation(
                    id="PENDING",
                    severity="BLOCKER",
                    category="thin_wall",
                    measured_mm=metrics.min_wall_thickness_mm,
                    required_mm=spec.min_wall_mm,
                    issue=(
                        f"Minimum wall thickness {metrics.min_wall_thickness_mm:.2f}mm is below "
                        f"{spec.profile_id} hard minimum {spec.min_wall_mm:.2f}mm."
                    ),
                    fix_instruction=(
                        f"Thicken thin walls from {metrics.min_wall_thickness_mm:.2f}mm to >= "
                        f"{spec.recommended_wall_mm:.2f}mm (hard minimum {spec.min_wall_mm:.2f}mm) "
                        f"to prevent warping, chatter, or fracture during {spec.display_name}."
                    ),
                    cost_impact="Walls thinner than spec cause scrap risk or require slow micro-step machining (+$30+).",
                )
            )
        elif metrics.min_wall_thickness_mm < spec.recommended_wall_mm:
            violations.append(
                MechanicalViolation(
                    id="PENDING",
                    severity="WARNING",
                    category="thin_wall_margin",
                    measured_mm=metrics.min_wall_thickness_mm,
                    required_mm=spec.recommended_wall_mm,
                    issue=(
                        f"Wall thickness {metrics.min_wall_thickness_mm:.2f}mm is manufacturable "
                        f"(>= {spec.min_wall_mm:.2f}mm) but below recommended {spec.recommended_wall_mm:.2f}mm."
                    ),
                    fix_instruction=(
                        f"Increase wall thickness to >= {spec.recommended_wall_mm:.2f}mm where enclosure space allows for rigidity."
                    ),
                    cost_impact=None,
                )
            )

    # 3. CNC unmachinable sharp internal vertical corners
    if spec.process_type == "cnc" and metrics.sharp_internal_vertical_edges > 0:
        violations.append(
            MechanicalViolation(
                id="PENDING",
                severity="BLOCKER",
                category="sharp_internal_corner",
                measured_mm=0.0,
                required_mm=spec.min_internal_radius_mm,
                issue=(
                    f"Detected {metrics.sharp_internal_vertical_edges} sharp concave internal vertical corner(s) "
                    "that a cylindrical 3-axis CNC endmill cannot cut."
                ),
                fix_instruction=(
                    f"Add internal vertical corner fillets with radius >= {spec.min_internal_radius_mm:.1f}mm "
                    "(or >= 1/3 of pocket depth, or dogbone reliefs) to all internal vertical pocket corners."
                ),
                cost_impact="Sharp internal corners require costly EDM/broaching (+$80+) unless filleted for rotary endmills.",
            )
        )

    # 4. Small internal cylinder/fillet radius (STEP B-Rep)
    if metrics.min_cylinder_radius_mm is not None and metrics.min_cylinder_radius_mm < spec.min_internal_radius_mm:
        violations.append(
            MechanicalViolation(
                id="PENDING",
                severity="BLOCKER" if spec.process_type == "cnc" else "WARNING",
                category="small_internal_radius",
                measured_mm=metrics.min_cylinder_radius_mm,
                required_mm=spec.min_internal_radius_mm,
                issue=(
                    f"Minimum cylindrical/fillet radius {metrics.min_cylinder_radius_mm:.2f}mm is smaller than "
                    f"{spec.profile_id} minimum {spec.min_internal_radius_mm:.2f}mm."
                ),
                fix_instruction=(
                    f"Increase internal corner fillet or small hole radius from {metrics.min_cylinder_radius_mm:.2f}mm "
                    f"to >= {spec.min_internal_radius_mm:.2f}mm (diameter >= {spec.min_internal_radius_mm * 2:.1f}mm) "
                    "to allow standard rigid tooling."
                ),
                cost_impact="Micro-endmills (<2mm diameter) break easily and add CNC tooling surcharges.",
            )
        )

    # 5. Envelope / machine bed limit
    sorted_part = sorted((dims.width_mm, dims.depth_mm, dims.height_mm), reverse=True)
    sorted_env = sorted(spec.max_envelope_mm, reverse=True)
    if any(p > e for p, e in zip(sorted_part, sorted_env)):
        violations.append(
            MechanicalViolation(
                id="PENDING",
                severity="COST_SURCHARGE",
                category="oversize_envelope",
                measured_mm=sorted_part[0],
                required_mm=sorted_env[0],
                issue=(
                    f"Part envelope {dims.width_mm:.1f} x {dims.depth_mm:.1f} x {dims.height_mm:.1f}mm "
                    f"exceeds standard {spec.profile_id} bed/envelope {spec.max_envelope_mm}."
                ),
                fix_instruction="Split the enclosure into interlocking sub-parts or shrink outer dimensions within the standard machine envelope.",
                cost_impact="Large-format CNC/3D printer setup surcharge applies.",
            )
        )

    # 6. 3D Printing overhang support warning
    if (
        spec.max_overhang_ratio is not None
        and metrics.overhang_area_ratio is not None
        and metrics.overhang_area_ratio > spec.max_overhang_ratio
    ):
        violations.append(
            MechanicalViolation(
                id="PENDING",
                severity="WARNING",
                category="overhang_supports_required",
                measured_mm=round(metrics.overhang_area_ratio * 100.0, 1),
                required_mm=round(spec.max_overhang_ratio * 100.0, 1),
                issue=(
                    f"{metrics.overhang_area_ratio * 100:.1f}% of surface area exceeds 45-degree overhang "
                    f"(threshold {spec.max_overhang_ratio * 100:.0f}%)."
                ),
                fix_instruction="Add 45-degree chamfers under overhangs or re-orient the part flat on the build plate to minimize support marks.",
                cost_impact="Excessive support material increases post-processing time.",
            )
        )

    # 7. Cross-domain PCB-to-Enclosure interference check
    pcb_fit: PCBFitCheck | None = None
    if pcb_path is not None:
        pcb_geo = inspect_pcb(pcb_path)
        if pcb_geo.outline_bbox is not None:
            pw, ph = pcb_geo.width_mm, pcb_geo.height_mm
            pt = pcb_geo.board_thickness_mm or 1.6
            wall_deduction = (metrics.min_wall_thickness_mm or spec.recommended_wall_mm) * 2.0
            # Check enclosure footprint (two largest XY dims)
            enc_xy = sorted((dims.width_mm, dims.depth_mm), reverse=True)
            inner_a = max(0.0, round(enc_xy[0] - wall_deduction, 3))
            inner_b = max(0.0, round(enc_xy[1] - wall_deduction, 3))
            pcb_xy = sorted((pw, ph), reverse=True)
            clr_a = (inner_a - pcb_xy[0]) / 2.0
            clr_b = (inner_b - pcb_xy[1]) / 2.0
            min_side_clr = round(min(clr_a, clr_b), 3)
            fits = min_side_clr >= 0.0 and dims.height_mm >= pt + 2.0

            if not fits:
                fit_note = (
                    f"INTERFERENCE: PCB ({pw:.1f}x{ph:.1f}mm) does not fit inside estimated enclosure "
                    f"cavity ({inner_a:.1f}x{inner_b:.1f}mm)."
                )
                violations.append(
                    MechanicalViolation(
                        id="PENDING",
                        severity="BLOCKER",
                        category="pcb_enclosure_interference",
                        measured_mm=min_side_clr,
                        required_mm=0.50,
                        issue=fit_note,
                        fix_instruction=(
                            f"Expand enclosure interior cavity by at least {abs(min_side_clr) * 2 + 1.0:.2f}mm "
                            f"(outer >= {pcb_xy[0] + wall_deduction + 1.0:.1f} x {pcb_xy[1] + wall_deduction + 1.0:.1f}mm) "
                            "or shrink the PCB Edge.Cuts outline to leave >= 0.50mm clearance per side."
                        ),
                        cost_impact="Physical collision prevents board assembly into enclosure.",
                    )
                )
            elif min_side_clr < 0.50:
                fit_note = (
                    f"TIGHT FIT: PCB ({pw:.1f}x{ph:.1f}mm) fits inside cavity ({inner_a:.1f}x{inner_b:.1f}mm) "
                    f"with only {min_side_clr:.2f}mm per-side clearance (< 0.50mm recommended)."
                )
                violations.append(
                    MechanicalViolation(
                        id="PENDING",
                        severity="WARNING",
                        category="pcb_fit_tight_tolerance",
                        measured_mm=min_side_clr,
                        required_mm=0.50,
                        issue=fit_note,
                        fix_instruction="Increase interior enclosure clearance to >= 0.50mm per side to absorb PCB CNC routing (+/-0.2mm) and enclosure tolerances.",
                        cost_impact=None,
                    )
                )
            else:
                fit_note = (
                    f"PASS: PCB ({pw:.1f}x{ph:.1f}x{pt:.1f}mm) fits inside estimated cavity "
                    f"({inner_a:.1f}x{inner_b:.1f}mm) with {min_side_clr:.2f}mm clearance per side."
                )

            pcb_fit = PCBFitCheck(
                pcb_file=str(Path(pcb_path).resolve()),
                pcb_dimensions_mm=(pw, ph, pt),
                enclosure_outer_mm=(dims.width_mm, dims.depth_mm, dims.height_mm),
                estimated_interior_mm=(inner_a, inner_b),
                min_side_clearance_mm=min_side_clr,
                fits=fits,
                note=fit_note,
            )

    sev_order = {"BLOCKER": 0, "COST_SURCHARGE": 1, "WARNING": 2}
    violations.sort(key=lambda v: (sev_order[v.severity], v.category))
    numbered = [v.model_copy(update={"id": f"MECH-{i:03d}"}) for i, v in enumerate(violations, start=1)]

    blockers = sum(1 for v in numbered if v.severity == "BLOCKER")
    warnings = sum(1 for v in numbered if v.severity == "WARNING")
    surcharges = sum(1 for v in numbered if v.severity == "COST_SURCHARGE")

    est_price: float | None = None
    if dims.volume_cm3 is not None:
        est_price = round(spec.base_unit_usd + dims.volume_cm3 * spec.per_cm3_usd, 2)
    else:
        bbox_cm3 = (dims.width_mm * dims.depth_mm * dims.height_mm) / 1000.0
        est_price = round(spec.base_unit_usd + bbox_cm3 * spec.per_cm3_usd * 0.35, 2)

    notes.append(f"Evaluated against {spec.display_name} heuristic mechanical DFM limits.")

    return MechanicalDFMReport(
        status="PASSED" if blockers == 0 else "FAILED",
        model_file=str(src),
        process_profile=spec.profile_id,
        dimensions_mm=dims,
        metrics=metrics,
        pcb_fit_check=pcb_fit,
        summary=DFMSummary(
            BLOCKER=blockers,
            WARNING=warnings,
            COST_SURCHARGE=surcharges,
            total=len(numbered),
        ),
        violations=numbered,
        estimated_unit_price_usd=est_price,
        notes=notes,
    )
