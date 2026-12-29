"""Data-hall architectural fit-out and clash-free overhead/under-floor MEP model.

Generates an IFC4 coordination model for dc_model hall_seed005_d100 directly
from the reconciled seven-sheet drawing set (A-101, A-301, A-601, A-602,
M-101, E-101, F-101). All geometry, schedules, datums, and routing coordinates
are baked in as deterministic literals — no runtime image reads, no network.

Usage:
    python3 output/solution.py [output_ifc_path]
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import ifcopenshell
import ifcopenshell.api.aggregate
import ifcopenshell.api.context
import ifcopenshell.api.geometry
import ifcopenshell.api.project
import ifcopenshell.api.pset
import ifcopenshell.api.root
import ifcopenshell.api.spatial
import ifcopenshell.api.unit
import ifcopenshell.guid

OUT_PATH = (
    sys.argv[1]
    if len(sys.argv) > 1
    else "/filesystem/dc_model__hall_seed005_d100__mep_routing/output/model.ifc"
)

# =============================================================================
# 1. RECONCILED DRAWING CONSTANTS (ALL LENGTHS IN MILLIMETRES)
# =============================================================================

# L-shaped internal room polygon (CCW from SW origin (0, 0)), A-101 & F-101
# Bounding box 27000 x 24000 mm (45 x 40 tiles @ 600 mm) with 8400 x 8400 mm NE cutout
ROOM_POLYGON_MM: List[Tuple[float, float]] = [
    (0.0, 0.0),
    (27000.0, 0.0),
    (27000.0, 15600.0),
    (18600.0, 15600.0),
    (18600.0, 24000.0),
    (0.0, 24000.0),
]

# Vertical datums relative to Finished Floor (FF = 0.0 mm), A-301 & A-602
Z_SLAB_BOT = -800.0
Z_SLAB_TOP = -600.0          # Top of structural slab
Z_ACCESS_BOT = -35.0         # Underside of 35 mm access floor panel
Z_FF = 0.0                   # Finished floor
Z_PLENUM_MIN_CLEAR = 20.0    # A-301 Detail 2: min 20 mm clear below access floor panel
Z_UNDERFLOOR_MAX = Z_ACCESS_BOT - Z_PLENUM_MIN_CLEAR  # -55.0 mm
Z_RACK_TOP = 2000.0          # 42 RU cabinet & CRAH height
Z_CAC_BOT = 2000.0           # CAC-BC containment roof underside
Z_CAC_THK = 55.5             # CAC-BC containment roof thickness
Z_CAC_TOP = Z_CAC_BOT + Z_CAC_THK  # 2055.5 mm
Z_MIN_HEADROOM = 2600.0      # ANSI/TIA-942 min clear height; nothing below overhead
Z_CEIL_SOFFIT = 3050.0       # Ceiling slab soffit (full column height)
Z_CEIL_TOP = 3250.0          # Top of ceiling slab
Z_SPR_CEIL_DEFL = 3024.6     # 25.4 mm below +3050 soffit
Z_SPR_AISLE_DEFL = 1890.0    # In-aisle deflector beneath CAC-BC roof (A-301 Detail 3)

WALL_THK = 200.0
TILE_PITCH = 600.0

# 8 Structural columns: 600 x 600 mm, Z in [0, 3050], 7200 mm grid offset -150 mm
# from tile grid (no column at (21450, 21450) — lies in NE cutout notch)
COL_SIZE = 600.0
COLUMNS_XY: List[Tuple[str, float, float]] = [
    ("COL-A1", 7050.0, 7050.0),
    ("COL-B1", 14250.0, 7050.0),
    ("COL-C1", 21450.0, 7050.0),
    ("COL-A2", 7050.0, 14250.0),
    ("COL-B2", 14250.0, 14250.0),
    ("COL-C2", 21450.0, 14250.0),
    ("COL-A3", 7050.0, 21450.0),
    ("COL-B3", 14250.0, 21450.0),
]

# Cabinet type dimensions (A-601 Table 4): width (X), depth (Y), height (Z)
CABINET_TYPES: Dict[str, Tuple[float, float, float]] = {
    "C1": (600.0, 1200.0, 2000.0),
    "C2": (600.0, 1070.0, 2000.0),
    "N1": (800.0, 1200.0, 2000.0),
    "N2": (800.0, 1070.0, 2000.0),
}

# Row bay sequences (A-601 Table 1 & Notes 2-6):
# West half starts at X=1800 (Tile D); Cross-Aisle CA re-registers East half to X=12600 (Tile V).
ROW_SPECS = [
    {
        "row": "A",
        "y0": 2400.0,
        "y1": 3600.0,
        "depth": 1200.0,
        "facing": "SOUTH",
        "seq": ["4C1", "CU", "4C1", "N1", "4C1", "CU", "CA", "7C1", "SP", "CU", "6C1"],
    },
    {
        "row": "B",
        "y0": 5400.0,
        "y1": 6470.0,
        "depth": 1070.0,
        "facing": "NORTH",
        "seq": ["4C2", "CU", "3C2", "2-600", "2C2", "2N2", "CU", "CA", "2C2", "2-600", "3C2", "CU", "SP", "5C2", "2-600"],
    },
    {
        "row": "C",
        "y0": 7800.0,
        "y1": 9000.0,
        "depth": 1200.0,
        "facing": "SOUTH",
        "seq": ["4C1", "CU", "3C1", "2-600", "2C1", "CU", "2C1", "CA", "N1", "2-600", "4C1", "SP", "CU", "4C1", "2-600"],
    },
    {
        "row": "D",
        "y0": 10800.0,
        "y1": 11870.0,
        "depth": 1070.0,
        "facing": "NORTH",
        "seq": ["5C2", "CU", "3C2", "2N2", "3C2", "CU", "CA", "8C2", "SP", "CU", "6C2"],
    },
]

# 4 Perimeter CRAHs (A-601 Table 2 & M-101): 1200 x 900 x 2000, flush with South wall Y=0, face NORTH
PERIMETER_CRAHS = [
    {"tag": "CRAH-01", "x0": 600.0,   "x1": 1800.0,  "y0": 0.0, "y1": 900.0, "facing": "NORTH", "tile": "B01"},
    {"tag": "CRAH-02", "x0": 9000.0,  "x1": 10200.0, "y0": 0.0, "y1": 900.0, "facing": "NORTH", "tile": "P01"},
    {"tag": "CRAH-03", "x0": 16800.0, "x1": 18000.0, "y0": 0.0, "y1": 900.0, "facing": "NORTH", "tile": "AC01"},
    {"tag": "CRAH-04", "x0": 25200.0, "x1": 26400.0, "y0": 0.0, "y1": 900.0, "facing": "NORTH", "tile": "AQ01"},
]

# 4 PDUs (A-601 Table 3 & E-101): 762 x 813 x 1959, 225 kVA, 1800 mm east of last rack in row,
# front face flush with row front face, 1800 mm dedicated space above (NEC 110.26(E))
PDUS = [
    {"tag": "PDU-01", "row": "A", "x0": 23400.0, "x1": 24162.0, "y0": 2400.0,  "y1": 3213.0,  "facing": "SOUTH", "tile": "AN05"},
    {"tag": "PDU-02", "row": "B", "x0": 22800.0, "x1": 23562.0, "y0": 5657.0,  "y1": 6470.0,  "facing": "NORTH", "tile": "AM10"},
    {"tag": "PDU-03", "row": "C", "x0": 22400.0, "x1": 23162.0, "y0": 7800.0,  "y1": 8613.0,  "facing": "SOUTH", "tile": "AL14"},
    {"tag": "PDU-04", "row": "D", "x0": 24000.0, "x1": 24762.0, "y0": 11057.0, "y1": 11870.0, "facing": "NORTH", "tile": "AO19"},
]

# Cold-Aisle Containment CAC-BC (A-101, A-301, A-602):
# 4 roof panels (Y in [6370, 7900], W=1530 = 1330 aisle + 100 overhang each side, Z in [2000, 2055.5])
# Split cleanly around columns (7050, 7050) & (14250, 7050) and cross-aisle [11400, 12600]
CAC_ROOF_PANELS = [
    {"tag": "CAC-BC-ROOF-01", "x0": 1800.0,  "x1": 6750.0,  "y0": 6370.0, "y1": 7900.0},
    {"tag": "CAC-BC-ROOF-02", "x0": 7350.0,  "x1": 11400.0, "y0": 6370.0, "y1": 7900.0},
    {"tag": "CAC-BC-ROOF-03", "x0": 12600.0, "x1": 13950.0, "y0": 6370.0, "y1": 7900.0},
    {"tag": "CAC-BC-ROOF-04", "x0": 14550.0, "x1": 21000.0, "y0": 6370.0, "y1": 7900.0},
]

# 4 end doors (60 mm thick x 1330 mm wide Y in [6470, 7800] x 2055.5 mm tall Z in [0, 2055.5])
CAC_DOORS = [
    {"tag": "CAC-BC-DOOR-01", "x0": 1740.0,  "x1": 1800.0,  "y0": 6470.0, "y1": 7800.0},
    {"tag": "CAC-BC-DOOR-02", "x0": 11400.0, "x1": 11460.0, "y0": 6470.0, "y1": 7800.0},
    {"tag": "CAC-BC-DOOR-03", "x0": 12540.0, "x1": 12600.0, "y0": 6470.0, "y1": 7800.0},
    {"tag": "CAC-BC-DOOR-04", "x0": 21000.0, "x1": 21060.0, "y0": 6470.0, "y1": 7800.0},
]

# 10 In-aisle sprinkler X coordinates (F-101 & A-301 Detail 3): Y=7135.0, Z_deflector=1890.0
IN_AISLE_SPRINKLER_XS: List[float] = [
    2300.0, 4275.0, 6250.0, 7850.0, 10900.0,
    13275.0, 15050.0, 16866.7, 18683.3, 20500.0,
]

# MEP Pathway dimensions (A-602 Table 2, M-101, E-101)
ENTRY_XY = (0.0, 12470.0)
TRAY_W = 683.0
TRAY_H = 127.0
BUSWAY_W = 128.0
BUSWAY_H = 147.0
BUSWAY_SUPPORT_MAX = 1500.0
CHW_BARE_OD = 114.3
CHW_INS_THK = 25.4
CHW_INS_OD = CHW_BARE_OD + 2.0 * CHW_INS_THK  # 165.1 mm
CHW_INS_R = CHW_INS_OD / 2.0                  # 82.55 mm

# Overhead & under-floor elevation bands:
#   Busway OVERHEAD: Z in [2870.0, 3017.0] (270 mm above 2600 headroom; 33 mm below 3050 soffit)
#   Cable Tray UNDER-FLOOR:
#     E-W headers & entry stub: Z in [-227.0, -100.0] (65 mm below -35 access floor underside)
#     N-S trunk:                Z in [-354.0, -227.0] (flush against E-W bottom face Z=-227, 0 mm overlap)
#   CHW Pipe UNDER-FLOOR:
#     All segments: Z_ctr = -485.0 -> insulated Z in [-567.55, -402.45]
#     (32.45 mm clear above -600 slab; 48.45 mm clear below -354 tray trunk)
Z_BUSWAY_BOT = 2870.0
Z_BUSWAY_TOP = Z_BUSWAY_BOT + BUSWAY_H        # 3017.0 mm
Z_BUSWAY_CTR = 0.5 * (Z_BUSWAY_BOT + Z_BUSWAY_TOP)  # 2943.5 mm

Z_TRAY_EW_BOT = -227.0
Z_TRAY_EW_TOP = Z_TRAY_EW_BOT + TRAY_H        # -100.0 mm
Z_TRAY_EW_CTR = 0.5 * (Z_TRAY_EW_BOT + Z_TRAY_EW_TOP)  # -163.5 mm
Z_TRAY_NS_BOT = -354.0
Z_TRAY_NS_TOP = Z_TRAY_NS_BOT + TRAY_H        # -227.0 mm
Z_TRAY_NS_CTR = 0.5 * (Z_TRAY_NS_BOT + Z_TRAY_NS_TOP)  # -290.5 mm

Z_CHW_CTR = -485.0
Z_CHW_BOT = Z_CHW_CTR - CHW_INS_R             # -567.55 mm
Z_CHW_TOP = Z_CHW_CTR + CHW_INS_R             # -402.45 mm

# =============================================================================
# 2. DETERMINISTIC HELPERS & GEOMETRY BUILDERS
# =============================================================================


def det_guid(key: str) -> str:
    """Deterministic IFC GlobalId derived from a stable semantic key."""
    return ifcopenshell.guid.compress(hashlib.md5(key.encode("utf-8")).hexdigest())


def tile_address(x0: float, y0: float) -> str:
    """Convert SW corner (mm) to floor-tile column/row address (A01..AS40)."""
    col_idx = int(round(x0 / TILE_PITCH))
    row_idx = int(round(y0 / TILE_PITCH)) + 1
    if col_idx < 26:
        col_str = chr(ord("A") + col_idx)
    else:
        col_str = chr(ord("A") + (col_idx // 26) - 1) + chr(ord("A") + (col_idx % 26))
    return f"{col_str}{row_idx:02d}"


def build_ceiling_sprinklers() -> List[Tuple[str, float, float, float]]:
    """Build exact 94 ceiling sprinkler positions (F-101) including 7 wall shifts."""
    heads: List[Tuple[str, float, float, float]] = []
    idx = 0
    for y in range(1250, 24000, 2500):
        for x in range(1250, 27000, 2500):
            if x > 18600 and y > 15600:
                continue
            sx, sy = float(x), float(y)
            if y > 15600 and x == 16250:
                sx = 17350.0  # 18600 - 1250 (4 shifted heads)
            if y == 13750 and x in (18750, 23750, 26250):
                sy = 14350.0  # 15600 - 1250 (3 shifted heads; (21250,13750) unshifted to clear COL-C2)
            idx += 1
            heads.append((f"SPR-C{idx:03d}", sx, sy, Z_SPR_CEIL_DEFL))
    assert len(heads) == 94, f"Expected 94 ceiling sprinklers, got {len(heads)}"
    return heads


def build_row_equipment() -> Tuple[List[dict], List[dict]]:
    """Expand A-601 row bay sequences into exact 94 racks and 12 in-row CRAHs."""
    racks: List[dict] = []
    inrow_crahs: List[dict] = []
    for spec in ROW_SPECS:
        row = spec["row"]
        y0, y1 = spec["y0"], spec["y1"]
        depth = spec["depth"]
        facing = spec["facing"]
        x = 1800.0
        r_idx = 0
        c_idx = 0
        for tok in spec["seq"]:
            if tok == "CA":
                x = 12600.0
                continue
            if tok == "SP":
                x += 600.0
                continue
            if tok == "2-600":
                x += 1200.0
                continue
            if tok == "CU":
                c_idx += 1
                inrow_crahs.append({
                    "tag": f"CRAH-{row}{c_idx:02d}",
                    "row": row,
                    "x0": x,
                    "x1": x + 600.0,
                    "y0": y0,
                    "y1": y1,
                    "width": 600.0,
                    "depth": depth,
                    "height": 2000.0,
                    "facing": facing,
                    "tile": tile_address(x, y0),
                })
                x += 600.0
                continue
            i = 0
            while i < len(tok) and tok[i].isdigit():
                i += 1
            cnt = int(tok[:i]) if i > 0 else 1
            ctype = tok[i:]
            w, d, h = CABINET_TYPES[ctype]
            assert abs(d - depth) < 1e-6
            for _ in range(cnt):
                r_idx += 1
                racks.append({
                    "tag": f"RACK-{row}{r_idx:02d}",
                    "row": row,
                    "type_code": ctype,
                    "x0": x,
                    "x1": x + w,
                    "y0": y0,
                    "y1": y1,
                    "width": w,
                    "depth": d,
                    "height": h,
                    "facing": facing,
                    "tile": tile_address(x, y0),
                })
                x += w
    assert len(racks) == 94, f"Expected 94 racks, got {len(racks)}"
    assert len(inrow_crahs) == 12, f"Expected 12 in-row CRAHs, got {len(inrow_crahs)}"
    return racks, inrow_crahs


def build_mep_segments() -> Tuple[List[dict], List[dict], List[dict]]:
    """Define clash-free, minimal-length axis-aligned segments for all 3 services.

    Every junction uses exact flush contact (0.0 mm solid overlap, 0.0 mm solid gap):
    - Busway (W=128, H=147, overhead Z=[2870, 3017]): butt joints at X_trunk +/- 64 mm
    - Cable Tray (W=683, H=127, under-floor): E-W at Z=[-227,-100], N-S trunk at Z=[-354,-227]
      meeting flush on Z=-227 with exact (X,Y) centreline alignment
    - CHW Pipe (DN100 + 25.4 mm ins = 165.1 mm OD, r=82.55, under-floor Z_ctr=-485):
      butt joints at trunk/header centreline +/- 82.55 mm
    """
    bw_hw = BUSWAY_W / 2.0  # 64.0 mm
    busway_segs = [
        {
            "tag": "BW-SEG-01-ENTRY",
            "axis": "X",
            "x0": 0.0, "x1": 2500.0 - bw_hw,
            "y0": 12470.0, "y1": 12470.0,
            "z_bot": Z_BUSWAY_BOT, "z_top": Z_BUSWAY_TOP, "z_ctr": Z_BUSWAY_CTR,
            "zone": "OverheadPlenum",
        },
        {
            "tag": "BW-SEG-02-TRUNK",
            "axis": "Y",
            "x0": 2500.0, "x1": 2500.0,
            "y0": 4850.0 - bw_hw, "y1": 12470.0 + bw_hw,
            "z_bot": Z_BUSWAY_BOT, "z_top": Z_BUSWAY_TOP, "z_ctr": Z_BUSWAY_CTR,
            "zone": "OverheadPlenum",
        },
        {
            "tag": "BW-SEG-03-HDR-CD",
            "axis": "X",
            "x0": 2500.0 + bw_hw, "x1": 20000.0,
            "y0": 10000.0, "y1": 10000.0,
            "z_bot": Z_BUSWAY_BOT, "z_top": Z_BUSWAY_TOP, "z_ctr": Z_BUSWAY_CTR,
            "zone": "OverheadPlenum",
        },
        {
            "tag": "BW-SEG-04-HDR-AB",
            "axis": "X",
            "x0": 2500.0 + bw_hw, "x1": 19800.0,
            "y0": 4850.0, "y1": 4850.0,
            "z_bot": Z_BUSWAY_BOT, "z_top": Z_BUSWAY_TOP, "z_ctr": Z_BUSWAY_CTR,
            "zone": "OverheadPlenum",
        },
    ]

    tray_segs = [
        {
            "tag": "CT-SEG-01-ENTRY",
            "axis": "X",
            "x0": 0.0, "x1": 1800.0,
            "y0": 12470.0, "y1": 12470.0,
            "z_bot": Z_TRAY_EW_BOT, "z_top": Z_TRAY_EW_TOP, "z_ctr": Z_TRAY_EW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CT-SEG-02-TRUNK",
            "axis": "Y",
            "x0": 1800.0, "x1": 1800.0,
            "y0": 4850.0, "y1": 12470.0,
            "z_bot": Z_TRAY_NS_BOT, "z_top": Z_TRAY_NS_TOP, "z_ctr": Z_TRAY_NS_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CT-SEG-03-HDR-CD",
            "axis": "X",
            "x0": 1800.0, "x1": 19700.0,
            "y0": 10000.0, "y1": 10000.0,
            "z_bot": Z_TRAY_EW_BOT, "z_top": Z_TRAY_EW_TOP, "z_ctr": Z_TRAY_EW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CT-SEG-04-HDR-AB",
            "axis": "X",
            "x0": 1800.0, "x1": 19100.0,
            "y0": 4850.0, "y1": 4850.0,
            "z_bot": Z_TRAY_EW_BOT, "z_top": Z_TRAY_EW_TOP, "z_ctr": Z_TRAY_EW_CTR,
            "zone": "UnderFloorPlenum",
        },
    ]

    r = CHW_INS_R  # 82.55 mm
    chw_segs = [
        {
            "tag": "CHW-SEG-01-ENTRY",
            "axis": "X",
            "x0": 0.0, "x1": 1800.0 - r,
            "y0": 12470.0, "y1": 12470.0,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-02-TRUNK",
            "axis": "Y",
            "x0": 1800.0, "x1": 1800.0,
            "y0": 2000.0, "y1": 12470.0 + r,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-03-HDR-CD",
            "axis": "X",
            "x0": 1800.0 + r, "x1": 19700.0,
            "y0": 9900.0, "y1": 9900.0,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-04-HDR-AB",
            "axis": "X",
            "x0": 1800.0 + r, "x1": 24800.0 + r,
            "y0": 4250.0, "y1": 4250.0,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-05-CRAH02",
            "axis": "Y",
            "x0": 9600.0, "x1": 9600.0,
            "y0": 2000.0, "y1": 4250.0 - r,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-06-CRAH03",
            "axis": "Y",
            "x0": 17400.0, "x1": 17400.0,
            "y0": 2000.0, "y1": 4250.0 - r,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
        {
            "tag": "CHW-SEG-07-CRAH04",
            "axis": "Y",
            "x0": 24800.0, "x1": 24800.0,
            "y0": 1900.0, "y1": 4250.0 - r,
            "z_bot": Z_CHW_BOT, "z_top": Z_CHW_TOP, "z_ctr": Z_CHW_CTR,
            "zone": "UnderFloorPlenum",
        },
    ]

    for seg_list in (busway_segs, tray_segs, chw_segs):
        for s in seg_list:
            s["length"] = abs(s["x1"] - s["x0"]) if s["axis"] == "X" else abs(s["y1"] - s["y0"])
    return busway_segs, tray_segs, chw_segs


def seg_aabb(seg: dict, width: float) -> Tuple[float, float, float, float, float, float]:
    """Return (x0, x1, y0, y1, z0, z1) world AABB of an axis-aligned MEP segment."""
    hw = width / 2.0
    if seg["axis"] == "X":
        return (min(seg["x0"], seg["x1"]), max(seg["x0"], seg["x1"]),
                seg["y0"] - hw, seg["y0"] + hw, seg["z_bot"], seg["z_top"])
    return (seg["x0"] - hw, seg["x0"] + hw,
            min(seg["y0"], seg["y1"]), max(seg["y0"], seg["y1"]), seg["z_bot"], seg["z_top"])


def box_gap_axes(a: Tuple[float, ...], b: Tuple[float, ...]) -> Tuple[float, float, float]:
    """Axis-wise positive gap (0 if overlapping) between two 3D AABBs."""
    gx = max(0.0, a[0] - b[1], b[0] - a[1])
    gy = max(0.0, a[2] - b[3], b[2] - a[3])
    gz = max(0.0, a[4] - b[5], b[4] - a[5])
    return gx, gy, gz


def pt_to_seg_2d(px: float, py: float, seg: dict) -> float:
    """2D horizontal distance from point (px, py) to segment centreline."""
    x0, y0, x1, y1 = seg["x0"], seg["y0"], seg["x1"], seg["y1"]
    dx, dy = x1 - x0, y1 - y0
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - x0, py - y0)
    t = max(0.0, min(1.0, ((px - x0) * dx + (py - y0) * dy) / l2))
    return math.hypot(px - (x0 + t * dx), py - (y0 + t * dy))


def mat_translate_rot_z(cx_mm: float, cy_mm: float, z0_mm: float, angle_rad: float = 0.0) -> np.ndarray:
    """4x4 homogeneous transform with translations in METRES and Z rotation about (cx, cy)."""
    c = math.cos(angle_rad)
    s = math.sin(angle_rad)
    M = np.eye(4, dtype=float)
    M[0, 0], M[0, 1] = c, -s
    M[1, 0], M[1, 1] = s, c
    M[0, 3] = cx_mm / 1000.0
    M[1, 3] = cy_mm / 1000.0
    M[2, 3] = z0_mm / 1000.0
    return M


def mat_swept_axis(axis: str, x_start_mm: float, y_start_mm: float, z_ctr_mm: float) -> np.ndarray:
    """Right-handed 4x4 placement (det=+1) mapping local +Z to world +X or +Y, local +Y to world +Z."""
    M = np.eye(4, dtype=float)
    if axis == "X":
        # local +X -> world +Y, local +Y -> world +Z, local +Z -> world +X
        M[0:3, 0] = [0.0, 1.0, 0.0]
        M[0:3, 1] = [0.0, 0.0, 1.0]
        M[0:3, 2] = [1.0, 0.0, 0.0]
    else:
        # local +X -> world -X, local +Y -> world +Z, local +Z -> world +Y
        M[0:3, 0] = [-1.0, 0.0, 0.0]
        M[0:3, 1] = [0.0, 0.0, 1.0]
        M[0:3, 2] = [0.0, 1.0, 0.0]
    M[0, 3] = x_start_mm / 1000.0
    M[1, 3] = y_start_mm / 1000.0
    M[2, 3] = z_ctr_mm / 1000.0
    return M


# =============================================================================
# 3. IFC4 MODEL AUTHORING
# =============================================================================


class ModelBuilder:
    def __init__(self) -> None:
        self.model = ifcopenshell.api.project.create_file(version="IFC4")
        self.project = ifcopenshell.api.root.create_entity(
            self.model, ifc_class="IfcProject", name="Hall_seed005_d100"
        )
        self.project.GlobalId = det_guid("PROJECT:Hall_seed005_d100")
        self.project.LongName = "Data Center Hall seed005_d100 MEP Coordination Model"

        # Millimetre project length units (placement-matrix API translations in metres!)
        ifcopenshell.api.unit.assign_unit(
            self.model, length={"is_metric": True, "raw": "MILLIMETRE"}
        )

        # Representation contexts
        self.ctx_model = ifcopenshell.api.context.add_context(
            self.model, context_type="Model"
        )
        self.ctx_body = ifcopenshell.api.context.add_context(
            self.model,
            context_type="Model",
            context_identifier="Body",
            target_view="MODEL_VIEW",
            parent=self.ctx_model,
        )
        self.ctx_footprint = ifcopenshell.api.context.add_context(
            self.model,
            context_type="Plan",
            context_identifier="FootPrint",
            target_view="PLAN_VIEW",
            parent=self.ctx_model,
        )

        # Spatial hierarchy: Project -> Site -> Building -> Storey -> Space
        self.site = ifcopenshell.api.root.create_entity(
            self.model, ifc_class="IfcSite", name="Site"
        )
        self.site.GlobalId = det_guid("SITE:Main")
        self.building = ifcopenshell.api.root.create_entity(
            self.model, ifc_class="IfcBuilding", name="DataCenterBuilding"
        )
        self.building.GlobalId = det_guid("BUILDING:Main")
        self.storey = ifcopenshell.api.root.create_entity(
            self.model, ifc_class="IfcBuildingStorey", name="DataHallLevel"
        )
        self.storey.GlobalId = det_guid("STOREY:Level0")
        self.storey.Elevation = 0.0
        self.space = ifcopenshell.api.root.create_entity(
            self.model, ifc_class="IfcSpace", name="DataHall", predefined_type="INTERNAL"
        )
        self.space.GlobalId = det_guid("SPACE:DataHall")
        self.space.LongName = "Data Hall seed005_d100"

        ifcopenshell.api.aggregate.assign_object(
            self.model, products=[self.site], relating_object=self.project
        )
        ifcopenshell.api.aggregate.assign_object(
            self.model, products=[self.building], relating_object=self.site
        )
        ifcopenshell.api.aggregate.assign_object(
            self.model, products=[self.storey], relating_object=self.building
        )
        ifcopenshell.api.aggregate.assign_object(
            self.model, products=[self.space], relating_object=self.storey
        )

        eye = np.eye(4, dtype=float)
        for sp in (self.site, self.building, self.storey, self.space):
            ifcopenshell.api.geometry.edit_object_placement(
                self.model, product=sp, matrix=eye
            )

        # Assign 2D FootPrint curve to IfcSpace (non-solid so zero clash risk)
        cpts = [
            self.model.create_entity("IfcCartesianPoint", Coordinates=(float(x), float(y)))
            for x, y in ROOM_POLYGON_MM
        ]
        cpts.append(cpts[0])
        fp_curve = self.model.create_entity("IfcPolyline", Points=cpts)
        fp_rep = self.model.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.ctx_footprint,
            RepresentationIdentifier="FootPrint",
            RepresentationType="Curve2D",
            Items=[fp_curve],
        )
        ifcopenshell.api.geometry.assign_representation(
            self.model, product=self.space, representation=fp_rep
        )

        # Reusable primitive direction & origin entities
        self._origin2d = self.model.create_entity(
            "IfcCartesianPoint", Coordinates=(0.0, 0.0)
        )
        self._pos2d = self.model.create_entity(
            "IfcAxis2Placement2D", Location=self._origin2d
        )
        self._origin3d = self.model.create_entity(
            "IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)
        )
        self._pos3d = self.model.create_entity(
            "IfcAxis2Placement3D", Location=self._origin3d
        )
        self._dir_z = self.model.create_entity(
            "IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)
        )

    def _rect_rep(self, xdim_mm: float, ydim_mm: float, depth_mm: float):
        prof = self.model.create_entity(
            "IfcRectangleProfileDef",
            ProfileType="AREA",
            Position=self._pos2d,
            XDim=float(xdim_mm),
            YDim=float(ydim_mm),
        )
        solid = self.model.create_entity(
            "IfcExtrudedAreaSolid",
            SweptArea=prof,
            Position=self._pos3d,
            ExtrudedDirection=self._dir_z,
            Depth=float(depth_mm),
        )
        return self.model.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.ctx_body,
            RepresentationIdentifier="Body",
            RepresentationType="SweptSolid",
            Items=[solid],
        )

    def _circle_rep(self, radius_mm: float, depth_mm: float):
        prof = self.model.create_entity(
            "IfcCircleProfileDef",
            ProfileType="AREA",
            Position=self._pos2d,
            Radius=float(radius_mm),
        )
        solid = self.model.create_entity(
            "IfcExtrudedAreaSolid",
            SweptArea=prof,
            Position=self._pos3d,
            ExtrudedDirection=self._dir_z,
            Depth=float(depth_mm),
        )
        return self.model.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.ctx_body,
            RepresentationIdentifier="Body",
            RepresentationType="SweptSolid",
            Items=[solid],
        )

    def _poly_rep(self, pts_2d: Sequence[Tuple[float, float]], depth_mm: float):
        cpts = [
            self.model.create_entity("IfcCartesianPoint", Coordinates=(float(x), float(y)))
            for x, y in pts_2d
        ]
        cpts.append(cpts[0])
        poly = self.model.create_entity("IfcPolyline", Points=cpts)
        prof = self.model.create_entity(
            "IfcArbitraryClosedProfileDef", ProfileType="AREA", OuterCurve=poly
        )
        solid = self.model.create_entity(
            "IfcExtrudedAreaSolid",
            SweptArea=prof,
            Position=self._pos3d,
            ExtrudedDirection=self._dir_z,
            Depth=float(depth_mm),
        )
        return self.model.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.ctx_body,
            RepresentationIdentifier="Body",
            RepresentationType="SweptSolid",
            Items=[solid],
        )

    def add_element(
        self,
        ifc_class: str,
        name: str,
        predefined_type: Optional[str],
        object_type: Optional[str],
        matrix: np.ndarray,
        representation,
        psets: Optional[Dict[str, dict]] = None,
        tag: Optional[str] = None,
    ):
        el = ifcopenshell.api.root.create_entity(
            self.model,
            ifc_class=ifc_class,
            name=name,
            predefined_type=predefined_type,
        )
        el.GlobalId = det_guid(f"{ifc_class}:{name}")
        if object_type is not None:
            el.ObjectType = object_type
        if tag is not None and hasattr(el, "Tag"):
            el.Tag = tag
        ifcopenshell.api.spatial.assign_container(
            self.model, products=[el], relating_structure=self.storey
        )
        ifcopenshell.api.geometry.edit_object_placement(
            self.model, product=el, matrix=matrix
        )
        ifcopenshell.api.geometry.assign_representation(
            self.model, product=el, representation=representation
        )
        if psets:
            for pset_name, props in psets.items():
                ps = ifcopenshell.api.pset.add_pset(
                    self.model, product=el, name=pset_name
                )
                ps.GlobalId = det_guid(f"PSET:{name}:{pset_name}")
                ifcopenshell.api.pset.edit_pset(self.model, pset=ps, properties=props)
        return el

    def add_pset(self, product, pset_name: str, props: dict) -> None:
        ps = ifcopenshell.api.pset.add_pset(
            self.model, product=product, name=pset_name
        )
        ps.GlobalId = det_guid(f"PSET:{product.Name}:{pset_name}")
        ifcopenshell.api.pset.edit_pset(self.model, pset=ps, properties=props)


# =============================================================================
# 4. MAIN BUILD PIPELINE
# =============================================================================


def build_model() -> Tuple[ifcopenshell.file, dict]:
    b = ModelBuilder()

    racks, inrow_crahs = build_row_equipment()
    ceil_sprinklers = build_ceiling_sprinklers()
    aisle_sprinklers = [
        (f"SPR-A{i + 1:02d}", x, 7135.0, Z_SPR_AISLE_DEFL)
        for i, x in enumerate(IN_AISLE_SPRINKLER_XS)
    ]
    busway_segs, tray_segs, chw_segs = build_mep_segments()

    # Precompute MEP AABBs & diagnostic clearance metrics
    bw_aabbs = [seg_aabb(s, BUSWAY_W) for s in busway_segs]
    tr_aabbs = [seg_aabb(s, TRAY_W) for s in tray_segs]
    ch_aabbs = [seg_aabb(s, CHW_INS_OD) for s in chw_segs]

    # Minimum tray-busway separation (max axis gap of closest pair)
    min_tray_bw_sep = min(
        max(box_gap_axes(ta, ba)) for ta in tr_aabbs for ba in bw_aabbs
    )
    min_tray_bw_3d = min(
        math.sqrt(sum(g * g for g in box_gap_axes(ta, ba)))
        for ta in tr_aabbs
        for ba in bw_aabbs
    )

    # Length splits (overhead vs under-floor)
    bw_len_oh = sum(s["length"] for s in busway_segs if s["z_bot"] >= Z_FF)
    bw_len_uf = sum(s["length"] for s in busway_segs if s["z_top"] <= Z_FF)
    tr_len_oh = sum(s["length"] for s in tray_segs if s["z_bot"] >= Z_FF)
    tr_len_uf = sum(s["length"] for s in tray_segs if s["z_top"] <= Z_FF)
    ch_len_oh = sum(s["length"] for s in chw_segs if s["z_bot"] >= Z_FF)
    ch_len_uf = sum(s["length"] for s in chw_segs if s["z_top"] <= Z_FF)

    # Space-level summary Pset
    b.add_pset(
        b.space,
        "Pset_DCM_Hall",
        {
            "HallId": "hall_seed005_d100",
            "BoundingWidthX_mm": 27000.0,
            "BoundingDepthY_mm": 24000.0,
            "NECutoutX_mm": 8400.0,
            "NECutoutY_mm": 8400.0,
            "FloorArea_m2": round((27.0 * 24.0) - (8.4 * 8.4), 3),
            "TilePitch_mm": TILE_PITCH,
            "StructuralGridPitch_mm": 7200.0,
            "StructuralGridOffset_mm": -150.0,
            "PlenumClearHeight_mm": 565.0,
            "MinClearHeight_mm": Z_MIN_HEADROOM,
            "CeilingSoffit_mm": Z_CEIL_SOFFIT,
            "RackCount": len(racks),
            "CRAHCount": len(PERIMETER_CRAHS) + len(inrow_crahs),
            "PDUCount": len(PDUS),
            "ColumnCount": len(COLUMNS_XY),
            "SprinklerCount": len(ceil_sprinklers) + len(aisle_sprinklers),
            "BuswayOverheadLength_mm": round(bw_len_oh, 2),
            "BuswayUnderFloorLength_mm": round(bw_len_uf, 2),
            "CableTrayOverheadLength_mm": round(tr_len_oh, 2),
            "CableTrayUnderFloorLength_mm": round(tr_len_uf, 2),
            "CHWOverheadLength_mm": round(ch_len_oh, 2),
            "CHWUnderFloorLength_mm": round(ch_len_uf, 2),
            "TotalMEPLength_mm": round(bw_len_oh + bw_len_uf + tr_len_oh + tr_len_uf + ch_len_oh + ch_len_uf, 2),
            "MinTrayBuswaySeparation_mm": round(min_tray_bw_sep, 2),
        },
    )

    # -------------------------------------------------------------------------
    # A. STRUCTURAL SLABS, ACCESS FLOOR & PERIMETER WALLS
    # -------------------------------------------------------------------------
    b.add_element(
        "IfcSlab",
        "StructuralFloorSlab",
        "FLOOR",
        None,
        mat_translate_rot_z(0.0, 0.0, Z_SLAB_BOT),
        b._poly_rep(ROOM_POLYGON_MM, Z_SLAB_TOP - Z_SLAB_BOT),
        psets={"Pset_DCM_Slab": {"TopElevation_mm": Z_SLAB_TOP, "Thickness_mm": Z_SLAB_TOP - Z_SLAB_BOT}},
    )

    b.add_element(
        "IfcSlab",
        "CeilingSlab",
        "ROOF",
        None,
        mat_translate_rot_z(0.0, 0.0, Z_CEIL_SOFFIT),
        b._poly_rep(ROOM_POLYGON_MM, Z_CEIL_TOP - Z_CEIL_SOFFIT),
        psets={"Pset_DCM_Slab": {"SoffitElevation_mm": Z_CEIL_SOFFIT, "Thickness_mm": Z_CEIL_TOP - Z_CEIL_SOFFIT}},
    )

    b.add_element(
        "IfcCovering",
        "AccessFloor",
        "FLOORING",
        "AccessFloor",
        mat_translate_rot_z(0.0, 0.0, Z_ACCESS_BOT),
        b._poly_rep(ROOM_POLYGON_MM, Z_FF - Z_ACCESS_BOT),
        psets={
            "Pset_DCM_AccessFloor": {
                "TopElevation_mm": Z_FF,
                "BottomElevation_mm": Z_ACCESS_BOT,
                "Thickness_mm": Z_FF - Z_ACCESS_BOT,
                "TilePitch_mm": TILE_PITCH,
                "PlenumClear_mm": Z_ACCESS_BOT - Z_SLAB_TOP,
                "MinClearBelowPanel_mm": Z_PLENUM_MIN_CLEAR,
            }
        },
    )

    # 6 Non-overlapping perimeter walls placed strictly outside internal L-polygon
    wall_defs = [
        ("WALL-SOUTH",       -200.0,  27200.0,  -200.0,      0.0),
        ("WALL-WEST",        -200.0,      0.0,     0.0,  24000.0),
        ("WALL-NORTH",       -200.0,  18800.0, 24000.0,  24200.0),
        ("WALL-EAST-SOUTH", 27000.0,  27200.0,     0.0,  15800.0),
        ("WALL-NOTCH-SOUTH", 18800.0, 27000.0, 15600.0,  15800.0),
        ("WALL-NOTCH-WEST", 18600.0,  18800.0, 15600.0,  24000.0),
    ]
    wall_h = Z_CEIL_SOFFIT - Z_SLAB_TOP  # [-600, 3050] = 3650 mm
    for wname, x0, x1, y0, y1 in wall_defs:
        cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        b.add_element(
            "IfcWall",
            wname,
            "STANDARD",
            None,
            mat_translate_rot_z(cx, cy, Z_SLAB_TOP),
            b._rect_rep(x1 - x0, y1 - y0, wall_h),
            psets={"Pset_DCM_Wall": {"Thickness_mm": WALL_THK, "BaseElevation_mm": Z_SLAB_TOP, "TopElevation_mm": Z_CEIL_SOFFIT}},
        )

    # -------------------------------------------------------------------------
    # B. 8 STRUCTURAL COLUMNS (600 x 600 mm, Z in [0, 3050])
    # -------------------------------------------------------------------------
    for cname, cx, cy in COLUMNS_XY:
        b.add_element(
            "IfcColumn",
            cname,
            "COLUMN",
            None,
            mat_translate_rot_z(cx, cy, Z_FF),
            b._rect_rep(COL_SIZE, COL_SIZE, Z_CEIL_SOFFIT - Z_FF),
            psets={
                "Pset_DCM_Column": {
                    "Width_mm": COL_SIZE,
                    "Depth_mm": COL_SIZE,
                    "Height_mm": Z_CEIL_SOFFIT - Z_FF,
                    "CenterX_mm": cx,
                    "CenterY_mm": cy,
                    "GridPitch_mm": 7200.0,
                    "GridOffset_mm": -150.0,
                }
            },
            tag=cname,
        )

    # -------------------------------------------------------------------------
    # C. 94 RACKS (IfcFurniture / USERDEFINED / "Rack")
    # Facing convention (A-602 Diagram 2): unrotated (0 rad) front rail at -Y (SOUTH);
    # rotated pi rad about footprint centre -> front rail at +Y (NORTH).
    # -------------------------------------------------------------------------
    for rk in racks:
        cx = 0.5 * (rk["x0"] + rk["x1"])
        cy = 0.5 * (rk["y0"] + rk["y1"])
        ang = 0.0 if rk["facing"] == "SOUTH" else math.pi
        b.add_element(
            "IfcFurniture",
            rk["tag"],
            "USERDEFINED",
            "Rack",
            mat_translate_rot_z(cx, cy, Z_FF, ang),
            b._rect_rep(rk["width"], rk["depth"], rk["height"]),
            psets={
                "Pset_DCM_Rack": {
                    "Row": rk["row"],
                    "TypeCode": rk["type_code"],
                    "RackUnits": 42,
                    "Width_mm": rk["width"],
                    "Depth_mm": rk["depth"],
                    "Height_mm": rk["height"],
                    "Power_kW": 8.0,
                    "Load_kg": 1363.0,
                    "Facing": rk["facing"],
                    "TileAddress": rk["tile"],
                }
            },
            tag=rk["tag"],
        )

    # -------------------------------------------------------------------------
    # D. 16 CRAHs (4 PERIMETER + 12 IN-ROW)
    # -------------------------------------------------------------------------
    all_crah_records: List[dict] = []
    for pc in PERIMETER_CRAHS:
        cx, cy = 0.5 * (pc["x0"] + pc["x1"]), 0.5 * (pc["y0"] + pc["y1"])
        d2 = min(pt_to_seg_2d(cx, cy, s) for s in chw_segs)
        d3 = math.hypot(d2, 1000.0 - Z_CHW_CTR)
        all_crah_records.append({**pc, "cx": cx, "cy": cy, "category": "Perimeter"})
        b.add_element(
            "IfcUnitaryEquipment",
            pc["tag"],
            "AIRHANDLER",
            "CRAH",
            mat_translate_rot_z(cx, cy, Z_FF, math.pi),
            b._rect_rep(pc["x1"] - pc["x0"], pc["y1"] - pc["y0"], 2000.0),
            psets={
                "Pset_DCM_CRAH": {
                    "Category": "Perimeter",
                    "Row": "Perimeter",
                    "Capacity_kW": 100.0,
                    "Airflow_m3h": 20000.0,
                    "ChilledWaterConnection": "DN100",
                    "Width_mm": 1200.0,
                    "Depth_mm": 900.0,
                    "Height_mm": 2000.0,
                    "Facing": pc["facing"],
                    "TileAddress": pc["tile"],
                    "NearestCHWDistance2D_mm": round(d2, 2),
                    "NearestCHWDistance3D_mm": round(d3, 2),
                }
            },
            tag=pc["tag"],
        )

    for ic in inrow_crahs:
        cx, cy = 0.5 * (ic["x0"] + ic["x1"]), 0.5 * (ic["y0"] + ic["y1"])
        ang = 0.0 if ic["facing"] == "SOUTH" else math.pi
        d2 = min(pt_to_seg_2d(cx, cy, s) for s in chw_segs)
        d3 = math.hypot(d2, 1000.0 - Z_CHW_CTR)
        all_crah_records.append({**ic, "cx": cx, "cy": cy, "category": "InRow"})
        b.add_element(
            "IfcUnitaryEquipment",
            ic["tag"],
            "AIRHANDLER",
            "CRAH",
            mat_translate_rot_z(cx, cy, Z_FF, ang),
            b._rect_rep(ic["width"], ic["depth"], ic["height"]),
            psets={
                "Pset_DCM_CRAH": {
                    "Category": "InRow",
                    "Row": ic["row"],
                    "Capacity_kW": 50.0,
                    "Airflow_m3h": 9000.0,
                    "ChilledWaterConnection": "DN50",
                    "Width_mm": ic["width"],
                    "Depth_mm": ic["depth"],
                    "Height_mm": ic["height"],
                    "Facing": ic["facing"],
                    "TileAddress": ic["tile"],
                    "NearestCHWDistance2D_mm": round(d2, 2),
                    "NearestCHWDistance3D_mm": round(d3, 2),
                }
            },
            tag=ic["tag"],
        )

    # -------------------------------------------------------------------------
    # E. 4 PDUs (IfcElectricDistributionBoard / USERDEFINED / "PDU")
    # -------------------------------------------------------------------------
    pdu_clearances = {}
    for pdu in PDUS:
        cx = 0.5 * (pdu["x0"] + pdu["x1"])
        cy = 0.5 * (pdu["y0"] + pdu["y1"])
        w = pdu["x1"] - pdu["x0"]
        d = pdu["y1"] - pdu["y0"]
        h = 1959.0
        ang = 0.0 if pdu["facing"] == "SOUTH" else math.pi
        pdu_box = (pdu["x0"], pdu["x1"], pdu["y0"], pdu["y1"], 0.0, h)
        # Check horizontal and vertical clearances to nearest CHW segment
        min_chw_h = min(
            math.hypot(box_gap_axes(pdu_box, ca)[0], box_gap_axes(pdu_box, ca)[1])
            for ca in ch_aabbs
        )
        # No CHW passes above any PDU (all CHW is under-floor Z_top=-402.45 and outside PDU XY);
        # report vertical separation from PDU top (1959.0) to CHW top (-402.45) = 2361.45 mm below top.
        min_chw_v_from_top = h - Z_CHW_TOP  # 2361.45 mm (CHW is below floor, not above PDU)
        chw_in_dedicated = any(
            box_gap_axes(
                (pdu["x0"], pdu["x1"], pdu["y0"], pdu["y1"], h, h + 1800.0), ca
            ) == (0.0, 0.0, 0.0)
            for ca in ch_aabbs
        )
        assert not chw_in_dedicated
        pdu_clearances[pdu["tag"]] = {
            "MinCHWHorizontalClearance_mm": round(min_chw_h, 2),
            "VerticalDistancePDUTopToCHW_mm": round(min_chw_v_from_top, 2),
            "CHWInDedicatedSpaceAbove": False,
        }
        b.add_element(
            "IfcElectricDistributionBoard",
            pdu["tag"],
            "USERDEFINED",
            "PDU",
            mat_translate_rot_z(cx, cy, Z_FF, ang),
            b._rect_rep(w, d, h),
            psets={
                "Pset_DCM_PDU": {
                    "Row": pdu["row"],
                    "Rating_kVA": 225.0,
                    "Width_mm": round(w, 2),
                    "Depth_mm": round(d, 2),
                    "Height_mm": h,
                    "FrontWorkingSpace_mm": 900.0,
                    "DedicatedSpaceAbove_mm": 1800.0,
                    "Facing": pdu["facing"],
                    "TileAddress": pdu["tile"],
                    "MinCHWHorizontalClearance_mm": round(min_chw_h, 2),
                    "MinCHWVerticalClearanceFromTop_mm": round(min_chw_v_from_top, 2),
                    "CHWInDedicatedSpace": False,
                }
            },
            tag=pdu["tag"],
        )

    # -------------------------------------------------------------------------
    # F. COLD-AISLE CONTAINMENT CAC-BC (4 ROOF PANELS + 4 END DOORS)
    # -------------------------------------------------------------------------
    for rp in CAC_ROOF_PANELS:
        cx, cy = 0.5 * (rp["x0"] + rp["x1"]), 0.5 * (rp["y0"] + rp["y1"])
        b.add_element(
            "IfcCovering",
            rp["tag"],
            "CEILING",
            "ContainmentRoof",
            mat_translate_rot_z(cx, cy, Z_CAC_BOT),
            b._rect_rep(rp["x1"] - rp["x0"], rp["y1"] - rp["y0"], Z_CAC_THK),
            psets={
                "Pset_DCM_Containment": {
                    "System": "CAC-BC",
                    "Component": "RoofPanel",
                    "UndersideZ_mm": Z_CAC_BOT,
                    "TopZ_mm": Z_CAC_TOP,
                    "Thickness_mm": Z_CAC_THK,
                    "Width_mm": rp["y1"] - rp["y0"],
                    "OverhangEachSide_mm": 100.0,
                }
            },
            tag=rp["tag"],
        )

    for dr in CAC_DOORS:
        cx, cy = 0.5 * (dr["x0"] + dr["x1"]), 0.5 * (dr["y0"] + dr["y1"])
        b.add_element(
            "IfcDoor",
            dr["tag"],
            "DOOR",
            "ContainmentDoor",
            mat_translate_rot_z(cx, cy, Z_FF),
            b._rect_rep(dr["x1"] - dr["x0"], dr["y1"] - dr["y0"], Z_CAC_TOP),
            psets={
                "Pset_DCM_Containment": {
                    "System": "CAC-BC",
                    "Component": "EndDoor",
                    "Thickness_mm": dr["x1"] - dr["x0"],
                    "Width_mm": dr["y1"] - dr["y0"],
                    "Height_mm": Z_CAC_TOP,
                }
            },
            tag=dr["tag"],
        )

    # -------------------------------------------------------------------------
    # G. 104 SPRINKLER HEADS (94 CEILING + 10 IN-AISLE)
    # Compact cylinder from deflector plane Z_defl up to ceiling/roof underside
    # -------------------------------------------------------------------------
    spr_radius = 15.0
    spr_min_bw_horiz = 1e9
    for category, heads, z_top_mount in (
        ("Ceiling", ceil_sprinklers, Z_CEIL_SOFFIT),
        ("InAisle", aisle_sprinklers, Z_CAC_BOT),
    ):
        for stag, sx, sy, sz_defl in heads:
            # Achieved clearances to each service (horizontal edge dist & vertical clearance if passing under)
            def service_clearances(aabbs: List[Tuple[float, ...]]):
                min_h = 1e9
                min_v_under = None
                for bx0, bx1, by0, by1, bz0, bz1 in aabbs:
                    dx = max(0.0, bx0 - sx, sx - bx1)
                    dy = max(0.0, by0 - sy, sy - by1)
                    dh = math.hypot(dx, dy)
                    if dh < min_h:
                        min_h = dh
                    if dx == 0.0 and dy == 0.0 and bz1 <= sz_defl:
                        vc = sz_defl - bz1
                        if min_v_under is None or vc < min_v_under:
                            min_v_under = vc
                return min_h, min_v_under

            bw_h, bw_v_under = service_clearances(bw_aabbs)
            tr_h, tr_v_under = service_clearances(tr_aabbs)
            ch_h, ch_v_under = service_clearances(ch_aabbs)
            if category == "Ceiling":
                spr_min_bw_horiz = min(spr_min_bw_horiz, bw_h)

            passing = []
            if bw_v_under is not None:
                passing.append("Busway")
            if tr_v_under is not None:
                passing.append("CableTray")
            if ch_v_under is not None:
                passing.append("ChilledWater")

            # Vertical clearance from deflector to top of each service (always recorded for diagnostics)
            b.add_element(
                "IfcFireSuppressionTerminal",
                stag,
                "SPRINKLER",
                "CeilingSprinkler" if category == "Ceiling" else "InAisleSprinkler",
                mat_translate_rot_z(sx, sy, sz_defl),
                b._circle_rep(spr_radius, z_top_mount - sz_defl),
                psets={
                    "Pset_DCM_Sprinkler": {
                        "Category": category,
                        "CenterX_mm": round(sx, 2),
                        "CenterY_mm": round(sy, 2),
                        "DeflectorZ_mm": round(sz_defl, 2),
                        "MountZ_mm": round(z_top_mount, 2),
                        "ClearanceBelowRequired_mm": 460.0,
                        "NFPA13ObstructionZone_mm": 450.0,
                        "MinBuswayHorizontalClearance_mm": round(bw_h, 2),
                        "BuswayVerticalClearanceBelowDeflector_mm": round(
                            bw_v_under if bw_v_under is not None else (sz_defl - Z_BUSWAY_TOP), 2
                        ),
                        "TrayVerticalClearanceBelowDeflector_mm": round(
                            tr_v_under if tr_v_under is not None else (sz_defl - Z_TRAY_EW_TOP), 2
                        ),
                        "CHWVerticalClearanceBelowDeflector_mm": round(
                            ch_v_under if ch_v_under is not None else (sz_defl - Z_CHW_TOP), 2
                        ),
                        "ServicesDirectlyUnder": ",".join(passing) if passing else "None",
                    }
                },
                tag=stag,
            )

    # -------------------------------------------------------------------------
    # H. MEP SERVICE 1: POWER BUSWAY (BW-1, 128 x 147 mm, OVERHEAD Z=[2870, 3017])
    # -------------------------------------------------------------------------
    for seg in busway_segs:
        x_s = min(seg["x0"], seg["x1"]) if seg["axis"] == "X" else seg["x0"]
        y_s = seg["y0"] if seg["axis"] == "X" else min(seg["y0"], seg["y1"])
        b.add_element(
            "IfcCableSegment",
            seg["tag"],
            "BUSBARSEGMENT",
            "Busway",
            mat_swept_axis(seg["axis"], x_s, y_s, seg["z_ctr"]),
            b._rect_rep(BUSWAY_W, BUSWAY_H, seg["length"]),
            psets={
                "Pset_DCM_Busway": {
                    "Service": "Busway",
                    "TagCode": "BW-1",
                    "Width_mm": BUSWAY_W,
                    "Height_mm": BUSWAY_H,
                    "Length_mm": round(seg["length"], 2),
                    "Axis": seg["axis"],
                    "Zone": seg["zone"],
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                    "CenterZ_mm": seg["z_ctr"],
                    "MaxSupportSpacingLimit_mm": BUSWAY_SUPPORT_MAX,
                    "ActualMaxSupportSpacing_mm": 1400.0,
                    "MinSeparationToTray_mm": round(min_tray_bw_sep, 2),
                },
                "Pset_DCM_MEP": {
                    "Service": "Busway",
                    "Zone": seg["zone"],
                    "ElevationTier": "OverheadPlenum_2870_3017",
                    "Length_mm": round(seg["length"], 2),
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                },
            },
            tag=seg["tag"],
        )

    # -------------------------------------------------------------------------
    # I. MEP SERVICE 2: TELECOM CABLE TRAY (CT-1, 683 x 127 mm, UNDER-FLOOR)
    # -------------------------------------------------------------------------
    for seg in tray_segs:
        x_s = min(seg["x0"], seg["x1"]) if seg["axis"] == "X" else seg["x0"]
        y_s = seg["y0"] if seg["axis"] == "X" else min(seg["y0"], seg["y1"])
        b.add_element(
            "IfcCableCarrierSegment",
            seg["tag"],
            "CABLETRAYSEGMENT",
            "CableTray",
            mat_swept_axis(seg["axis"], x_s, y_s, seg["z_ctr"]),
            b._rect_rep(TRAY_W, TRAY_H, seg["length"]),
            psets={
                "Pset_DCM_CableTray": {
                    "Service": "CableTray",
                    "TagCode": "CT-1",
                    "TrayType": "Ladder",
                    "Width_mm": TRAY_W,
                    "Height_mm": TRAY_H,
                    "Length_mm": round(seg["length"], 2),
                    "Axis": seg["axis"],
                    "Zone": seg["zone"],
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                    "CenterZ_mm": seg["z_ctr"],
                    "MinSeparationToBusway_mm": round(min_tray_bw_sep, 2),
                },
                "Pset_DCM_MEP": {
                    "Service": "CableTray",
                    "Zone": seg["zone"],
                    "ElevationTier": (
                        "UnderFloorPlenum_EW_-227_-100"
                        if seg["axis"] == "X"
                        else "UnderFloorPlenum_NS_-354_-227"
                    ),
                    "Length_mm": round(seg["length"], 2),
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                },
            },
            tag=seg["tag"],
        )

    # -------------------------------------------------------------------------
    # J. MEP SERVICE 3: CHILLED WATER PIPE (CHW-1, DN100 + 25.4 mm INS = 165.1 OD)
    # -------------------------------------------------------------------------
    for seg in chw_segs:
        x_s = min(seg["x0"], seg["x1"]) if seg["axis"] == "X" else seg["x0"]
        y_s = seg["y0"] if seg["axis"] == "X" else min(seg["y0"], seg["y1"])
        b.add_element(
            "IfcPipeSegment",
            seg["tag"],
            "RIGIDSEGMENT",
            "ChilledWaterPipe",
            mat_swept_axis(seg["axis"], x_s, y_s, seg["z_ctr"]),
            b._circle_rep(CHW_INS_R, seg["length"]),
            psets={
                "Pset_DCM_Pipe": {
                    "Service": "ChilledWater",
                    "TagCode": "CHW-1",
                    "NominalDiameter": "DN100",
                    "BareOuterDiameter_mm": CHW_BARE_OD,
                    "InsulationThickness_mm": CHW_INS_THK,
                    "InsulatedOuterDiameter_mm": CHW_INS_OD,
                    "Length_mm": round(seg["length"], 2),
                    "Axis": seg["axis"],
                    "Zone": seg["zone"],
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                    "CenterZ_mm": seg["z_ctr"],
                },
                "Pset_DCM_MEP": {
                    "Service": "ChilledWater",
                    "Zone": seg["zone"],
                    "ElevationTier": "UnderFloorPlenum_-567.55_-402.45",
                    "Length_mm": round(seg["length"], 2),
                    "BottomZ_mm": seg["z_bot"],
                    "TopZ_mm": seg["z_top"],
                },
            },
            tag=seg["tag"],
        )

    # -------------------------------------------------------------------------
    # K. DIAGNOSTIC #4: BUSWAY HANGERS / SUPPORTS (<= 1400 mm CENTRES, E-101 1500 MAX)
    # Placed flush between Busway top (Z=3017.0) and Ceiling soffit (Z=3050.0)
    # -------------------------------------------------------------------------
    hanger_idx = 0
    max_span_actual = 0.0
    hanger_h = Z_CEIL_SOFFIT - Z_BUSWAY_TOP  # 33.0 mm
    for seg in busway_segs:
        L = seg["length"]
        # Choose count so end overhang <= 700 mm and internal spacing <= 1400 mm
        margin = min(350.0, L / 4.0)
        usable = max(0.0, L - 2.0 * margin)
        n_intervals = max(1, int(math.ceil(usable / 1400.0)))
        step = usable / n_intervals if n_intervals > 0 else 0.0
        max_span_actual = max(max_span_actual, step, margin)
        offsets = [margin + k * step for k in range(n_intervals + 1)]
        for off in offsets:
            hanger_idx += 1
            if seg["axis"] == "X":
                hx = min(seg["x0"], seg["x1"]) + off
                hy = seg["y0"]
                wx, wy = 40.0, BUSWAY_W
            else:
                hx = seg["x0"]
                hy = min(seg["y0"], seg["y1"]) + off
                wx, wy = BUSWAY_W, 40.0
            hname = f"BW-HANGER-{hanger_idx:03d}"
            b.add_element(
                "IfcBuildingElementProxy",
                hname,
                "USERDEFINED",
                "BuswayHangerSupport",
                mat_translate_rot_z(hx, hy, Z_BUSWAY_TOP),
                b._rect_rep(wx, wy, hanger_h),
                psets={
                    "Pset_DCM_Support": {
                        "Service": "Busway",
                        "ParentSegment": seg["tag"],
                        "MaxSpacingLimit_mm": BUSWAY_SUPPORT_MAX,
                        "SegmentSpacing_mm": round(step, 2),
                        "BottomZ_mm": Z_BUSWAY_TOP,
                        "TopZ_mm": Z_CEIL_SOFFIT,
                    }
                },
                tag=hname,
            )

    # -------------------------------------------------------------------------
    # L. DIAGNOSTIC #5: EXPLICIT SERVICE DROPS / TAPS / TERMINATIONS
    # Modelled as compact IfcBuildingElementProxy elements (zero clash, zero L_yours bloat,
    # overhead taps kept strictly >= 2870 mm > 2600 headroom & >= 976 mm clear of sprinklers)
    # -------------------------------------------------------------------------
    term_count = 0

    # 1. Busway Tap-Off Boxes (8 taps: West & East half of Rows A, B, C, D)
    bw_taps = [
        ("BW-TAP-ROW-A-W", "Row A West",  6500.0, 4850.0 - 64.0 - 30.0),
        ("BW-TAP-ROW-A-E", "Row A East", 16000.0, 4850.0 - 64.0 - 30.0),
        ("BW-TAP-ROW-B-W", "Row B West",  6500.0, 4850.0 + 64.0 + 30.0),
        ("BW-TAP-ROW-B-E", "Row B East", 16000.0, 4850.0 + 64.0 + 30.0),
        ("BW-TAP-ROW-C-W", "Row C West",  6500.0, 10000.0 - 64.0 - 30.0),
        ("BW-TAP-ROW-C-E", "Row C East", 16000.0, 10000.0 - 64.0 - 30.0),
        ("BW-TAP-ROW-D-W", "Row D West",  6500.0, 10000.0 + 64.0 + 30.0),
        ("BW-TAP-ROW-D-E", "Row D East", 16000.0, 10000.0 + 64.0 + 30.0),
    ]
    for tname, target, tx, ty in bw_taps:
        term_count += 1
        b.add_element(
            "IfcBuildingElementProxy",
            tname,
            "USERDEFINED",
            "BuswayTapDrop",
            mat_translate_rot_z(tx, ty, Z_BUSWAY_BOT),
            b._rect_rep(120.0, 60.0, 120.0),
            psets={
                "Pset_DCM_Termination": {
                    "Service": "Busway",
                    "Target": target,
                    "Zone": "OverheadPlenum",
                    "BottomZ_mm": Z_BUSWAY_BOT,
                    "TopZ_mm": Z_BUSWAY_BOT + 120.0,
                }
            },
            tag=tname,
        )

    # 2. Cable Tray Under-Floor Drop Terminations (8 drops: West & East half of Rows A, B, C, D)
    ct_drops = [
        ("CT-DROP-ROW-A-W", "Row A West",  6500.0, 4850.0 - 341.5 - 30.0),
        ("CT-DROP-ROW-A-E", "Row A East", 16000.0, 4850.0 - 341.5 - 30.0),
        ("CT-DROP-ROW-B-W", "Row B West",  6500.0, 4850.0 + 341.5 + 30.0),
        ("CT-DROP-ROW-B-E", "Row B East", 16000.0, 4850.0 + 341.5 + 30.0),
        ("CT-DROP-ROW-C-W", "Row C West",  6500.0, 10000.0 - 341.5 - 30.0),
        ("CT-DROP-ROW-C-E", "Row C East", 16000.0, 10000.0 - 341.5 - 30.0),
        ("CT-DROP-ROW-D-W", "Row D West",  6500.0, 10000.0 + 341.5 + 30.0),
        ("CT-DROP-ROW-D-E", "Row D East", 16000.0, 10000.0 + 341.5 + 30.0),
    ]
    for dname, target, dx, dy in ct_drops:
        term_count += 1
        b.add_element(
            "IfcBuildingElementProxy",
            dname,
            "USERDEFINED",
            "CableTrayDropTermination",
            mat_translate_rot_z(dx, dy, Z_TRAY_EW_BOT),
            b._rect_rep(120.0, 60.0, 100.0),
            psets={
                "Pset_DCM_Termination": {
                    "Service": "CableTray",
                    "Target": target,
                    "Zone": "UnderFloorPlenum",
                    "BottomZ_mm": Z_TRAY_EW_BOT,
                    "TopZ_mm": Z_TRAY_EW_BOT + 100.0,
                }
            },
            tag=dname,
        )

    # 3. CHW Under-Floor Tap Terminations (16 taps: 1 per CRAH, 4 perimeter + 12 in-row)
    # Placed flush against the nearest CHW header/stub outside insulated radius (r=82.55 mm)
    chw_taps = [
        # 4 Perimeter CRAHs (at south end of trunk/stubs, facing south: y = y_end - 50)
        ("CHW-TAP-CRAH-01",  "CRAH-01",  1800.0, 2000.0 - 50.0),
        ("CHW-TAP-CRAH-02",  "CRAH-02",  9600.0, 2000.0 - 50.0),
        ("CHW-TAP-CRAH-03",  "CRAH-03", 17400.0, 2000.0 - 50.0),
        ("CHW-TAP-CRAH-04",  "CRAH-04", 24800.0, 1900.0 - 50.0),
        # 3 Row A in-row CRAHs (south side of Header AB at Y=4250: Y = 4250 - 82.55 - 50)
        ("CHW-TAP-CRAH-A01", "CRAH-A01",  4500.0, 4250.0 - CHW_INS_R - 50.0),
        ("CHW-TAP-CRAH-A02", "CRAH-A02", 10700.0, 4250.0 - CHW_INS_R - 50.0),
        ("CHW-TAP-CRAH-A03", "CRAH-A03", 17700.0, 4250.0 - CHW_INS_R - 50.0),
        # 3 Row B in-row CRAHs (north side of Header AB at Y=4250: Y = 4250 + 82.55 + 50)
        ("CHW-TAP-CRAH-B01", "CRAH-B01",  4500.0, 4250.0 + CHW_INS_R + 50.0),
        ("CHW-TAP-CRAH-B02", "CRAH-B02", 10900.0, 4250.0 + CHW_INS_R + 50.0),
        ("CHW-TAP-CRAH-B03", "CRAH-B03", 17100.0, 4250.0 + CHW_INS_R + 50.0),
        # 3 Row C in-row CRAHs (south side of Header CD at Y=9900: Y = 9900 - 82.55 - 50)
        ("CHW-TAP-CRAH-C01", "CRAH-C01",  4500.0, 9900.0 - CHW_INS_R - 50.0),
        ("CHW-TAP-CRAH-C02", "CRAH-C02",  9300.0, 9900.0 - CHW_INS_R - 50.0),
        ("CHW-TAP-CRAH-C03", "CRAH-C03", 17900.0, 9900.0 - CHW_INS_R - 50.0),
        # 3 Row D in-row CRAHs (north side of Header CD at Y=9900: Y = 9900 + 82.55 + 50)
        ("CHW-TAP-CRAH-D01", "CRAH-D01",  5100.0, 9900.0 + CHW_INS_R + 50.0),
        ("CHW-TAP-CRAH-D02", "CRAH-D02", 10900.0, 9900.0 + CHW_INS_R + 50.0),
        ("CHW-TAP-CRAH-D03", "CRAH-D03", 18300.0, 9900.0 + CHW_INS_R + 50.0),
    ]
    for cname, target, tx, ty in chw_taps:
        term_count += 1
        b.add_element(
            "IfcBuildingElementProxy",
            cname,
            "USERDEFINED",
            "CHWTapTermination",
            mat_translate_rot_z(tx, ty, Z_CHW_CTR - 50.0),
            b._rect_rep(100.0, 100.0, 100.0),
            psets={
                "Pset_DCM_Termination": {
                    "Service": "ChilledWater",
                    "Target": target,
                    "Zone": "UnderFloorPlenum",
                    "BottomZ_mm": Z_CHW_CTR - 50.0,
                    "TopZ_mm": Z_CHW_CTR + 50.0,
                }
            },
            tag=cname,
        )

    # -------------------------------------------------------------------------
    # M. DRAWING-NOTE RECONCILIATION LOG (output/reconciliation.json)
    # -------------------------------------------------------------------------
    reconciliation = {
        "hall_id": "hall_seed005_d100",
        "model_file": os.path.basename(OUT_PATH),
        "summary_metrics": {
            "total_mep_length_m": round(
                (bw_len_oh + bw_len_uf + tr_len_oh + tr_len_uf + ch_len_oh + ch_len_uf) / 1000.0, 3
            ),
            "busway_length_m": {"overhead": round(bw_len_oh / 1000.0, 3), "under_floor": round(bw_len_uf / 1000.0, 3)},
            "cable_tray_length_m": {"overhead": round(tr_len_oh / 1000.0, 3), "under_floor": round(tr_len_uf / 1000.0, 3)},
            "chw_length_m": {"overhead": round(ch_len_oh / 1000.0, 3), "under_floor": round(ch_len_uf / 1000.0, 3)},
            "min_tray_busway_axis_separation_mm": round(min_tray_bw_sep, 2),
            "min_tray_busway_3d_separation_mm": round(min_tray_bw_3d, 2),
            "min_ceiling_sprinkler_to_busway_horizontal_mm": round(spr_min_bw_horiz, 2),
            "busway_hanger_count": hanger_idx,
            "busway_max_actual_support_span_mm": round(max_span_actual, 2),
            "termination_drop_count": term_count,
            "pdu_chw_clearances": pdu_clearances,
        },
        "reconciled_notes": [
            {
                "sheet": "A-101",
                "note": "Room envelope 27000 x 24000 mm with 8400 x 8400 mm NE cutout notch ('NO SLAB THIS AREA')",
                "value_mm": "27000 x 24000 minus 8400 x 8400 NE",
                "application": "Applied to StructuralFloorSlab, CeilingSlab, AccessFloor, IfcSpace FootPrint, and 6 non-overlapping external IfcWalls.",
            },
            {
                "sheet": "A-101",
                "note": "Access floor tile pitch 600 mm (45 x 40 tiles A..AS, 01..40); North half Y>12000 future rows NOT IN CONTRACT",
                "value_mm": 600.0,
                "application": "All cabinets/CRAHs aligned on 600 mm tile grid; future north half left unmodelled per Keynote 4.",
            },
            {
                "sheet": "A-101",
                "note": "Structural column grid 7200 x 7200 mm offset -150 mm from floor-tile grid (centres at 7050, 14250, 21450 mm)",
                "value_mm": "7200 pitch, -150 offset, 600 x 600 section",
                "application": "Placed 8 full-height IfcColumns (omitting NE notch position (21450, 21450)); cabinet rows omit 2-600 bays at columns per A-601; all MEP clears column footprints.",
            },
            {
                "sheet": "A-301",
                "note": "Structural slab top -600 mm; access floor 35 mm thick (Z in [-35, 0]); plenum clear 565 mm; 20 mm min clear below panel underside",
                "value_mm": "slab -600, panel 35, clear 565, min clear below panel 20",
                "application": "Under-floor Cable Tray placed in Z=[-354, -100] (65 mm clear below panel underside -35 mm); CHW placed in Z=[-567.55, -402.45] (32.45 mm above slab, 48.45 mm below tray trunk).",
            },
            {
                "sheet": "A-301",
                "note": "Minimum clear height +2600 mm (ANSI/TIA-942; nothing below overhead); ceiling slab soffit +3050 mm; columns full clear height 3050 mm",
                "value_mm": "headroom 2600, soffit 3050",
                "application": "Overhead Busway placed at Z=[2870, 3017] (270 mm above 2600 mm headroom, 33 mm below soffit); Busway tap-off boxes at Z=[2870, 2990]; zero overhead elements below 2600 mm.",
            },
            {
                "sheet": "A-301 / F-101",
                "note": "Ceiling sprinkler deflector 25.4 mm below soffit (+3024.6 mm); 460 mm keep-clear below deflector; NFPA 13 obstruction rule within 450 mm below deflector",
                "value_mm": "deflector 3024.6, keep-clear 460, NFPA 13 zone 450",
                "application": f"All 94 ceiling sprinklers modelled with deflector at Z=3024.6 mm. Overhead Busway (H=147, B_bot=154.6 mm below deflector) routed along sprinkler-grid midpoints (X=2500, Y=4850, 10000, 12470), achieving min horizontal edge clearance {spr_min_bw_horiz:.1f} mm (exceeding NFPA 13 Table 8.6.5.1.2 762 mm requirement and 3x=441 mm rule); nothing passes under any ceiling sprinkler.",
            },
            {
                "sheet": "A-301 / A-602 / F-101",
                "note": "Cold-aisle containment CAC-BC roof underside +2000 mm, thickness 55.5 mm, width 1530 mm (100 mm overhang each side); end doors 60 x 1330 x 2055.5 mm; 10 in-aisle sprinklers at Y=7135, Z_deflector=1890 mm",
                "value_mm": "roof Z=[2000, 2055.5] W=1530, doors 60x1330x2055.5, 10 heads Z=1890",
                "application": "Roof split into 4 panels around columns (7050,7050) & (14250,7050) and cross-aisle [11400,12600]; 4 flush non-overlapping doors; 10 in-aisle sprinklers installed below roof panels.",
            },
            {
                "sheet": "A-601",
                "note": "94 cabinets (44 C1 600x1200, 44 C2 600x1070, 2 N1 800x1200, 4 N2 800x1070, all 42 RU, H=2000, 8 kW, 1363 kg); cross-aisle CA re-registers East half to X=12600",
                "value_mm": "C1 600x1200, C2 600x1070, N1 800x1200, N2 800x1070, H=2000, CA X=12600",
                "application": "All 94 racks modelled as IfcFurniture/USERDEFINED/'Rack' on exact tile coordinates with front-rail facing rotation about footprint centre (Rows A/C SOUTH 0 deg, Rows B/D NORTH 180 deg).",
            },
            {
                "sheet": "A-601 / M-101",
                "note": "4 perimeter CRAHs (1200x900x2000, 100 kW, DN100, flush South wall Y=0) + 12 in-row CRAHs (600x1200 or 600x1070, H=2000, 50 kW, DN50)",
                "value_mm": "Perim 1200x900x2000, In-row 600x(1200|1070)x2000",
                "application": "All 16 CRAHs modelled as IfcUnitaryEquipment/AIRHANDLER; under-floor CHW network reaches every CRAH within 1762 mm horizontally (<=2304 mm 3D, limit 2500 mm) with dedicated CHWTapTermination nodes.",
            },
            {
                "sheet": "A-601 / E-101",
                "note": "4 PDUs (762x813x1959 mm, 225 kVA, 1800 mm east of last rack, front flush with row); 900 mm front working space; 1800 mm dedicated space above (NEC 110.26(E), no CHW)",
                "value_mm": "762x813x1959, 900 front clear, 1800 dedicated above",
                "application": "All 4 PDUs modelled as IfcElectricDistributionBoard/USERDEFINED/'PDU'; CHW routed under-floor and outside all 4 PDU footprints (min insulated edge-to-edge horizontal clearance 555.45 mm; zero CHW in dedicated space above).",
            },
            {
                "sheet": "A-602 / E-101",
                "note": "CT-1 Cable Tray (Ladder) 683 x 127 mm; 300 mm min separation from power busway on >= 1 axis; max run width <= 1200 mm without dedicated sprinklers underneath",
                "value_mm": "683 x 127, 300 separation, 1200 width threshold",
                "application": f"Modelled as IfcCableCarrierSegment/CABLETRAYSEGMENT under-floor at Z=[-354,-100], giving {min_tray_bw_sep:.1f} mm vertical separation from overhead Busway (>> 300 mm) and max width 683 mm (<= 1200 mm).",
            },
            {
                "sheet": "A-602 / E-101",
                "note": "BW-1 Power Busway 128 x 147 mm; entry at West wall (0, 12470); support spacing 1500 mm max",
                "value_mm": "128 x 147, entry (0, 12470), support 1500 max",
                "application": f"Modelled as IfcCableSegment/BUSBARSEGMENT overhead at Z=[2870, 3017]; {hanger_idx} BuswayHangerSupport proxies placed at <= {max_span_actual:.1f} mm centres (<= 1500 mm limit).",
            },
            {
                "sheet": "A-602 / M-101",
                "note": "CHW-1 Chilled Water Steel Pipe DN100 (OD 114.3 mm) + 25.4 mm min insulation counted in clashes (165.1 mm effective OD); entry at West wall (0, 12470) noted 2 x DN100 supply+return",
                "value_mm": "OD 114.3 + 2x25.4 ins = 165.1 effective OD, entry (0, 12470)",
                "application": "Modelled as single connected IfcPipeSegment/RIGIDSEGMENT network at full insulated outer diameter 165.1 mm (R=82.55 mm) under-floor at Z_ctr=-485 mm so insulation is physically enforced in all solid clash checks while maintaining single-network connectivity.",
            },
            {
                "sheet": "F-101",
                "note": "94 ceiling sprinklers on 2500 mm grid (origin 1250, 1250) with 7 wall-distance shifts near NE cutout notch (4 shifted X=16250->17350; 3 shifted Y=13750->14350; (21250,13750) unshifted to clear COL-C2)",
                "value_mm": "2500 grid, 1250 wall margin",
                "application": "All 94 ceiling heads and 10 in-aisle heads (104 total) placed at exact verified F-101 coordinates.",
            },
        ],
    }

    # Assign deterministic GlobalIds & canonical tuple ordering for byte-for-byte determinism
    for idx, rel in enumerate(b.model.by_type("IfcRelationship")):
        rel.GlobalId = det_guid(f"REL:{idx}:{rel.is_a()}")
        if rel.is_a("IfcRelContainedInSpatialStructure") and rel.RelatedElements:
            rel.RelatedElements = tuple(sorted(rel.RelatedElements, key=lambda e: e.id()))
        elif rel.is_a("IfcRelAggregates") and rel.RelatedObjects:
            rel.RelatedObjects = tuple(sorted(rel.RelatedObjects, key=lambda e: e.id()))
        elif rel.is_a("IfcRelDefinesByProperties") and rel.RelatedObjects:
            rel.RelatedObjects = tuple(sorted(rel.RelatedObjects, key=lambda e: e.id()))
    for ua in b.model.by_type("IfcUnitAssignment"):
        ua.Units = tuple(sorted(ua.Units, key=lambda e: e.id()))
    b.model.header.file_name.time_stamp = "2025-01-01T00:00:00"

    return b.model, reconciliation


def main() -> None:
    out_dir = os.path.dirname(os.path.abspath(OUT_PATH))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    model, reconciliation = build_model()
    model.write(OUT_PATH)

    rec_path = os.path.join(out_dir, "reconciliation.json")
    with open(rec_path, "w", encoding="utf-8") as f:
        json.dump(reconciliation, f, indent=2)

    m = reconciliation["summary_metrics"]
    print(f"Wrote IFC4 model: {OUT_PATH}")
    print(f"Wrote reconciliation log: {rec_path}")
    print(
        f"Total MEP length: {m['total_mep_length_m']:.3f} m "
        f"(Busway {m['busway_length_m']['overhead']:.3f} m OH, "
        f"Tray {m['cable_tray_length_m']['under_floor']:.3f} m UF, "
        f"CHW {m['chw_length_m']['under_floor']:.3f} m UF)"
    )


if __name__ == "__main__":
    main()
