"""Fetch real open-source .kicad_pcb projects from GitHub for local benchmarking.

Downloads 10 diverse open-source KiCad projects (2-layer & 4-layer) via archive zipballs
into `tests/real_world_corpus/` (git-ignored) and generates `MANIFEST.json`.

Usage:
    uv run --no-sync python scripts/fetch_real_world_corpus.py
"""

from __future__ import annotations

import io
import json
import urllib.request
import zipfile
from pathlib import Path

REPOS = [
    ("pms67/STM32F4-Reference-PCB", "stm32f4_reference"),
    ("tommy-gilligan/RP2040-minimal-design", "rp2040_minimal"),
    ("JHay0112/rp2040-dev-board", "rp2040_dev_board"),
    ("Breadstick-Innovations/22008-RP2040-Dev-Board", "rp2040_breadstick"),
    ("TobleMiner/ESP32-Devkit-Type-C", "esp32_devkit_typec"),
    ("nakul-biovaco/ESP32-Custom-PCB", "esp32_custom_4l"),
    ("OLIMEX/ESP32-P4-PC", "olimex_esp32_p4"),
    ("foostan/crkbd", "corne_keyboard"),
    ("petarivanov-msft/usb-c-eload", "usbc_eload"),
    ("kazinazmulhasan/STM32-USB-Buck-Converter", "stm32_usb_buck"),
]

OUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "real_world_corpus"
HEADERS = {"User-Agent": "hw-dfm-mcp-corpus-fetcher/0.1"}


def download_zip(repo: str, timeout: float = 45.0) -> bytes:
    url = f"https://github.com/{repo}/archive/HEAD.zip"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    manifest = []
    for repo, slug in REPOS:
        try:
            raw_zip = download_zip(repo)
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                candidates = [
                    info
                    for info in zf.infolist()
                    if not info.is_dir()
                    and info.filename.endswith(".kicad_pcb")
                    and "backup" not in info.filename.lower()
                    and "-backups" not in info.filename.lower()
                    and info.file_size < 12_000_000
                ]
                if not candidates:
                    print(f"[SKIP] {repo}: no .kicad_pcb found")
                    continue
                candidates.sort(key=lambda info: (info.filename.count("/"), -info.file_size))
                chosen = candidates[0]
                content = zf.read(chosen)
                chosen_dir = chosen.filename.rsplit("/", 1)[0] if "/" in chosen.filename else ""
                sibling_schs: list[tuple[str, bytes]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    parent = info.filename.rsplit("/", 1)[0] if "/" in info.filename else ""
                    if parent == chosen_dir and (
                        info.filename.endswith(".kicad_sch") or info.filename.endswith(".kicad_pro")
                    ):
                        sibling_schs.append((Path(info.filename).name, zf.read(info)))

            rel_in_repo = "/".join(chosen.filename.split("/")[1:])
            target_dir = OUT_DIR / slug
            target_dir.mkdir(parents=True, exist_ok=True)
            pcb_dst = target_dir / Path(rel_in_repo).name
            pcb_dst.write_bytes(content)

            root_sch_name: str | None = None
            for fname, fbytes in sibling_schs:
                (target_dir / fname).write_bytes(fbytes)
                if fname == f"{pcb_dst.stem}.kicad_sch":
                    root_sch_name = fname
            if root_sch_name is None:
                sch_only = sorted(fn for fn, _ in sibling_schs if fn.endswith(".kicad_sch"))
                if sch_only:
                    root_sch_name = sch_only[0]

            manifest.append(
                {
                    "slug": slug,
                    "repo": repo,
                    "source_path": rel_in_repo,
                    "local_file": str(pcb_dst.relative_to(OUT_DIR)),
                    "root_schematic": str((target_dir / root_sch_name).relative_to(OUT_DIR))
                    if root_sch_name
                    else None,
                    "size_bytes": len(content),
                }
            )
            sch_note = f" + {sum(1 for fn, _ in sibling_schs if fn.endswith('.kicad_sch'))} .kicad_sch" if sibling_schs else ""
            print(f"[OK] {slug:20s} <- {repo} ({rel_in_repo}, {len(content)/1024:.1f} KB{sch_note})")
        except Exception as exc:
            print(f"[ERR] {repo}: {exc}")

    (OUT_DIR / "MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\nDownloaded {len(manifest)} real-world .kicad_pcb projects to {OUT_DIR}")
    return 0 if manifest else 1


if __name__ == "__main__":
    raise SystemExit(main())
