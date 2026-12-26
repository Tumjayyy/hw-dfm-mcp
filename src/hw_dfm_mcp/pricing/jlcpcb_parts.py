"""JLCPCB Basic vs Extended SMT Parts Catalog & Feeder Surcharge Intelligence.

JLCPCB charges a $3.00 USD feeder-loading fee per unique Extended SMT component on
PCBA orders, while Basic library parts incur $0 feeder fees. This module classifies
BOM lines into `BASIC`, `EXTENDED`, or `UNKNOWN` and recommends drop-in JLCPCB Basic
LCSC (`Cxxxx`) replacements for common passives, LEDs, diodes, MOSFETs, and regulators.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal


EXTENDED_FEEDER_FEE_USD = 3.0

_LCSC_CODE_RE = re.compile(r"\b(C\d{4,})\b", re.IGNORECASE)
_PKG_RE = re.compile(r"(?:^|[^0-9])(0402|0603|0805|1206)(?:[^0-9]|$)")
_RES_VAL_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*([kKmMrRΩω]?)\s*(?:ohm|Ω|ω)?\s*$|^\s*(\d+)([rRkKmM])(\d+)\s*$"
)
_CAP_VAL_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*([pPnNuUµμmM])(?:[fF])?\s*$"
)


@dataclass(frozen=True)
class BasicPartEntry:
    lcsc: str
    description: str
    package: str


@dataclass(frozen=True)
class PartClassification:
    tier: Literal["BASIC", "EXTENDED", "UNKNOWN"]
    feeder_fee_usd: float
    suggested_basic_part: str | None = None


# Curated high-runner JLCPCB Basic SMT LCSC catalog (0402 / 0603 / 0805 passives & common actives)
_BASIC_RESISTORS: dict[tuple[str, str], BasicPartEntry] = {
    # 0402 1%
    ("0402", "0R"): BasicPartEntry("C17168", "0R 0402 Jumper", "0402"),
    ("0402", "22R"): BasicPartEntry("C25092", "22R 1% 0402 Resistor", "0402"),
    ("0402", "100R"): BasicPartEntry("C25077", "100R 1% 0402 Resistor", "0402"),
    ("0402", "330R"): BasicPartEntry("C25104", "330R 1% 0402 Resistor", "0402"),
    ("0402", "1k"): BasicPartEntry("C11702", "1k 1% 0402 Resistor", "0402"),
    ("0402", "2.2k"): BasicPartEntry("C25879", "2.2k 1% 0402 Resistor", "0402"),
    ("0402", "4.7k"): BasicPartEntry("C25900", "4.7k 1% 0402 Resistor", "0402"),
    ("0402", "5.1k"): BasicPartEntry("C25905", "5.1k 1% 0402 Resistor (USB-C CC)", "0402"),
    ("0402", "10k"): BasicPartEntry("C25744", "10k 1% 0402 Resistor", "0402"),
    ("0402", "47k"): BasicPartEntry("C25792", "47k 1% 0402 Resistor", "0402"),
    ("0402", "100k"): BasicPartEntry("C25741", "100k 1% 0402 Resistor", "0402"),
    # 0603 1%
    ("0603", "0R"): BasicPartEntry("C21189", "0R 0603 Jumper", "0603"),
    ("0603", "22R"): BasicPartEntry("C23345", "22R 1% 0603 Resistor", "0603"),
    ("0603", "100R"): BasicPartEntry("C22775", "100R 1% 0603 Resistor", "0603"),
    ("0603", "330R"): BasicPartEntry("C23138", "330R 1% 0603 Resistor", "0603"),
    ("0603", "1k"): BasicPartEntry("C21190", "1k 1% 0603 Resistor", "0603"),
    ("0603", "2.2k"): BasicPartEntry("C4190", "2.2k 1% 0603 Resistor", "0603"),
    ("0603", "4.7k"): BasicPartEntry("C23162", "4.7k 1% 0603 Resistor", "0603"),
    ("0603", "5.1k"): BasicPartEntry("C23186", "5.1k 1% 0603 Resistor (USB-C CC)", "0603"),
    ("0603", "10k"): BasicPartEntry("C25804", "10k 1% 0603 Resistor", "0603"),
    ("0603", "47k"): BasicPartEntry("C25819", "47k 1% 0603 Resistor", "0603"),
    ("0603", "100k"): BasicPartEntry("C25803", "100k 1% 0603 Resistor", "0603"),
    ("0603", "1M"): BasicPartEntry("C22935", "1M 1% 0603 Resistor", "0603"),
    # 0805 1%
    ("0805", "0R"): BasicPartEntry("C17477", "0R 0805 Jumper", "0805"),
    ("0805", "1k"): BasicPartEntry("C17513", "1k 1% 0805 Resistor", "0805"),
    ("0805", "4.7k"): BasicPartEntry("C17673", "4.7k 1% 0805 Resistor", "0805"),
    ("0805", "10k"): BasicPartEntry("C17414", "10k 1% 0805 Resistor", "0805"),
    ("0805", "100k"): BasicPartEntry("C149504", "100k 1% 0805 Resistor", "0805"),
}

_BASIC_CAPACITORS: dict[tuple[str, str], BasicPartEntry] = {
    # 0402 MLCC
    ("0402", "18pF"): BasicPartEntry("C1552", "18pF 50V C0G 0402 MLCC", "0402"),
    ("0402", "22pF"): BasicPartEntry("C1555", "22pF 50V C0G 0402 MLCC", "0402"),
    ("0402", "100nF"): BasicPartEntry("C1525", "100nF 16V X7R 0402 MLCC", "0402"),
    ("0402", "1uF"): BasicPartEntry("C52923", "1uF 16V X5R 0402 MLCC", "0402"),
    ("0402", "4.7uF"): BasicPartEntry("C23733", "4.7uF 10V X5R 0402 MLCC", "0402"),
    ("0402", "10uF"): BasicPartEntry("C15525", "10uF 6.3V X5R 0402 MLCC", "0402"),
    # 0603 MLCC
    ("0603", "22pF"): BasicPartEntry("C1653", "22pF 50V C0G 0603 MLCC", "0603"),
    ("0603", "100pF"): BasicPartEntry("C14858", "100pF 50V C0G 0603 MLCC", "0603"),
    ("0603", "1nF"): BasicPartEntry("C1588", "1nF 50V X7R 0603 MLCC", "0603"),
    ("0603", "10nF"): BasicPartEntry("C57112", "10nF 50V X7R 0603 MLCC", "0603"),
    ("0603", "100nF"): BasicPartEntry("C14663", "100nF 50V X7R 0603 MLCC", "0603"),
    ("0603", "1uF"): BasicPartEntry("C15849", "1uF 25V X5R 0603 MLCC", "0603"),
    ("0603", "4.7uF"): BasicPartEntry("C19666", "4.7uF 16V X5R 0603 MLCC", "0603"),
    ("0603", "10uF"): BasicPartEntry("C19702", "10uF 16V X5R 0603 MLCC", "0603"),
    # 0805 MLCC
    ("0805", "100nF"): BasicPartEntry("C49678", "100nF 50V X7R 0805 MLCC", "0805"),
    ("0805", "1uF"): BasicPartEntry("C28323", "1uF 50V X7R 0805 MLCC", "0805"),
    ("0805", "10uF"): BasicPartEntry("C15850", "10uF 25V X5R 0805 MLCC", "0805"),
    ("0805", "22uF"): BasicPartEntry("C45783", "22uF 16V X5R 0805 MLCC", "0805"),
}

_BASIC_ACTIVES: list[tuple[re.Pattern[str], BasicPartEntry]] = [
    (re.compile(r"ams1117[-_ ]?3\.?3", re.IGNORECASE), BasicPartEntry("C6186", "AMS1117-3.3 SOT-223 3.3V LDO", "SOT-223")),
    (re.compile(r"ao3400", re.IGNORECASE), BasicPartEntry("C20917", "AO3400A SOT-23 N-MOSFET", "SOT-23")),
    (re.compile(r"ao3401", re.IGNORECASE), BasicPartEntry("C15127", "AO3401A SOT-23 P-MOSFET", "SOT-23")),
    (re.compile(r"2n7002", re.IGNORECASE), BasicPartEntry("C8545", "2N7002 SOT-23 N-MOSFET", "SOT-23")),
    (re.compile(r"1n4148", re.IGNORECASE), BasicPartEntry("C81598", "1N4148WS SOD-323 Switching Diode", "SOD-323")),
    (re.compile(r"\bss14\b", re.IGNORECASE), BasicPartEntry("C8598", "SS14 SMA 1A 40V Schottky Diode", "SMA")),
    (re.compile(r"\bss34\b", re.IGNORECASE), BasicPartEntry("C22452", "SS34 SMA 3A 40V Schottky Diode", "SMA")),
    (re.compile(r"\bb5819", re.IGNORECASE), BasicPartEntry("C8598", "B5819W / SS14 Schottky Diode", "SOD-123")),
    (re.compile(r"\bch340c\b", re.IGNORECASE), BasicPartEntry("C84681", "CH340C SOP-16 USB-to-UART", "SOP-16")),
    (re.compile(r"\bs8050\b", re.IGNORECASE), BasicPartEntry("C2146", "S8050 SOT-23 NPN Transistor", "SOT-23")),
    (re.compile(r"\bs8550\b", re.IGNORECASE), BasicPartEntry("C2145", "S8550 SOT-23 PNP Transistor", "SOT-23")),
    (re.compile(r"\b(led|red)\b", re.IGNORECASE), BasicPartEntry("C2286", "0603 Red LED", "0603")),
]

# Build reverse index of every known JLCPCB Basic LCSC code
JLCPCB_BASIC_BY_LCSC: dict[str, BasicPartEntry] = {
    entry.lcsc: entry
    for entry in (
        list(_BASIC_RESISTORS.values())
        + list(_BASIC_CAPACITORS.values())
        + [e for _, e in _BASIC_ACTIVES]
        + [
            BasicPartEntry("C72043", "0603 Green LED", "0603"),
            BasicPartEntry("C72041", "0603 Blue LED", "0603"),
            BasicPartEntry("C2290", "0603 White LED", "0603"),
            BasicPartEntry("C347222", "ME6211C33M5G SOT-23-5 3.3V LDO", "SOT-23-5"),
            BasicPartEntry("C13738", "8MHz 3225 SMD Crystal", "3225"),
            BasicPartEntry("C9002", "32.768kHz SMD Crystal", "3215"),
            BasicPartEntry("C318884", "TS-1187A SMD Tactile Switch", "SMD"),
        ]
    )
}


def _normalize_resistor_value(value: str) -> str | None:
    m = _RES_VAL_RE.match(value.strip())
    if not m:
        return None
    if m.group(1) is not None:
        num = float(m.group(1))
        unit = (m.group(2) or "R").upper()
    else:
        num = float(f"{m.group(3)}.{m.group(5)}")
        unit = m.group(4).upper()
    if unit in {"", "R", "Ω", "ω"}:
        ohms = num
    elif unit == "K":
        ohms = num * 1_000.0
    elif unit == "M":
        ohms = num * 1_000_000.0
    else:
        return None

    if ohms == 0:
        return "0R"
    if ohms >= 1_000_000:
        v = ohms / 1_000_000.0
        return f"{v:g}M"
    if ohms >= 1_000:
        v = ohms / 1_000.0
        return f"{v:g}k"
    return f"{ohms:g}R"


def _normalize_capacitor_value(value: str) -> str | None:
    m = _CAP_VAL_RE.match(value.strip())
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2).lower()
    if unit == "p":
        pf = num
    elif unit == "n":
        pf = num * 1_000.0
    elif unit in {"u", "µ", "μ"}:
        pf = num * 1_000_000.0
    elif unit == "m":
        pf = num * 1_000_000_000.0
    else:
        return None

    if pf >= 1_000_000.0:
        return f"{pf / 1_000_000.0:g}uF"
    if pf >= 1_000.0:
        return f"{pf / 1_000.0:g}nF"
    return f"{pf:g}pF"


def _match_basic_by_value_and_footprint(
    comment: str,
    footprint: str,
    designators: list[str],
) -> BasicPartEntry | None:
    fp_lower = footprint.lower()
    pkg_m = _PKG_RE.search(footprint)
    pkg = pkg_m.group(1) if pkg_m else None
    ref_prefix = re.sub(r"\d+$", "", designators[0]).upper() if designators else ""

    # 1. Resistors
    if pkg and (ref_prefix == "R" or "resistor" in fp_lower or "r_" in fp_lower):
        norm_r = _normalize_resistor_value(comment)
        if norm_r and (pkg, norm_r) in _BASIC_RESISTORS:
            return _BASIC_RESISTORS[(pkg, norm_r)]

    # 2. Capacitors
    if pkg and (ref_prefix == "C" or "capacitor" in fp_lower or "c_" in fp_lower):
        norm_c = _normalize_capacitor_value(comment)
        if norm_c and (pkg, norm_c) in _BASIC_CAPACITORS:
            return _BASIC_CAPACITORS[(pkg, norm_c)]

    # 3. Common Basic active/discrete parts (skip generic LED match unless LED footprint/ref)
    for pattern, entry in _BASIC_ACTIVES:
        if entry.lcsc == "C2286":
            if not (ref_prefix in {"D", "LED"} and "led" in (fp_lower + " " + comment.lower()) and pkg == "0603"):
                continue
        if pattern.search(comment):
            return entry

    return None


def classify_jlcpcb_part(
    *,
    part_number: str | None,
    comment: str,
    footprint: str,
    designators: list[str],
    mount_type: str,
) -> PartClassification:
    """Classify a consolidated BOM line into JLCPCB BASIC ($0) vs EXTENDED ($3) feeder tier."""
    if mount_type in {"through_hole", "virtual"}:
        return PartClassification(tier="UNKNOWN", feeder_fee_usd=0.0, suggested_basic_part=None)

    lcsc_match = _LCSC_CODE_RE.search(part_number) if part_number else None
    basic_equiv = _match_basic_by_value_and_footprint(comment, footprint, designators)

    if lcsc_match:
        code = lcsc_match.group(1).upper()
        if code in JLCPCB_BASIC_BY_LCSC:
            return PartClassification(tier="BASIC", feeder_fee_usd=0.0, suggested_basic_part=None)
        suggestion = (
            f"{basic_equiv.lcsc} ({basic_equiv.description} — JLCPCB Basic, saves $3.00 feeder fee)"
            if basic_equiv
            else None
        )
        return PartClassification(
            tier="EXTENDED",
            feeder_fee_usd=EXTENDED_FEEDER_FEE_USD,
            suggested_basic_part=suggestion,
        )

    # No explicit LCSC code embedded: infer from standard Basic value+package catalog
    if basic_equiv is not None:
        return PartClassification(
            tier="BASIC",
            feeder_fee_usd=0.0,
            suggested_basic_part=f"{basic_equiv.lcsc} ({basic_equiv.description} — JLCPCB Basic, $0 feeder fee)",
        )

    # Unmatched SMD IC / connector / specialty component typically incurs Extended feeder fee
    return PartClassification(
        tier="EXTENDED",
        feeder_fee_usd=EXTENDED_FEEDER_FEE_USD,
        suggested_basic_part=None,
    )
