"""Headless KiCad CLI discovery, non-destructive DRU injection, and DRC execution."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from hw_dfm_mcp.pricing.rules_estimator import resolve_dru_path


class KiCadNotFoundError(FileNotFoundError):
    """Raised when the kicad-cli binary cannot be located on the host."""


class KiCadExecutionError(RuntimeError):
    """Raised when kicad-cli fails to execute or does not emit a valid DRC JSON report."""


@dataclass(frozen=True)
class KiCadDRCRunResult:
    """Raw structured output from a single isolated headless kicad-cli DRC execution."""

    raw_report: dict[str, Any]
    kicad_version: str
    factory_profile: str
    dru_path: Path
    pcb_path: Path


def _version_sort_key(path: Path) -> tuple[int, ...]:
    """Extract numeric version segments from an install path so newest KiCad wins."""
    nums = [int(m) for m in re.findall(r"\d+", str(path))]
    return tuple(nums) if nums else (0,)


def find_kicad_cli(explicit_path: str | Path | None = None) -> Path:
    """Locate the kicad-cli executable across PATH and standard OS installation paths."""
    candidates: list[Path] = []

    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p
        raise KiCadNotFoundError(f"Explicit kicad-cli path does not exist: {p}")

    env_override = os.environ.get("KICAD_CLI_PATH")
    if env_override:
        p = Path(env_override)
        if p.is_file():
            return p

    for cmd_name in ("kicad-cli", "kicad-cli.exe"):
        found = shutil.which(cmd_name)
        if found:
            return Path(found)

    # Windows standard global and per-user (winget) install paths
    local_app_data = os.environ.get("LOCALAPPDATA")
    win_roots: list[Path] = [
        Path(r"C:\Program Files\KiCad"),
        Path(r"C:\Program Files (x86)\KiCad"),
    ]
    if local_app_data:
        win_roots.insert(0, Path(local_app_data) / "Programs" / "KiCad")

    for root in win_roots:
        if root.is_dir():
            for match in root.glob("*/bin/kicad-cli.exe"):
                if match.is_file():
                    candidates.append(match)
            direct = root / "bin" / "kicad-cli.exe"
            if direct.is_file():
                candidates.append(direct)

    # macOS & Linux standard paths
    unix_paths = [
        Path("/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"),
        Path("/usr/bin/kicad-cli"),
        Path("/usr/local/bin/kicad-cli"),
    ]
    for up in unix_paths:
        if up.is_file():
            candidates.append(up)

    if candidates:
        candidates.sort(key=_version_sort_key, reverse=True)
        return candidates[0]

    raise KiCadNotFoundError(
        "Could not locate 'kicad-cli' on PATH or in standard KiCad installation directories. "
        "Install KiCad 8/9/10+ or set the KICAD_CLI_PATH environment variable."
    )


def get_kicad_version(kicad_cli: str | Path | None = None, timeout_s: float = 30.0) -> str:
    """Return the installed kicad-cli version string (e.g. '10.0.9')."""
    cli_path = find_kicad_cli(kicad_cli)
    # Run inside a temporary directory so KiCad never creates user-doc folders in caller CWD
    with tempfile.TemporaryDirectory(prefix="hw_dfm_ver_") as tmp_dir:
        proc = subprocess.run(
            [str(cli_path), "--version"],
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    if proc.returncode != 0:
        raise KiCadExecutionError(
            f"kicad-cli --version failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    # Extract the semantic version token from stdout (ignoring any wxWidgets log lines)
    for line in reversed(proc.stdout.splitlines()):
        stripped = line.strip()
        if re.match(r"^\d+\.\d+(\.\d+)?([\-+].*)?$", stripped):
            return stripped
    # Fallback to last non-empty stdout line
    non_empty = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return non_empty[-1] if non_empty else "unknown"


@lru_cache(maxsize=32)
def supports_cli_flag(
    cli_path: str | Path,
    subcommands: tuple[str, ...],
    flag: str,
) -> bool:
    """Detect whether the installed kicad-cli version supports a given optional CLI flag."""
    with tempfile.TemporaryDirectory(prefix="hw_dfm_help_") as tmp_dir:
        proc = subprocess.run(
            [str(cli_path), *subcommands, "--help"],
            cwd=tmp_dir,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    combined = f"{proc.stdout}\n{proc.stderr}"
    return flag in combined


def run_kicad_drc(
    pcb_path: str | Path,
    factory_profile: str = "jlcpcb_4layer",
    *,
    kicad_cli: str | Path | None = None,
    refill_zones: bool = True,
    timeout_s: float = 120.0,
) -> KiCadDRCRunResult:
    """Execute headless KiCad DRC in an isolated temporary workspace with factory DRU injection.

    Non-destructive guarantee: the source .kicad_pcb and any adjacent user .kicad_dru
    files are never modified or overwritten.
    """
    src_pcb = Path(pcb_path).resolve()
    if not src_pcb.is_file():
        raise FileNotFoundError(f"PCB file not found: {src_pcb}")
    if src_pcb.suffix.lower() != ".kicad_pcb":
        raise ValueError(f"Expected a .kicad_pcb file, got: {src_pcb.name}")

    dru_src = resolve_dru_path(factory_profile)
    cli_path = find_kicad_cli(kicad_cli)

    with tempfile.TemporaryDirectory(prefix="hw_dfm_mcp_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        work_pcb = tmp_dir / src_pcb.name
        work_dru = tmp_dir / f"{src_pcb.stem}.kicad_dru"
        report_json = tmp_dir / "drc_report.json"

        # Copy PCB (and optional .kicad_pro project settings) into isolated temp dir
        shutil.copy2(src_pcb, work_pcb)
        src_pro = src_pcb.with_suffix(".kicad_pro")
        if src_pro.is_file():
            shutil.copy2(src_pro, tmp_dir / src_pro.name)

        # Inject factory capability rules as <board_stem>.kicad_dru
        shutil.copy2(dru_src, work_dru)

        # Verified flags against kicad-cli 10.0.9 (`kicad-cli pcb drc --help`)
        cmd = [
            str(cli_path),
            "pcb",
            "drc",
            "--format",
            "json",
            "--units",
            "mm",
            "--severity-all",
            "--all-track-errors",
        ]
        if refill_zones and supports_cli_flag(cli_path, ("pcb", "drc"), "--refill-zones"):
            cmd.append("--refill-zones")
        cmd.extend(["--output", str(report_json), str(work_pcb)])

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
                f"kicad-cli pcb drc failed (exit {proc.returncode}).\n"
                f"Command: {' '.join(cmd)}\n"
                f"Stdout: {proc.stdout.strip()}\n"
                f"Stderr: {proc.stderr.strip()}"
            )

        try:
            raw_report = json.loads(report_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise KiCadExecutionError(
                f"kicad-cli produced invalid JSON report: {exc}"
            ) from exc

    kicad_version = str(raw_report.get("kicad_version") or get_kicad_version(cli_path))
    return KiCadDRCRunResult(
        raw_report=raw_report,
        kicad_version=kicad_version,
        factory_profile=factory_profile,
        dru_path=dru_src,
        pcb_path=src_pcb,
    )
